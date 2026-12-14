"""Examiner checks for the Halden Trail refund desk.

These live in the harness repo, never in the product repo the builders work in.
They load the product's policy module from PRODUCT_DIR (default: the template)
and run the brief's worked examples plus boundary cases against it.
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PRODUCT_DIR = Path(os.environ.get("PRODUCT_DIR", ROOT / "templates" / "refund_desk"))


def _load(name):
    spec = importlib.util.spec_from_file_location(f"product_{name}", PRODUCT_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def policy():
    return _load("policy")


@pytest.fixture(scope="session")
def config():
    """The product's base rules. Dated change periods are stripped: the examples test the base
    policy, and test_change_* add the brief's change period themselves."""
    cfg = json.loads((PRODUCT_DIR / "policy.json").read_text())
    return {**cfg, "periods": []}


CHANGE_PERIOD = {
    "name": "holiday-2026", "effective_from": "2026-12-15T12:00:00Z",
    "holiday": {"delivered_from": "2026-11-15", "delivered_to": "2026-12-31", "window_days": 45},
    "credit_bonus_pct": 10, "approval_limit": "150.00",
}


@pytest.fixture(scope="session")
def changed_config(config):
    return {**config, "periods": [CHANGE_PERIOD]}
