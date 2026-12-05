"""Auto-trade lifecycle with a fake MT5: persisted switch, real-account gate, resume after restart."""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

from backend.config import Settings
from backend.core.events import EventHub
from backend.core.orchestrator import Orchestrator, Services

from .conftest import FakeMT5


def _desk(tmp_path, mt5: FakeMT5, **over) -> tuple[Services, Orchestrator]:
    s = dataclasses.replace(Settings(), db_path=str(tmp_path / "qp.db"), demo_mode=False, mt5_login=1,
                            mt5_password="secret", mt5_server="Test-Demo", mt5_path="", ai_provider="none", **over)
    svc = Services(s, EventHub(), mt5_module=mt5)
    svc.mt5.connect()
    svc.mt5.health()
    return svc, Orchestrator(svc)


def test_auto_trade_on_demo_account_switches_to_mt5_orders_and_persists(tmp_path):
    svc, orch = _desk(tmp_path, FakeMT5())
    assert svc.analyst.mode == "mock"  # no AI key: rule-based judge
    res = orch.set_auto_trade(True)
    assert res["ok"] and svc.state.execution == "mt5" and svc.state.data_source == "mt5"
    # restart: a new desk on the same DB resumes auto-trading without any click
    svc2, orch2 = _desk(tmp_path, FakeMT5())
    assert svc2.state.auto_trade
    assert orch2.resume_auto_trade(announce=False) and svc2.state.execution == "mt5"
    orch2.set_auto_trade(False)
    assert svc2.state.execution == "paper" and not svc2.db.kv_get("auto_trade")


def test_real_account_needs_live_env_and_one_time_unlock(tmp_path):
    svc, orch = _desk(tmp_path, FakeMT5(trade_mode=2))
    res = orch.set_auto_trade(True)
    assert not res["ok"] and "MT5_MODE=live" in res["message"]
    svc, orch = _desk(tmp_path, FakeMT5(trade_mode=2), mt5_mode="live")
    assert not orch.set_auto_trade(True)["ok"]
    svc.mt5.unlock_live(True)
    assert orch.set_auto_trade(True)["ok"] and svc.mode_label() == "MT5 LIVE"


def test_terminal_offline_pauses_auto_trade(tmp_path):
    mt5 = FakeMT5()
    mt5.terminal_info = lambda: SimpleNamespace(name="MT5", company="x", trade_allowed=True, connected=False, ping_last=0)
    svc, orch = _desk(tmp_path, mt5)
    svc.set_auto_trade(True)
    assert not orch.resume_auto_trade(announce=False)
    assert svc.state.execution == "paper" and "paused" in (svc.state.banner or "")


def test_closed_mt5_trades_are_journaled_once(tmp_path):
    mt5 = FakeMT5()
    D = SimpleNamespace
    mt5.history_deals_get = lambda a, b: (
        D(ticket=1, position_id=42, symbol="XAUUSD", type=1, entry=0, volume=0.1, price=2650.0, profit=0.0, commission=0.0,
          swap=0.0, fee=0.0, time=100, magic=20260101, comment="QuantPilot|sig-a", reason=3),
        D(ticket=2, position_id=42, symbol="XAUUSD", type=0, entry=1, volume=0.1, price=2646.0, profit=40.0, commission=0.0,
          swap=0.0, fee=0.0, time=200, magic=20260101, comment="[tp 2646.00]", reason=5),
    )
    svc, orch = _desk(tmp_path, mt5)
    assert orch.record_closed_mt5_trades() == 1
    assert orch.record_closed_mt5_trades() == 0
    t = svc.db.trades()[0]
    assert t["venue"] == "mt5" and t["direction"] == "SHORT" and t["pnl"] == 40.0 and t["reason"] == "Take profit"
