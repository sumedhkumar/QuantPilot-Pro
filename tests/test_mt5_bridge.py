"""MT5 bridge tests with a mocked MetaTrader5 module: sizing, stops, retcodes, idempotency, safety."""
from __future__ import annotations

from types import SimpleNamespace

from backend.core.mt5_client import MT5Bridge, retcode_message

from .conftest import FakeMT5


def _bridge(db, mt5: FakeMT5, **kw) -> MT5Bridge:
    b = MT5Bridge(db, login=1, password="secret", server="Test-Demo", path="", magic=20260101, mt5_module=mt5, **kw)
    b.connect()
    b.health()
    return b


def _order(b: MT5Bridge, sid: str = "sig-1", direction: str = "LONG", sl: float = 2648.0, tp1: float = 2654.0, tp2: float = 2656.0, vol: float = 0.337):
    return b.place_order(signal_id=sid, instrument="XAUUSD", direction=direction, volume=vol, sl=sl, tp1=tp1, tp2=tp2, cooldown_s=0)


def test_health_reports_account_and_ping(tmp_db):
    b = _bridge(tmp_db, FakeMT5())
    h = b.last_health
    assert h["connected"] and h["account"]["trade_mode"] == "DEMO" and h["ping_ms"] == 42.0
    assert "password" not in str(h).lower()
    assert b.is_ready()


def test_places_order_with_normalized_volume_sl_tp_and_magic(tmp_db):
    mt5 = FakeMT5()
    b = _bridge(tmp_db, mt5)
    res = _order(b)
    assert res.ok, res.message
    req = mt5.sent[-1]
    assert req["volume"] == 0.33 and req["sl"] == 2648.0 and req["tp"] == 2656.0
    assert req["magic"] == 20260101 and req["comment"].startswith("QP|sig-1") and len(req["comment"]) <= 26
    assert req["type_filling"] == FakeMT5.ORDER_FILLING_IOC  # flags=2 -> IOC first
    assert res.ticket == mt5.positions[0].ticket
    assert mt5.checked, "order_check must run before order_send"


def test_long_real_signal_id_still_places(tmp_db):
    """Real Hunter IDs are long (merged level names + timestamp); the MT5 comment must stay under the limit."""
    mt5 = FakeMT5()
    b = _bridge(tmp_db, mt5)
    sid = "XAUUSD-PDL+SWING_4H_LOW+EQL-1764619200"
    res = _order(b, sid=sid)
    assert res.ok, res.message
    assert len(mt5.sent[-1]["comment"]) <= 26 and b.meta[str(res.ticket)]["signal_id"] == sid


def test_idempotency_same_signal_never_double_places(tmp_db):
    mt5 = FakeMT5()
    b = _bridge(tmp_db, mt5)
    assert _order(b).ok
    second = _order(b)
    assert not second.ok and second.duplicate
    assert len([r for r in mt5.sent if "position" not in r]) == 1
    # a fresh bridge on the same DB (simulated restart) must also refuse
    b2 = _bridge(tmp_db, mt5)
    assert _order(b2).duplicate


def test_invalid_stops_rejected_before_send(tmp_db):
    mt5 = FakeMT5()
    b = _bridge(tmp_db, mt5)
    res = _order(b, sl=2651.0)  # SL above buy price
    assert not res.ok and "below the buy price" in res.message
    assert mt5.sent == []


def test_stops_level_enforced(tmp_db):
    mt5 = FakeMT5(stops_level=500)  # 5.00 minimum distance
    b = _bridge(tmp_db, mt5)
    res = _order(b, sl=2648.0)
    assert not res.ok and "broker minimum" in res.message


def test_order_check_failure_blocks_send(tmp_db):
    mt5 = FakeMT5(check_retcode=10016)
    b = _bridge(tmp_db, mt5)
    res = _order(b)
    assert not res.ok and mt5.sent == []


def test_retcode_handling_human_messages(tmp_db):
    mt5 = FakeMT5(send_retcode=10019)
    b = _bridge(tmp_db, mt5)
    res = _order(b)
    assert not res.ok and res.retcode == 10019 and "Not enough money" in res.message
    assert "Market is closed" in retcode_message(10018)
    assert "Algo Trading" in retcode_message(10027)


def test_real_account_refused_without_live_unlock(tmp_db):
    mt5 = FakeMT5(trade_mode=2)
    b = _bridge(tmp_db, mt5)
    res = _order(b)
    assert not res.ok and "DEMO ACCOUNT ONLY" in res.message and mt5.sent == []
    b.unlock_live(True)  # confirmation alone is not enough without MT5_MODE=live
    assert not b.live_unlocked and not _order(b, sid="sig-2").ok
    tmp_db.kv_set("live_unlocked_logins", [])
    b2 = _bridge(tmp_db, mt5, allow_live_env=True)
    assert not b2.live_unlocked and not _order(b2, sid="sig-3").ok
    b2.unlock_live(True)
    assert b2.live_unlocked and _order(b2, sid="sig-4").ok


def test_live_unlock_is_remembered_per_account(tmp_db):
    mt5 = FakeMT5(trade_mode=2)
    b = _bridge(tmp_db, mt5, allow_live_env=True)
    b.unlock_live(True)
    b_restart = _bridge(tmp_db, mt5, allow_live_env=True)  # same DB = app restart
    assert b_restart.live_unlocked
    other = FakeMT5(trade_mode=2)
    other.account_login = 777
    b_other = MT5Bridge(tmp_db, login=777, password="x", server="Other-Live", path="", magic=20260101,
                        mt5_module=other, allow_live_env=True)
    b_other.connect()
    b_other.health()
    assert not b_other.live_unlocked  # a different account must confirm again


def test_server_time_converted_to_utc(tmp_db):
    import time as _t

    mt5 = FakeMT5()
    offset = 3 * 3600  # broker on UTC+3
    mt5.symbol_info_tick = lambda sym: SimpleNamespace(bid=2650.0, ask=2650.2, time=int(_t.time()) + offset - 2)
    bar_server_time = 1_767_258_000 + offset
    mt5.copy_rates_from_pos = lambda sym, tf, start, count: [
        {"time": bar_server_time, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "tick_volume": 10}]
    b = _bridge(tmp_db, mt5)
    assert b.server_offset_s == offset and b.server_offset_trusted
    assert b.rates("XAUUSD")[0]["time"] == 1_767_258_000
    # stale tick (market closed): the last trusted offset for this server is kept
    mt5.symbol_info_tick = lambda sym: SimpleNamespace(bid=2650.0, ask=2650.2, time=int(_t.time()) - 4000)
    b2 = _bridge(tmp_db, mt5)
    assert b2.server_offset_s == offset


def test_auto_map_symbols_when_default_missing(tmp_db):
    mt5 = FakeMT5()
    mt5.symbol_select = lambda sym, enable=True: sym in ("XAUUSDm", "BTCUSDm")
    mt5.symbols_get = lambda: [SimpleNamespace(name=n) for n in ("XAUUSDm", "BTCUSDm", "EURUSDm")]
    b = _bridge(tmp_db, mt5)
    assert b.sym("XAUUSD") == "XAUUSDm" and b.sym("BTCUSD") == "BTCUSDm"
    assert b.enabled_instruments() == ["XAUUSD", "BTCUSD"]


def test_missing_btc_symbol_disables_only_btc(tmp_db):
    mt5 = FakeMT5()
    mt5.symbol_select = lambda sym, enable=True: sym == "XAUUSD"
    mt5.symbols_get = lambda: [SimpleNamespace(name=n) for n in ("XAUUSD", "EURUSD")]
    b = _bridge(tmp_db, mt5)
    assert b.enabled_instruments() == ["XAUUSD"] and b.is_ready()


def test_tp1_with_min_lot_moves_to_breakeven_instead_of_partial(tmp_db):
    mt5 = FakeMT5()
    b = _bridge(tmp_db, mt5)
    res = _order(b, vol=0.01)
    pos = mt5.positions[0]
    pos.price_current = 2654.5  # beyond TP1 and 1R
    ev = b.manage_positions()
    assert pos.volume == 0.01  # not split
    assert pos.sl >= round(b.meta[str(res.ticket)]["entry"], 5)  # protected at break-even (then trailed)
    assert b.meta[str(res.ticket)]["tp1_hit"]
    assert not any(e["type"] == "tp1" for e in ev)


def test_closed_trades_capture_pnl_with_costs(tmp_db):
    mt5 = FakeMT5()
    b = _bridge(tmp_db, mt5)
    D = SimpleNamespace
    mt5.history_deals_get = lambda a, c: (
        D(ticket=1, position_id=5001, symbol="XAUUSD", type=0, entry=0, volume=0.2, price=2650.0, profit=0.0,
          commission=-1.0, swap=0.0, fee=0.0, time=1000, magic=20260101, comment="QuantPilot|sig-x", reason=3),
        D(ticket=2, position_id=5001, symbol="XAUUSD", type=1, entry=1, volume=0.1, price=2654.0, profit=40.0,
          commission=-0.5, swap=0.0, fee=0.0, time=2000, magic=20260101, comment="QP|Partial", reason=3),
        D(ticket=3, position_id=5001, symbol="XAUUSD", type=1, entry=1, volume=0.1, price=2650.0, profit=0.0,
          commission=-0.5, swap=-0.2, fee=0.0, time=3000, magic=20260101, comment="[sl 2650.00]", reason=4),
        # someone else's EA: ignored
        D(ticket=4, position_id=6001, symbol="XAUUSD", type=0, entry=0, volume=1.0, price=2600.0, profit=0.0,
          commission=0.0, swap=0.0, fee=0.0, time=1000, magic=1, comment="", reason=3),
        D(ticket=5, position_id=6001, symbol="XAUUSD", type=1, entry=1, volume=1.0, price=2610.0, profit=1000.0,
          commission=0.0, swap=0.0, fee=0.0, time=1500, magic=1, comment="", reason=3),
    )
    trades = b.closed_trades()
    assert len(trades) == 1
    t = trades[0]
    assert t["id"] == "mt5-5001" and t["direction"] == "LONG" and t["signal_id"] == "sig-x"
    assert t["realized_pnl"] == 37.8 and t["close_reason"] == "Stop loss" and t["exit_price"] == 2650.0
    tmp_db.record_trade(t)
    assert tmp_db.trades()[0]["venue"] == "mt5"


def test_manage_breakeven_partial_and_trailing(tmp_db):
    mt5 = FakeMT5()
    b = _bridge(tmp_db, mt5)
    res = _order(b, vol=0.5)
    pos = mt5.positions[0]
    entry = b.meta[str(res.ticket)]["entry"]
    r = entry - 2648.0
    pos.price_current = entry + r + 0.1  # beyond 1R
    b.manage_positions()
    assert pos.sl == round(entry, 5)
    pos.price_current = 2654.5  # beyond TP1
    ev = b.manage_positions()
    assert any(e["type"] == "tp1" for e in ev)
    assert pos.volume == 0.25


def test_symbol_detection_and_mapping(tmp_db):
    b = _bridge(tmp_db, FakeMT5())
    c = b.detect_symbols()
    assert "XAUUSD" in c["XAUUSD"] and "GOLD" in c["XAUUSD"] and c["BTCUSD"] == ["BTCUSD"]
    b.set_symbol_map({"XAUUSD": "XAUUSDm"})
    assert b.sym("XAUUSD") == "XAUUSDm"
    assert any(i["code"] == "symbol_XAUUSD" for i in b.health()["issues"])


def test_algo_trading_disabled_is_reported(tmp_db):
    mt5 = FakeMT5()
    mt5.terminal_info = lambda: SimpleNamespace(name="MT5", company="x", trade_allowed=False, connected=True, ping_last=0)
    b = _bridge(tmp_db, mt5)
    assert any(i["code"] == "algo" for i in b.last_health["issues"]) and not b.is_ready()


def test_wrong_account_blocks_orders(tmp_db):
    mt5 = FakeMT5()
    mt5.account_login = 999  # terminal logged in to a different account
    mt5.login_ok = False  # configured credentials rejected
    b = _bridge(tmp_db, mt5)
    codes = [i["code"] for i in b.last_health["issues"]]
    assert "account_mismatch" in codes and not b.is_ready()
    assert "secret" not in str(b.last_health)


def test_connect_retries_initialize_with_credentials_after_auth_failure(tmp_db):
    mt5 = FakeMT5()
    calls = []

    def initialize(**kw):
        calls.append(kw)
        return "login" in kw  # terminal stuck on a stale account: plain attach fails with -6

    mt5.initialize = initialize
    b = _bridge(tmp_db, mt5)
    assert b.connected and b.is_ready()
    assert calls[-1]["login"] == 1 and calls[-1]["server"] == "Test-Demo"


def test_unavailable_module(tmp_db):
    b = MT5Bridge(tmp_db, login=0, password="", server="", path="", magic=1)
    b.mt5 = None
    assert not b.connect()
    assert b.health()["issues"][0]["code"] == "unavailable"
