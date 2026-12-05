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
