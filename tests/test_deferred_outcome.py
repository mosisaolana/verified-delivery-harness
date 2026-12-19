"""A delivery that times out is answered "deferred", finished in the background, and its final outcome recorded."""
import asyncio

import httpx

from harness.store import Store
from harness.traffic import TrafficChannel


class Running:
    def __init__(self):
        self.url, self.inflight, self.idle = "http://app", 0, asyncio.Event()


class Deployer:
    def __init__(self):
        self.r = Running()

    def get(self, product_id, version):
        return self.r


def test_timed_out_delivery_finishes_later_and_is_recorded(tmp_path, monkeypatch):
    calls = []

    def app(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow world", request=request)
        return httpx.Response(200, json={"status": "handled", "summary": "refund issued"})

    orig = TrafficChannel._retry_later
    monkeypatch.setattr(TrafficChannel, "_retry_later", lambda self, args: orig(self, args, delays=(0.01, 0.01)))

    async def main():
        store = Store(tmp_path / "h.db")
        tc = TrafficChannel(store, Deployer(), deadline_s=10)
        tc._client = httpx.AsyncClient(transport=httpx.MockTransport(app))
        tc.switch("shop", "v1", "run-1")
        first = await tc.deliver({"request_id": "T-1", "product_id": "shop", "kind": "ticket.created",
                                  "payload": {}}, run_id="run-1")
        assert first["status"] == "deferred" and first["request_id"] == "T-1"
        for _ in range(100):
            await asyncio.sleep(0.02)
            rows = store.deliveries("run-1")
            if rows and rows[0]["summary"].startswith("finished later"):
                break
        assert rows[0]["summary"] == "finished later: handled: refund issued"
        again = await tc.deliver({"request_id": "T-1", "product_id": "shop", "kind": "ticket.created",
                                  "payload": {}}, run_id="run-1")
        assert again["status"] == "deferred"  # Sim Hours keeps the first answer; the app is not called again
        assert len(calls) == 2

    asyncio.run(main())
