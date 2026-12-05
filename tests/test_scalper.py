"""Random 1-minute TEST scalper: setup geometry, demo-only gate, full pipeline on a fake MT5, max-hold close."""
from __future__ import annotations

import dataclasses
import random
import time

from backend.config import Settings
from backend.core.events import EventHub
from backend.core.indicators import to_frame
from backend.core.orchestrator import Orchestrator, Services
from backend.core.risk import GuardianState, RiskRules, evaluate_scalper
from backend.core.scalper import TEST, ScalperParams, random_setup

from .conftest import FakeMT5, make_candles


def test_random_setup_geometry_and_min_distance():
    df = to_frame(make_candles(60))
    for seed in range(20):
        s = random_setup(df, "XAUUSD", ScalperParams(), bid=2650.0, ask=2650.2, min_distance=1.5, rng=random.Random(seed))
        assert s is not None and s.take_profit_1 == s.take_profit_2
        if s.direction == "LONG":
            assert s.entry_price == 2650.2 and s.stop_loss <= 2650.2 - 1.5 and s.take_profit_1 >= 2650.2 + 1.5
        else:
            assert s.entry_price == 2650.0 and s.stop_loss >= 2651.5 and s.take_profit_1 <= 2648.5


def _gate(**over):
    base = dict(instrument="XAUUSD", spread_points=20, equity=10000.0, open_trades=0, symbol_has_open_test_trade=False,
                account_mode="DEMO", bar_age_s=10, bar_seconds=60, volume=0.01)
    base.update(over)
    return {c.name: c.passed for c in evaluate_scalper(RiskRules(), GuardianState(day_start_equity=10000.0), **base)}


def test_scalper_gate_is_demo_only_and_one_per_symbol():
    assert all(_gate().values())
    assert not _gate(account_mode="REAL")["Demo account only"]
    assert _gate(account_mode=None)["Demo account only"]  # paper engine
    assert not _gate(symbol_has_open_test_trade=True)["One test trade per symbol"]
    assert not _gate(bar_age_s=400)["Fresh bar"]


class FakeMT5Bars(FakeMT5):
    TIMEFRAME_M1 = 1

    def copy_rates_from_pos(self, sym, tf, start, count):
        now = int(time.time()) // 60 * 60 - 60  # last closed 1-minute bar
        bars = make_candles(count, start=now - (count - 1) * 60, price=2650.0, step=0.3)
        for i, b in enumerate(bars):
            b["time"] = now - (count - 1 - i) * 60
            b["tick_volume"] = b.pop("volume")
        return bars


def test_pipeline_places_random_test_trade_with_tp_sl_and_closes_at_max_hold(tmp_path):
    mt5 = FakeMT5Bars()
    s = dataclasses.replace(Settings(), db_path=str(tmp_path / "qp.db"), demo_mode=False, mt5_login=1, mt5_password="x",
                            mt5_server="Test-Demo", mt5_path="", ai_provider="none")
    svc = Services(s, EventHub(), mt5_module=mt5)
    svc.mt5.connect()
    svc.mt5.health()
    orch = Orchestrator(svc)
    svc.set_strategy(TEST)
    assert orch.set_auto_trade(True)["ok"]
    assert svc.timeframe() == "M1"
    ctx = orch.run_pipeline("XAUUSD")
    assert ctx.outcome == "taken", [(r.agent, r.summary) for r in ctx.trace]
    req = [r for r in mt5.sent if "position" not in r][-1]
    assert req["volume"] == 0.01 and req["sl"] and req["tp"] and req["comment"].startswith("QP|TEST-XAUUSD")
    # one trade per symbol: the next cycle waits while the test trade is open
    svc.state.mt5_sync = svc.mt5.sync()
    ctx2 = orch.run_pipeline("XAUUSD")
    assert ctx2.outcome != "taken" and any("waiting" in r.summary for r in ctx2.trace)
    # max hold reached -> closed by the bridge
    meta = svc.mt5.meta[str(ctx.execution["ticket"])]
    meta["opened_ts"] -= svc.scalper.max_hold_s + 1
    ev = svc.mt5.manage_positions()
    assert any(e["type"] == "test_timeout" and e["ok"] for e in ev) and not mt5.positions


def test_real_account_never_runs_test_scalper(tmp_path):
    mt5 = FakeMT5Bars(trade_mode=2)
    s = dataclasses.replace(Settings(), db_path=str(tmp_path / "qp.db"), demo_mode=False, mt5_login=1, mt5_password="x",
                            mt5_server="Test-Live", mt5_path="", ai_provider="none", mt5_mode="live")
    svc = Services(s, EventHub(), mt5_module=mt5)
    svc.mt5.connect()
    svc.mt5.health()
    svc.mt5.unlock_live(True)
    orch = Orchestrator(svc)
    assert orch.set_auto_trade(True)["ok"]  # real strategy may run on an unlocked real account...
    svc.set_strategy(TEST)
    ctx = orch.run_pipeline("XAUUSD")
    assert ctx.outcome == "vetoed" and not [r for r in mt5.sent if "position" not in r]  # ...the test scalper never
