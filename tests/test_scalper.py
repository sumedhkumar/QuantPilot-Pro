"""Random 1-minute TEST scalper: setup geometry, demo-only gate, full pipeline on a fake MT5, max-hold close."""
from __future__ import annotations

import dataclasses
import random
import time

from backend.config import Settings
from backend.core.events import EventHub
from backend.core.indicators import to_frame
from backend.core.engine import Engine
from backend.strategies import REGISTRY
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


def _desk(tmp_path, mt5, **over) -> Engine:
    s = dataclasses.replace(Settings(), db_path=str(tmp_path / "qp.db"), demo_mode=False, mt5_login=1, mt5_password="x",
                            mt5_server="Test-Demo", mt5_path="", ai_provider="none", **over)
    e = Engine(s, EventHub(), mt5_module=mt5)
    e.accounts["mt5-main"].adapter.connect()
    e.accounts["mt5-main"].adapter.health()
    return e


def test_pipeline_places_random_test_trade_with_tp_sl_and_closes_at_max_hold(tmp_path):
    mt5 = FakeMT5Bars()
    e = _desk(tmp_path, mt5)
    res = e.create_deployment(TEST, "mt5-main", ["XAUUSD"])  # activating also switches auto-trading on
    assert res["ok"], res
    dep = res["deployment"]["id"]
    assert e.accounts["mt5-main"].armed
    assert e.timeframe_for(e.deployments[dep])[0] == "M1"
    ctx = e.run_pipeline(dep, "XAUUSD")
    assert ctx.outcome == "taken", [(r.agent, r.summary) for r in ctx.trace]
    req = [r for r in mt5.sent if "position" not in r][-1]
    assert req["volume"] == 0.01 and req["sl"] and req["tp"] and req["comment"].startswith("QP_Test")
    # one trade per symbol: the next cycle waits while the test trade is open
    ctx2 = e.run_pipeline(dep, "XAUUSD")
    assert ctx2.outcome != "taken" and any("waiting" in r.summary for r in ctx2.trace)
    # max hold reached -> closed by the bridge
    meta = e.bridge.meta[str(ctx.execution["ticket"])]
    assert meta["deployment_id"] == dep and meta["strategy"] == TEST and meta["account_id"] == "mt5-main"
    meta["opened_ts"] -= REGISTRY[TEST].typed(e.deployments[dep]["params"]).max_hold_s + 1
    ev = e.bridge.manage_positions()
    assert any(x["type"] == "test_timeout" and x["ok"] for x in ev) and not mt5.positions


def test_real_account_never_runs_test_scalper(tmp_path):
    from backend.config import CONFIRM_PHRASE

    mt5 = FakeMT5Bars(trade_mode=2)
    e = _desk(tmp_path, mt5, mt5_mode="live")
    assert e.unlock_live("mt5-main", True, CONFIRM_PHRASE)["ok"]
    assert e.arm_account("mt5-main", True)["ok"]  # real strategies may run on an unlocked real account...
    res = e.create_deployment(TEST, "mt5-main", ["XAUUSD"])
    assert not res["ok"] and "paper, demo or testnet" in res["message"]  # ...the test scalper cannot be activated
    # and even a deployment forced into the database is vetoed by AEGIS
    dep = {"id": "dep-forced", "strategy": TEST, "account_id": "mt5-main", "instruments": ["XAUUSD"],
           "params": REGISTRY[TEST].default_params(), "status": "active"}
    e.db.save_deployment(dep)
    e.deployments[dep["id"]] = dep
    ctx = e.run_pipeline("dep-forced", "XAUUSD")
    assert ctx.outcome == "vetoed" and not [r for r in mt5.sent if "position" not in r]


def test_fixed_lot_cannot_exceed_the_test_scalper_cap(tmp_path):
    mt5 = FakeMT5Bars()
    e = _desk(tmp_path, mt5)
    res = e.create_deployment(TEST, "mt5-main", ["XAUUSD"], {"lot_mode": "fixed", "fixed_lot": 1000})
    assert res["ok"], res
    ctx = e.run_pipeline(res["deployment"]["id"], "XAUUSD")
    assert ctx.outcome == "taken" and mt5.sent[-1]["volume"] == 1.0
