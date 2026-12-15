"""Lead tutor 2026-12-15: a retry of deliver or submit_order re-sends the same webhook-id with a new timestamp
and signature. It must not be refused; it is a duplicate, acted on once, answered with the first result."""
import json
import sys
from pathlib import Path

from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from harness.auth import sign, sign_standard, verify_any  # noqa: E402
from harness.server import Settings, build_app  # noqa: E402

SECRET = "whsec_" + "c2VjcmV0LWtleS1mb3ItdGVzdHM="  # base64 of "secret-key-for-tests"


def _settings(tmp_path):
    s = Settings()
    s.secret, s.workdir, s.records_dir = SECRET, tmp_path / "w", tmp_path / "rec"
    return s


def _call(client, rpc_id, name, args, wid, t):
    body = json.dumps({"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call",
                       "params": {"name": name, "arguments": args}}).encode()
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream",
               **sign_standard(SECRET, wid, body, t=t)}
    return client.post("/mcp", content=body, headers=headers)


def test_standard_webhooks_and_legacy_signatures_verify():
    body = b'{"x":1}'
    assert verify_any(SECRET, sign_standard(SECRET, "msg_1", body), body).ok
    assert not verify_any(SECRET, {**sign_standard(SECRET, "msg_1", body), "webhook-id": "msg_2"}, body).ok
    assert verify_any("plain", {"authorization": "Bearer plain", "x-simhours-signature": sign("plain", body)}, body).ok


def test_retry_with_same_webhook_id_acts_once_and_returns_first_answer(tmp_path):
    import time
    app = build_app(_settings(tmp_path))
    with TestClient(app) as c:
        now = int(time.time())
        first = _call(c, 1, "submit_order", {"order_id": "ord-A", "kind": "change", "product_id": "nope"},
                      "msg_retry_1", now)
        assert first.status_code == 200, first.text
        # the retry: same webhook-id, new timestamp and signature (and here even a different body)
        again = _call(c, 2, "submit_order", {"order_id": "ord-B", "kind": "change", "product_id": "nope"},
                      "msg_retry_1", now + 7)
        assert again.status_code == 200, again.text
        a, b = first.json(), again.json()
        assert b["id"] == 2 and a["result"] == b["result"]
        store = app.state["store"]
        assert store.get_order("ord-B") is None  # not acted on twice
        assert store.webhook_reply("msg_retry_1")["repeats"] >= 1
        # a new webhook-id is a new call
        other = _call(c, 3, "submit_order", {"order_id": "ord-C", "kind": "change", "product_id": "nope"},
                      "msg_retry_2", now)
        assert other.status_code == 200 and store.get_order("ord-C") is not None


def test_contract_output_shapes_have_no_nulls_and_same_order_same_answer(tmp_path):
    """Sim Hours' contract check (2026-12-15): order_status and deliver answers must fit the output schema
    (no nulls), and submit_order with the same order_id in a new message must give the same answer."""
    import time
    app = build_app(_settings(tmp_path))
    with TestClient(app) as c:
        now = int(time.time())
        args = {"order_id": "ord-S", "kind": "change", "product_id": "nope"}
        a = _call(c, 1, "submit_order", args, "msg_s1", now).json()["result"]
        b = _call(c, 2, "submit_order", args, "msg_s2", now).json()["result"]
        assert a == b
        for name, targs in (("order_status", {"order_id": "unknown"}), ("order_status", {"order_id": "ord-S"}),
                            ("deliver", {"product_id": "nope", "request_id": "r1", "kind": "ticket.created"})):
            res = _call(c, 3, name, targs, f"msg_{name}_{len(targs)}", now).json()["result"]
            out = res.get("structuredContent") or json.loads(res["content"][0]["text"])
            assert all(v is not None for v in out.values()), (name, out)


def test_dotenv_keeps_blanked_variables_blank(tmp_path, monkeypatch):
    """Rehearsals set HARNESS_GH_APP_ID="" so they never publish; .env must not fill it back in."""
    from harness.server import load_dotenv
    env = tmp_path / ".env"
    env.write_text("HARNESS_GH_APP_ID=123\nHARNESS_SECRET=\nHARNESS_SECRET=whsec_x\n", encoding="utf-8")
    monkeypatch.setenv("HARNESS_GH_APP_ID", "")
    monkeypatch.delenv("HARNESS_SECRET", raising=False)
    load_dotenv(env)
    import os
    assert os.environ["HARNESS_GH_APP_ID"] == "" and os.environ["HARNESS_SECRET"] == "whsec_x"
