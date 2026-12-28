"""AI judge layer: DeepSeek client (mocked HTTP), provider selection, Analyst fallbacks, .env updater."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from backend.agents.analyst import AnalystAgent, mock_decision
from backend.core.envfile import update_env
from backend.core.llm import DeepSeekClient, LLMRateLimit, build_llm
from backend.core.models import LiquidityLevel, Setup


def _setup() -> Setup:
    return Setup(signal_id="XAUUSD-PDH-1", instrument="XAUUSD", direction="SHORT",
                 level=LiquidityLevel(name="PDH", price=2650.0, side="high", strength=2),
                 sweep_time=1, confirm_time=2, sweep_extreme=2651.5, extension_depth=15.0, extension_unit="pips",
                 displacement_ratio=2.2, volume_spike=True, entry_price=2649.0, stop_loss=2652.0,
                 take_profit_1=2643.0, take_profit_2=2639.0, risk_reward_ratio=2.0, session="LONDON")


def _ds(handler) -> DeepSeekClient:
    return DeepSeekClient("sk-test", transport=httpx.MockTransport(handler))


def _reply(content: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]})


class _Ctx:
    """Just enough of CycleContext for AnalystAgent._run."""

    def __init__(self) -> None:
        import pandas as pd

        from .conftest import make_candles
        from backend.core.indicators import resample, to_frame

        df = to_frame(make_candles(200))
        self.frames = {"5M": df, "4H": resample(df, "4h")}
        self.setup = _setup()
        self.spread_points = 20.0
        self.levels = [self.setup.level]
        self.toasts: list[tuple] = []
        self.services = SimpleNamespace(toast=lambda *a: self.toasts.append(a))
        self.decision = None
        self.halted = False
        self.outcome = "none"


def test_build_llm_picks_provider():
    base = dict(ai_provider="auto", analyst_timeout_s=5, deepseek_model="deepseek-chat",
                deepseek_base_url="https://api.deepseek.com", anthropic_model="claude-sonnet-5-5")
    assert build_llm(SimpleNamespace(**base, deepseek_api_key="", anthropic_api_key="")) is None
    assert build_llm(SimpleNamespace(**base, deepseek_api_key="sk-x", anthropic_api_key="")).mode == "deepseek"
    assert build_llm(SimpleNamespace(**{**base, "ai_provider": "none"}, deepseek_api_key="sk-x", anthropic_api_key="")) is None


def test_deepseek_request_shape_and_json_mode():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return _reply('{"ok": true}')

    text = _ds(handler).complete("sys", [{"role": "user", "content": "hi"}], json_mode=True)
    assert text == '{"ok": true}'
    assert seen["url"].endswith("/chat/completions") and seen["auth"] == "Bearer sk-test"
    assert seen["body"]["response_format"] == {"type": "json_object"}
    assert seen["body"]["messages"][0] == {"role": "system", "content": "sys"}


def test_deepseek_rate_limit_maps_to_common_error():
    with pytest.raises(LLMRateLimit):
        _ds(lambda r: httpx.Response(429, json={})).complete("s", [{"role": "user", "content": "x"}])


def test_analyst_without_key_uses_rule_based_judge():
    a = AnalystAgent(None)
    ctx = _Ctx()
    res = a._run(ctx)  # type: ignore[arg-type]
    assert a.mode == "mock" and "rule-based" in res.summary and ctx.decision.bias == "BEARISH_SWEEP_SHORT"


def test_analyst_deepseek_decision_is_clamped_to_candidate():
    d = mock_decision(_setup()).model_dump()
    d["confidence_score"] = 9
    d["trade_plan"]["entry_price"] = 2649.5  # AI tries to move the entry: must be pinned back
    a = AnalystAgent(_ds(lambda r: _reply(json.dumps(d))))
    ctx = _Ctx()
    res = a._run(ctx)  # type: ignore[arg-type]
    assert "DeepSeek" in res.summary and ctx.decision.confidence_score == 9
    assert ctx.decision.trade_plan.entry_price == 2649.0


def test_analyst_invalid_json_twice_means_no_trade():
    calls = []

    def handler(r):
        calls.append(1)
        return _reply("not json at all")

    ctx = _Ctx()
    res = AnalystAgent(_ds(handler))._run(ctx)  # type: ignore[arg-type]
    assert len(calls) == 2 and ctx.decision.bias == "NO_TRADE" and ctx.halted
    assert "NO_TRADE" in res.summary


def test_analyst_rate_limit_falls_back_to_rules():
    ctx = _Ctx()
    res = AnalystAgent(_ds(lambda r: httpx.Response(429)))._run(ctx)  # type: ignore[arg-type]
    assert "rule-based fallback" in res.summary and ctx.toasts and ctx.decision.bias != "NO_TRADE"


def test_update_env_preserves_other_lines(tmp_path):
    p = tmp_path / ".env"
    p.write_text("# comment\nDEMO_MODE=true\nMT5_LOGIN=1   # old\nAPI_PORT=8765\n", encoding="utf-8")
    update_env(p, {"MT5_LOGIN": 5550123, "MT5_PASSWORD": "p@ss word#1", "DEMO_MODE": "false"})
    text = p.read_text(encoding="utf-8")
    assert text.startswith("# comment\nDEMO_MODE=false\nMT5_LOGIN=5550123\nAPI_PORT=8765\n")
    from dotenv import dotenv_values

    assert dotenv_values(p)["MT5_PASSWORD"] == "p@ss word#1"


def test_openai_compatible_and_ai_config_hot_reload(tmp_path):
    from backend.config import Settings
    from backend.core.engine import Engine
    from backend.core.events import EventHub
    from backend.core.llm import OpenAICompatibleClient, build_llm_from_ai_config

    seen = {}

    def handler(r: httpx.Request) -> httpx.Response:
        seen["url"] = str(r.url)
        seen["auth"] = r.headers.get("Authorization")
        return _reply("OK")

    c = OpenAICompatibleClient("sk-nv", "meta/llama-3.3-70b-instruct", "https://integrate.api.nvidia.com/v1",
                               mode="nvidia", label="NVIDIA NIM", transport=httpx.MockTransport(handler))
    assert c.complete("Reply OK", [{"role": "user", "content": "ping"}], json_mode=True) == "OK"
    assert seen["url"] == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-nv"

    s = Settings(db_path=str(tmp_path / "qp.db"), deepseek_api_key="", anthropic_api_key="", ai_provider="auto")
    assert build_llm_from_ai_config({"mode": "auto", "active_provider": "openai",
                                     "providers": {"openai": {"api_key": "sk-oai", "model": "gpt-4o-mini"}}}, s).mode == "openai"
    assert build_llm_from_ai_config({"mode": "none", "active_provider": "openai",
                                     "providers": {"openai": {"api_key": "sk-oai"}}}, s) is None

    e = Engine(s, EventHub())
    res = e.update_ai_config({"mode": "auto", "provider": "gemini", "api_key": "gm-secret-123", "model": "gemini-2.5-flash"})
    assert res["ok"] and res["active_label"] == "Google Gemini" and res["active_model"] == "gemini-2.5-flash"
    assert e.analyst.mode == "gemini"
    assert "gm-secret-123" not in json.dumps(e.get_ai_config())
    cleared = e.update_ai_config({"mode": "auto", "provider": "gemini", "clear_key": True})
    assert cleared["ok"] and e.analyst.mode == "mock"


def test_list_models_for_provider_grok_and_anthropic():
    from backend.core.llm import list_models_for_provider

    grok_transport = httpx.MockTransport(
        lambda r: httpx.Response(200, json={"data": [{"id": "grok-3"}, {"id": "grok-3-mini"}]})
        if str(r.url) == "https://api.x.ai/v1/models"
        else httpx.Response(404)
    )
    models, err = list_models_for_provider("grok", "xai-key", "https://api.x.ai/v1", transport=grok_transport)
    assert err is None and models == ["grok-3", "grok-3-mini"]

    an_transport = httpx.MockTransport(
        lambda r: httpx.Response(200, json={"data": [{"id": "claude-sonnet-4-5"}]})
        if r.headers.get("x-api-key") == "sk-ant" and r.url.path == "/v1/models"
        else httpx.Response(401)
    )
    models_a, err_a = list_models_for_provider("anthropic", "sk-ant", "https://api.anthropic.com", transport=an_transport)
    assert err_a is None and models_a == ["claude-sonnet-4-5"]

    ol_transport = httpx.MockTransport(
        lambda r: httpx.Response(200, json={"data": [{"id": "llama3.2:latest"}, {"id": "qwen2.5:14b"}]})
        if str(r.url) == "http://localhost:11434/v1/models"
        else httpx.Response(404)
    )
    models_o, err_o = list_models_for_provider("ollama", "", "http://localhost:11434/v1", transport=ol_transport)
    assert err_o is None and models_o == ["llama3.2:latest", "qwen2.5:14b"]
