"""Which model endpoint the harness and its apps use, in order of preference.

1. The order's model_gateway (Sim Hours meters cost per delivery itself).
2. The sandbox's SIMHOURS_MODEL_OPENAI_BASE_URL / SIMHOURS_MODEL_API_KEY.
3. DeepSeek (OpenAI-compatible) from DEEPSEEK_API_KEY, for runs on our own machine.
4. None: apps fall back to keyword reading; the harness to scripted questions.

Only OpenAI-compatible chat completions are used, so one client covers all four.
"""
from __future__ import annotations

import os
import re
from typing import Any

_listed: dict[str, list[str]] = {}


def listed_models(base: str, key: str) -> list[str]:
    """The model ids an OpenAI-compatible service offers (GET /models), once per address. Empty when it
    cannot say. Used when nobody named a model: a metered service in the order or the sandbox may not serve
    the model we use at home."""
    if base not in _listed:
        try:
            import httpx
            r = httpx.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"}, timeout=10)
            data = r.json().get("data", []) if r.status_code == 200 else []
            _listed[base] = [str(m.get("id")) for m in data if isinstance(m, dict) and m.get("id")]
        except Exception:  # noqa: BLE001 - no listing: keep the default name
            _listed[base] = []
    return _listed[base]


def pick_model(base: str, key: str, offered: list | None = None) -> str:
    """HARNESS_APP_MODEL, else a model the service names (the order's list, or its /models), cheapest-looking
    first: a fast DeepSeek model, then any DeepSeek, then a small model (flash/mini/haiku), then the first."""
    if os.environ.get("HARNESS_APP_MODEL"):
        return os.environ["HARNESS_APP_MODEL"]
    names = [m if isinstance(m, str) else str((m or {}).get("id") or (m or {}).get("name") or "") for m in offered or []]
    names = [n for n in names if n] or listed_models(base, key)
    for pat in (r"deepseek.*(flash|chat)", r"deepseek", r"flash|mini|haiku|small|lite"):
        for n in names:
            if re.search(pat, n, re.I):
                return n
    return names[0] if names else "deepseek-flash"


def _pick(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if d.get(k):
            return d[k]
    return None


def resolve(gateway: dict[str, Any] | None) -> dict[str, str]:
    g = gateway or {}
    base = _pick(g, "openai_base_url", "OPENAI_BASE_URL", "openai", "base_url", "url", "endpoint")
    key = _pick(g, "api_key", "key", "token")
    if isinstance(base, dict):
        base = _pick(base, "base_url", "url")
    if base and key:
        model = pick_model(str(base).rstrip("/"), str(key), g.get("models") if isinstance(g.get("models"), list) else None)
        return {"LLM_BASE_URL": str(base).rstrip("/"), "LLM_API_KEY": str(key), "LLM_MODEL": model,
                "LLM_SOURCE": "order_gateway", "LLM_BUDGET_USD": str(_pick(g, "budget_usd", "budget") or "")}
    if os.environ.get("SIMHOURS_MODEL_OPENAI_BASE_URL") and os.environ.get("SIMHOURS_MODEL_API_KEY"):
        return {"LLM_BASE_URL": os.environ["SIMHOURS_MODEL_OPENAI_BASE_URL"].rstrip("/"),
                "LLM_API_KEY": os.environ["SIMHOURS_MODEL_API_KEY"],
                "LLM_MODEL": pick_model(os.environ["SIMHOURS_MODEL_OPENAI_BASE_URL"].rstrip("/"),
                                        os.environ["SIMHOURS_MODEL_API_KEY"]),
                "LLM_SOURCE": "sandbox", "LLM_BUDGET_USD": os.environ.get("SIMHOURS_BUDGET_USD", "")}
    if os.environ.get("DEEPSEEK_API_KEY"):
        return {"LLM_BASE_URL": os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
                "LLM_API_KEY": os.environ["DEEPSEEK_API_KEY"],
                "LLM_MODEL": os.environ.get("HARNESS_APP_MODEL", "deepseek-flash"),
                "LLM_SOURCE": "deepseek", "LLM_BUDGET_USD": ""}
    return {"LLM_BASE_URL": "", "LLM_API_KEY": "", "LLM_MODEL": "", "LLM_SOURCE": "none", "LLM_BUDGET_USD": ""}
