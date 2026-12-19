"""HTTPS endpoint mode (ngrok): GET /health answers, the release points webhooks at HARNESS_PUBLIC_URL when the
world gives no https inbound_url, and a webhook posted straight to /inbound signed with the RUN's webhook secret
(Standard Webhooks) is accepted and tied to that run, while a bad signature is refused."""
import json
import sys
from pathlib import Path

from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from harness.auth import sign_standard  # noqa: E402
from harness.orders import app_endpoints  # noqa: E402
from harness.server import Settings, build_app  # noqa: E402

SECRET = "whsec_" + "c2VjcmV0LWtleS1mb3ItdGVzdHM="
RUN_SECRET = "whsec_" + "cnVuLXdlYmhvb2stc2VjcmV0"


def _settings(tmp_path):
    s = Settings()
    s.secret, s.workdir, s.records_dir = SECRET, tmp_path / "w", tmp_path / "rec"
    return s


def test_get_health(tmp_path):
    with TestClient(build_app(_settings(tmp_path))) as c:
        assert c.get("/health").status_code == 200
        assert c.get("/inbound/health").status_code == 200


def test_public_url_used_without_https_inbound(monkeypatch):
    monkeypatch.setenv("HARNESS_PUBLIC_URL", "https://example.ngrok-free.dev/")
    assert app_endpoints({}) == {"webhook_url": "https://example.ngrok-free.dev/inbound",
                                 "endpoints": {"health": "https://example.ngrok-free.dev/health"}}
    assert app_endpoints({"inbound_url": "https://w.example/in"})["webhook_url"] == "https://w.example/in"
    monkeypatch.delenv("HARNESS_PUBLIC_URL")
    assert app_endpoints({}) == {}


def test_direct_webhook_signed_with_run_secret(tmp_path):
    app = build_app(_settings(tmp_path))
    with TestClient(app) as c:
        store = app.state["store"]
        store.insert_order_if_new({"order_id": "o1", "run_id": "run-1", "kind": "new_product", "product_id": "p1",
                                   "world": {"webhook_secret": RUN_SECRET}})
        body = json.dumps({"type": "approval.decided", "data": {"approval_id": "ap-1", "decision": "approved"}}).encode()
        h = {"content-type": "application/json", **sign_standard(RUN_SECRET, "msg_9", body)}
        r = c.post("/inbound", content=body, headers=h)
        # accepted (signature ok); no live version yet -> 503 "send again", never 401
        assert r.status_code == 503, r.text
        bad = {"content-type": "application/json", **sign_standard("whsec_" + "d3Jvbmc=", "msg_9", body)}
        assert c.post("/inbound", content=body, headers=bad).status_code == 401
