"""Phase-1 generic product app: answers every delivery without touching the world.

It exists so the whole path (order -> deploy -> live -> deliver -> change) can be
exercised before a real product is built. It moves no money and changes nothing.
"""
import os

from fastapi import FastAPI
from pydantic import BaseModel

VERSION = os.environ.get("APP_VERSION", "dev")
app = FastAPI()


class Delivery(BaseModel):
    request_id: str
    kind: str | None = None
    virtual_now: str | None = None
    payload: dict | list | str | None = None
    product_id: str | None = None


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": VERSION}


@app.post("/deliver")
def deliver(d: Delivery):
    return {"status": "handled", "summary": f"acknowledged {d.kind or 'delivery'} (generic app {VERSION})"}
