import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from harness import modelcfg  # noqa: E402


def test_pick_model_from_offered_list(monkeypatch):
    monkeypatch.delenv("HARNESS_APP_MODEL", raising=False)
    assert modelcfg.pick_model("u", "k", ["claude-sonnet-5-5", "claude-haiku-5-5"]) == "claude-haiku-5-5"
    assert modelcfg.pick_model("u", "k", [{"id": "gpt-x"}, {"id": "deepseek-v4-flash"}]) == "deepseek-v4-flash"


def test_pick_model_from_listing(monkeypatch):
    monkeypatch.delenv("HARNESS_APP_MODEL", raising=False)
    monkeypatch.setitem(modelcfg._listed, "http://svc", ["big-model", "small-model"])
    assert modelcfg.pick_model("http://svc", "k") == "small-model"
    monkeypatch.setitem(modelcfg._listed, "http://none", [])
    assert modelcfg.pick_model("http://none", "k") == "deepseek-flash"


def test_sandbox_env_and_order_gateway(monkeypatch):
    monkeypatch.delenv("HARNESS_APP_MODEL", raising=False)
    monkeypatch.setitem(modelcfg._listed, "http://sb/v1", ["m-mini"])
    monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", "http://sb/v1/")
    monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "k")
    monkeypatch.setenv("SIMHOURS_BUDGET_USD", "5")
    c = modelcfg.resolve(None)
    assert (c["LLM_SOURCE"], c["LLM_MODEL"], c["LLM_BUDGET_USD"]) == ("sandbox", "m-mini", "5")
    g = modelcfg.resolve({"url": "http://gw", "token": "t", "models": ["a-haiku"]})
    assert (g["LLM_SOURCE"], g["LLM_MODEL"]) == ("order_gateway", "a-haiku")
