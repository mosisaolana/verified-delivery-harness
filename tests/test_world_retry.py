"""Larkspur run 2: the first world call failed on a Sim Hours ConnectTimeout, then on a 502; neither was retried."""
import asyncio

import httpx
import pytest

from harness import world as W


def test_transient_errors_are_retried_and_others_are_not(monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(W.asyncio, "sleep", lambda s: real_sleep(0))
    w = W.World("http://x/mcp", "t")
    w.schemas = {"view": {}}
    calls = []
    req = httpx.Request("POST", "http://x/mcp")

    async def flaky(tool, args=None):
        calls.append(tool)
        if len(calls) == 1:
            raise BaseExceptionGroup("tg", [httpx.ConnectTimeout("tls")])
        if len(calls) == 2:
            raise ExceptionGroup("tg", [httpx.HTTPStatusError("502", request=req, response=httpx.Response(502, request=req))])
        return {"ok": 1}
    monkeypatch.setattr(w, "_call_once", flaky)
    assert asyncio.run(w.call("world_brief")) == {"ok": 1} and calls == ["view"] * 3

    async def unknown(tool, args=None):
        calls.append(tool)
        raise W.WorldError("unknown_tool")
    calls.clear()
    monkeypatch.setattr(w, "_call_once", unknown)
    with pytest.raises(W.WorldError):
        asyncio.run(w.call("view"))
    assert calls == ["view"]

    async def four_hundred(tool, args=None):
        calls.append(tool)
        raise ExceptionGroup("tg", [httpx.HTTPStatusError("401", request=req, response=httpx.Response(401, request=req))])
    calls.clear()
    monkeypatch.setattr(w, "_call_once", four_hundred)
    with pytest.raises(ExceptionGroup):
        asyncio.run(w.call("view"))
    assert calls == ["view"]


def test_failed_tool_list_is_not_cached(monkeypatch):
    w = W.World("http://x/mcp", "t")
    n = []

    async def lt():
        n.append(1)
        if len(n) == 1:
            raise W.WorldError("boom")
        return [{"name": "view", "input_schema": {}}]
    monkeypatch.setattr(w, "list_tools", lt)
    assert asyncio.run(w._schemas()) == {}
    assert asyncio.run(w._schemas()) == {"view": {}}


def test_a_hung_call_is_cut_and_retried(monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(W.asyncio, "sleep", lambda s: real_sleep(0))
    monkeypatch.setattr(W, "CALL_TIMEOUT_S", 0.2)
    w = W.World("http://x/mcp", "t")
    w.schemas = {"view": {}}
    n = []

    async def hang_then_ok(tool, args=None):
        n.append(1)
        if len(n) == 1:
            await real_sleep(5)
        return {"ok": 1}
    monkeypatch.setattr(w, "_call_once", hang_then_ok)
    assert asyncio.run(w.call("view")) == {"ok": 1} and len(n) == 2


def test_sim_hours_internal_mcp_error_is_transient():
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData
    from harness.world import transient
    assert transient(McpError(ErrorData(code=-32603, message="internal: the call failed; try again or ask an operator")))
    assert not transient(McpError(ErrorData(code=-32602, message="unknown_tool: no such tool")))
