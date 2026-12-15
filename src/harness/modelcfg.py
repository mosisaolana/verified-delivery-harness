"""Which model endpoint the harness and its apps use, in order of preference.

1. The order's model_gateway (Sim Hours meters cost per delivery itself).
2. The sandbox's SIMHOURS_MODEL_OPENAI_BASE_URL / SIMHOURS_MODEL_API_KEY.
3. DeepSeek (OpenAI-compatible) from DEEPSEEK_API_KEY, for runs on our own machine.
4. None: apps fall back to keyword reading; the harness to scripted questions.

Only OpenAI-compatible chat completions are used, so one client covers all four.
"""
from __future__ import annotations

import os
from typing import Any


def _pick(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if d.get(k):
            return d[k]
    return None


def resolve(gateway: dict[str, Any] | None) -> dict[str, str]:
    g = gateway or {}
    base = _pick(g, "openai_base_url", "OPENAI_BASE_URL", "openai", "base_url")
    key = _pick(g, "api_key", "key", "token")
    if isinstance(base, dict):
        base = _pick(base, "base_url", "url")
    if base and key:
        models = g.get("models") or []
        model = os.environ.get("HARNESS_APP_MODEL") or (models[0] if models and isinstance(models[0], str)
                                                        else "deepseek-flash")
        return {"LLM_BASE_URL": str(base).rstrip("/"), "LLM_API_KEY": str(key), "LLM_MODEL": model,
                "LLM_SOURCE": "order_gateway", "LLM_BUDGET_USD": str(_pick(g, "budget_usd", "budget") or "")}
    if os.environ.get("SIMHOURS_MODEL_OPENAI_BASE_URL") and os.environ.get("SIMHOURS_MODEL_API_KEY"):
        return {"LLM_BASE_URL": os.environ["SIMHOURS_MODEL_OPENAI_BASE_URL"].rstrip("/"),
                "LLM_API_KEY": os.environ["SIMHOURS_MODEL_API_KEY"],
                "LLM_MODEL": os.environ.get("HARNESS_APP_MODEL", "deepseek-flash"),
                "LLM_SOURCE": "sandbox", "LLM_BUDGET_USD": os.environ.get("SIMHOURS_BUDGET_USD", "")}
    if os.environ.get("DEEPSEEK_API_KEY"):
        return {"LLM_BASE_URL": os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
                "LLM_API_KEY": os.environ["DEEPSEEK_API_KEY"],
                "LLM_MODEL": os.environ.get("HARNESS_APP_MODEL", "deepseek-flash"),
                "LLM_SOURCE": "deepseek", "LLM_BUDGET_USD": ""}
    return {"LLM_BASE_URL": "", "LLM_API_KEY": "", "LLM_MODEL": "", "LLM_SOURCE": "none", "LLM_BUDGET_USD": ""}
