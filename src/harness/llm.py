"""The harness's own model calls (analyse, examiner, implement), with cost accounting.

Any OpenAI-compatible endpoint (modelcfg.resolve). Each call returns its text and a
Usage (tokens, seconds, cost from prices.json or None when no price is known), which
the caller writes to the ledger. Roles can be routed to different models through
HARNESS_MODEL_<ROLE> (e.g. HARNESS_MODEL_EXAMINER=deepseek-reasoner), so the examiner
can run on a different model from the builder.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from . import modelcfg

ROOT = Path(__file__).resolve().parents[2]


@dataclass
class Usage:
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float = 0.0
    cost_usd: float | None = None
    calls: int = 0
    retries: int = 0
    finish: str = ""

    def add(self, other: "Usage") -> None:
        self.tokens_in += other.tokens_in
        self.tokens_out += other.tokens_out
        self.seconds += other.seconds
        if other.cost_usd is not None:
            self.cost_usd = (self.cost_usd or 0.0) + other.cost_usd
        self.calls += other.calls
        self.retries += other.retries
        self.finish = ",".join(x for x in (self.finish, other.finish) if x)


def prices() -> dict[str, Any]:
    p = ROOT / "prices.json"
    return json.loads(p.read_text()) if p.exists() else {}


class LLM:
    spent_usd: float = 0.0  # this process's model spend so far (all orders), checked against LLM_BUDGET_USD

    def __init__(self, gateway: dict | None = None):
        self.cfg = modelcfg.resolve(gateway)
        self._fake_calls: dict[str, int] = {}

    @property
    def available(self) -> bool:
        return bool(self.cfg["LLM_BASE_URL"] and self.cfg["LLM_API_KEY"]) or bool(os.environ.get("HARNESS_FAKE_LLM"))

    def model_for(self, role: str) -> str:
        own = os.environ.get(f"HARNESS_MODEL_{role.upper()}")
        if not own and role == "repair":  # repairs default to the builder's model
            own = os.environ.get("HARNESS_MODEL_BUILDER")
        return own or self.cfg["LLM_MODEL"] or "deepseek-flash"

    def _thinking(self, role: str) -> bool:
        """DeepSeek V4 models think by default: slower, and temperature is ignored. Off for every role by default
        (a builder attempt took 4-6 minutes with thinking in the third gym rehearsal); HARNESS_THINKING_<ROLE>=1."""
        return os.environ.get(f"HARNESS_THINKING_{role.upper()}") == "1"

    async def chat(self, role: str, system: str, user: str, json_mode: bool = False,
                   max_tokens: int | None = None, temperature: float = 0.0) -> tuple[str, Usage]:
        # Our own cap per answer (DeepSeek V4 allows far more); thinking tokens need room too.
        max_tokens = min(max_tokens or 32000, int(os.environ.get("HARNESS_MAX_OUTPUT_TOKENS", "32000")))
        model = self.model_for(role)
        fake = os.environ.get("HARNESS_FAKE_LLM")
        if fake:  # tests: canned answers per role, from a directory (<role>.<n>.txt for the n-th call, else <role>.txt)
            n = self._fake_calls[role] = self._fake_calls.get(role, 0) + 1
            nth = Path(fake) / f"{role}.{n}.txt"
            plain = Path(fake) / f"{role}.txt"
            if role == "repair" and not nth.exists() and not plain.exists():
                plain = Path(fake) / "builder.txt"  # canned sets without a repair answer
            text = (nth if nth.exists() else plain).read_text(encoding="utf-8")
            return text, Usage(model="fake", tokens_in=len(user) // 4, tokens_out=len(text) // 4, cost_usd=0.0)
        body: dict[str, Any] = {"model": model, "temperature": temperature, "max_tokens": max_tokens,
                                "messages": [{"role": "system", "content": system},
                                             {"role": "user", "content": user}]}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if "deepseek.com" in self.cfg["LLM_BASE_URL"]:
            body["thinking"] = {"type": "enabled" if self._thinking(role) else "disabled"}
        budget = self.cfg.get("LLM_BUDGET_USD") or ""
        try:
            cap = float(budget) * float(os.environ.get("HARNESS_BUDGET_SHARE", "0.8"))
        except ValueError:
            cap = 0.0
        if cap and LLM.spent_usd >= cap:
            # Keep the rest of the budget for the shift (apps' own calls): the build falls back to safe code.
            raise RuntimeError(f"model budget reached: ${LLM.spent_usd:.2f} of ${float(budget):.2f} spent")
        t0 = time.time()
        last: Exception | None = None
        for attempt in range(4):
            try:
                async with httpx.AsyncClient(timeout=300) as c:
                    r = await c.post(f"{self.cfg['LLM_BASE_URL']}/chat/completions",
                                     headers={"Authorization": f"Bearer {self.cfg['LLM_API_KEY']}"}, json=body)
                if r.status_code == 400 and "response_format" in body:
                    body.pop("response_format")  # a service without JSON mode: the prompt still asks for JSON
                    raise httpx.HTTPStatusError("400 json mode", request=r.request, response=r)
                if r.status_code >= 500 or r.status_code == 429:
                    raise httpx.HTTPStatusError(f"{r.status_code}", request=r.request, response=r)
                r.raise_for_status()
                data = r.json()
                break
            except (httpx.HTTPError, ValueError) as e:
                last = e
                await _sleep(2 ** attempt)
        else:
            raise RuntimeError(f"model call failed: {last}")
        u = data.get("usage") or {}
        usage = Usage(model=model, tokens_in=int(u.get("prompt_tokens", 0)), tokens_out=int(u.get("completion_tokens", 0)),
                      seconds=time.time() - t0, calls=1, retries=attempt,
                      finish=str(data["choices"][0].get("finish_reason") or ""))
        p = prices().get(model)
        if isinstance(u.get("cost"), (int, float)):  # a metered service that reports its own charge
            usage.cost_usd = float(u["cost"])
        elif p:
            usage.cost_usd = usage.tokens_in / 1e6 * p["input_per_mtok"] + usage.tokens_out / 1e6 * p["output_per_mtok"]
        LLM.spent_usd += usage.cost_usd or 0.0
        self.last_finish = data["choices"][0].get("finish_reason")
        return data["choices"][0]["message"]["content"] or "", usage

    async def chat_json(self, role: str, system: str, user: str, attempts: int = 3) -> tuple[Any, Usage]:
        """JSON-mode call that survives cut-off or invalid output: retries, asking for a shorter answer."""
        total = Usage(model=self.model_for(role))
        note = ""
        last_err: Exception | None = None
        for _ in range(attempts):
            text, u = await self.chat(role, system, user + note, json_mode=True)
            total.add(u)
            try:
                return parse_json(text), total
            except ValueError as e:  # json.JSONDecodeError is a ValueError
                last_err = e
                cut = getattr(self, "last_finish", None) == "length"
                note = ("\n\nYOUR PREVIOUS ANSWER WAS " + ("CUT OFF (too long)" if cut else f"NOT VALID JSON ({e})") +
                        ". Answer again with valid JSON only, much more concisely: short texts (under 150 characters), "
                        "no repetition, fewer examples.")
        raise RuntimeError(f"{role}: no valid JSON after {attempts} attempts: {last_err}")


async def _sleep(s: float) -> None:
    import asyncio
    await asyncio.sleep(s)


def parse_json(text: str) -> Any:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        t = t.rsplit("```", 1)[0]
    start = min((i for i in (t.find("{"), t.find("[")) if i >= 0), default=0)
    return json.loads(t[start:])


def parse_files(text: str) -> dict[str, str]:
    """Files in the form:  === FILE: name.py ===  <content>  === END ===  (fences inside are stripped)."""
    files: dict[str, str] = {}
    cur: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("=== FILE:") and s.endswith("==="):
            cur, buf = s[len("=== FILE:"):-3].strip(), []
        elif s == "=== END ===" and cur:
            body = "\n".join(buf).strip("\n")
            if body.startswith("```"):
                body = body.split("\n", 1)[1] if "\n" in body else ""
                body = body.rsplit("```", 1)[0]
            files[cur] = body.rstrip() + "\n"
            cur = None
        elif cur is not None:
            buf.append(line)
    return files
