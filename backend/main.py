"""QUANT PILOT API: REST + WebSocket streaming of live agent events.

Run:  python -m uvicorn backend.main:app --port 8000
Educational use only. Not financial advice. Trading involves risk of loss.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .agents import PIPELINE_ORDER
from .config import CONFIRM_PHRASE, ENV_PATH, INSTRUMENTS, settings
from .core.backtest import run_backtest
from .core.envfile import update_env
from .core.scalper import STRATEGIES, TEST
from .core.events import EventHub
from .core.indicators import session_info
from .core.orchestrator import Orchestrator, Services

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
log = logging.getLogger("quantpilot.api")

hub = EventHub()
services: Optional[Services] = None
orchestrator: Optional[Orchestrator] = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global services, orchestrator
    hub.bind(asyncio.get_running_loop())
    services = Services(settings, hub)
    orchestrator = Orchestrator(services)
    pump = asyncio.create_task(hub.pump())
    await orchestrator.start()
    log.info("QUANT PILOT ready · %r", settings)
    yield
    await orchestrator.stop()
    pump.cancel()


app = FastAPI(title="QUANT PILOT", version="1.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
                   allow_methods=["*"], allow_headers=["*"])


@app.exception_handler(Exception)
async def friendly_errors(_: Request, exc: Exception) -> JSONResponse:
    """Never leak stack traces to the UI."""
    log.exception("Unhandled API error")
    return JSONResponse(status_code=500, content={"ok": False, "message": "Something went wrong on the desk. It has been logged; please retry."})


def svc() -> Services:
    assert services is not None
    return services


def orch() -> Orchestrator:
    assert orchestrator is not None
    return orchestrator


# ============================================================ read endpoints
@app.get("/api/health")
async def health() -> dict:
    s = svc()
    return {"ok": True, "mode": s.mode_label(), "data_source": s.state.data_source, "execution": s.state.execution,
            "analyst": s.analyst.mode, "ai_provider": s.analyst.label, "ai_model": s.analyst.model,
            "auto_trade": s.state.auto_trade, "instruments": s.instruments(), "cycles": s.state.cycles, "ws_clients": len(hub.clients), "events_sent": hub.sent,
            "mt5_available": s.mt5.available, "mt5_connected": s.mt5.connected, "time": datetime.now(timezone.utc).isoformat()}


@app.get("/api/state")
async def state() -> dict:
    s = svc()
    return {
        "mode": s.mode_label(), "data_source": s.state.data_source, "execution": s.state.execution,
        "banner": s.state.banner, "analyst_mode": s.analyst.mode, "model": s.analyst.model,
        "ai_provider": s.analyst.label, "auto_trade": s.state.auto_trade,
        "instruments": list(INSTRUMENTS), "enabled_instruments": s.instruments(), "pipeline": PIPELINE_ORDER,
        "server_offset_s": s.mt5.server_offset_s,
        "strategy": s.strategy, "strategies": STRATEGIES, "scalper": s.scalper.to_dict(), "timeframe": s.timeframe(),
        "kpis": s.kpis(), "positions": s.positions(), "equity_curve": s.paper.equity_curve[-600:],
        "last_cycle": s.state.last_cycle,
        "session": session_info(datetime.fromtimestamp(s.clock(), tz=timezone.utc)),
        "rules": s.rules.to_dict(), "params": s.params.to_dict(),
        "mt5": s.mt5.last_health, "mt5_sync": s.state.mt5_sync, "confirm_phrase": CONFIRM_PHRASE,
        "kill_switch": s.guardian_state.kill_switch, "mt5_mode_env": settings.mt5_mode,
    }


@app.get("/api/candles")
async def candles(instrument: str = "XAUUSD", n: int = 400) -> dict:
    s = svc()
    if instrument not in INSTRUMENTS:
        return {"ok": False, "message": f"Unknown instrument {instrument}"}
    n = max(50, min(n, 2000))
    if s.state.data_source == "mt5" and s.mt5.connected:
        data = await asyncio.to_thread(s.mt5.rates, instrument, s.timeframe(), n)
    else:
        data = s.feed.candles(instrument, n)
    return {"ok": True, "instrument": instrument, "candles": data, "last_cycle": s.state.last_cycle.get(instrument)}


@app.get("/api/journal")
async def journal(limit: int = 150, outcome: Optional[str] = None) -> dict:
    s = svc()
    return {"decisions": s.db.decisions(limit, outcome), "trades": s.db.trades(200), "reviews": s.db.reviews()}


@app.get("/api/mt5/log")
async def mt5_log(limit: int = 100) -> dict:
    return {"log": svc().db.mt5_log(limit)}


# ============================================================ control endpoints
class ModeBody(BaseModel):
    data_source: Optional[str] = None
    execution: Optional[str] = None


@app.post("/api/mode")
async def set_mode(body: ModeBody) -> dict:
    s = svc()
    if body.execution == "mt5":  # MT5 orders == auto-trading ON (persisted)
        await asyncio.to_thread(s.mt5.health)
        res = orch().set_auto_trade(True)
        if not res["ok"]:
            return {"ok": False, "message": f"MT5 execution unavailable. {res['message']}"}
        return {**res, "message": "Auto-trading ON: MT5 orders will be placed automatically."}
    elif body.execution == "paper":
        if s.state.auto_trade:
            orch().set_auto_trade(False)
        s.state.execution = "paper"
    if body.data_source == "demo":
        if s.state.execution == "mt5":
            return {"ok": False, "message": "MT5 execution needs MT5 data. Switch execution to Paper first."}
        s.state.data_source = "demo"
    elif body.data_source == "mt5":
        if not s.mt5.connected:
            return {"ok": False, "message": "MT5 is not connected: staying on Demo data."}
        s.state.data_source = "mt5"
    s.state.banner = None
    s.state.last_seen_bar.clear()
    s.guardian_state.day_start_equity = s.equity()
    hub.emit("mode", {"mode": s.mode_label(), "data_source": s.state.data_source, "execution": s.state.execution,
                      "auto_trade": s.state.auto_trade})
    return {"ok": True, "mode": s.mode_label(), "data_source": s.state.data_source, "execution": s.state.execution,
            "auto_trade": s.state.auto_trade}


class StrategyBody(BaseModel):
    strategy: Optional[str] = None
    scalper: dict[str, Any] = {}


@app.post("/api/strategy")
async def set_strategy(body: StrategyBody) -> dict:
    """Switch between the real Liquidity Sweep strategy and the random 1-minute TEST scalper, or edit test settings."""
    s = svc()
    if body.scalper:
        errs = s.scalper.update(body.scalper)
        if errs:
            return {"ok": False, "message": " ".join(errs)}
        s.db.kv_set("scalper_params", s.scalper.to_dict())
    if body.strategy is not None:
        if body.strategy not in STRATEGIES:
            return {"ok": False, "message": f"Unknown strategy {body.strategy}."}
        if body.strategy == TEST and s.state.execution == "mt5" and s.mt5.account_mode() != "DEMO":
            return {"ok": False, "message": "The random test strategy only runs on a DEMO account (or the paper engine)."}
        if body.strategy != s.strategy:
            s.set_strategy(body.strategy)
            if body.strategy == TEST:
                s.toast("warning", "TEST strategy ON",
                        "Random BUY/SELL every 1-minute close, minimum lot, small TP/SL. For demonstrations only: it has no edge.")
            else:
                s.toast("success", "Liquidity Sweep strategy ON", "Back to the real strategy on 5-minute candles.")
    out = {"strategy": s.strategy, "timeframe": s.timeframe(), "scalper": s.scalper.to_dict()}
    hub.emit("strategy", out)
    return {"ok": True, **out}


class AutoTradeBody(BaseModel):
    enabled: bool


@app.post("/api/autotrade")
async def autotrade(body: AutoTradeBody) -> dict:
    """Persisted switch: when ON, the desk places real MT5 orders whenever MT5 is healthy (also after restarts)."""
    s = svc()
    if body.enabled:
        await asyncio.to_thread(s.mt5.health)
    return orch().set_auto_trade(body.enabled)


class SettingsBody(BaseModel):
    rules: dict[str, Any] = {}
    params: dict[str, Any] = {}
    validate_only: bool = False


@app.put("/api/settings")
async def update_settings(body: SettingsBody) -> dict:
    s = svc()
    errors = s.rules.validate(body.rules) if body.rules else []
    if body.params:
        p = body.params
        lo, hi = float(p.get("xau_min_depth_pips", s.params.xau_min_depth_pips)), float(p.get("xau_max_depth_pips", s.params.xau_max_depth_pips))
        if lo >= hi:
            errors.append("XAU minimum sweep depth must be below the maximum.")
        blo, bhi = float(p.get("btc_min_depth_pct", s.params.btc_min_depth_pct)), float(p.get("btc_max_depth_pct", s.params.btc_max_depth_pct))
        if blo >= bhi:
            errors.append("BTC minimum sweep depth must be below the maximum.")
        if float(p.get("displacement_mult", s.params.displacement_mult)) < 1.0:
            errors.append("Displacement multiplier must be at least 1.0x.")
        if float(p.get("tp1_rr", s.params.tp1_rr)) < s.rules.min_rr:
            errors.append(f"TP1 RR cannot be below the Guardian's minimum (1:{s.rules.min_rr:g}).")
    if errors or body.validate_only:
        return {"ok": not errors, "errors": errors}
    if body.rules:
        s.rules.update(body.rules)
        s.db.kv_set("rules", s.rules.to_dict())
    if body.params:
        s.params.update(body.params)
        s.db.kv_set("params", s.params.to_dict())
    hub.emit("settings", {"rules": s.rules.to_dict(), "params": s.params.to_dict()})
    return {"ok": True, "errors": [], "rules": s.rules.to_dict(), "params": s.params.to_dict()}


class KillBody(BaseModel):
    engaged: bool
    close_all: bool = False


@app.post("/api/kill")
async def kill(body: KillBody) -> dict:
    return await asyncio.to_thread(orch().engage_kill_switch, body.engaged, body.close_all)


class ScenarioBody(BaseModel):
    instrument: Optional[str] = None


@app.post("/api/demo/scenario")
async def demo_scenario(body: ScenarioBody) -> dict:
    return orch().run_demo_scenario(body.instrument)


@app.post("/api/paper/close/{pos_id}")
async def paper_close(pos_id: str) -> dict:
    s = svc()
    pos = s.paper.positions.get(pos_id)
    if not pos:
        return {"ok": False, "message": "Position not found (it may have just closed)."}
    s.paper._close(pos, s.last_price(pos.instrument), "Manual close", s.clock())
    d = pos.model_dump()
    s.db.record_trade(d)
    hub.emit("position_event", {"instrument": pos.instrument, "type": "manual", "position": d})
    return {"ok": True, "position": d}


class BacktestBody(BaseModel):
    instrument: str = "XAUUSD"
    days: int = 45
    seed: int = 42


@app.post("/api/backtest")
async def backtest(body: BacktestBody) -> dict:
    s = svc()
    if body.instrument not in INSTRUMENTS:
        return {"ok": False, "message": "Unknown instrument"}
    days = max(10, min(body.days, 180))

    def prog(x: float) -> None:
        hub.emit("backtest_progress", {"progress": round(x, 3)})

    res = await asyncio.to_thread(run_backtest, body.instrument, days, s.rules, s.params, settings.starting_balance, None, body.seed, prog)
    return {"ok": True, **res}


@app.post("/api/review")
async def review_now() -> dict:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    text = await asyncio.to_thread(orch().write_review, day)
    return {"ok": True, "day": day, "text": text}


# ============================================================ MT5 endpoints
@app.get("/api/mt5/status")
async def mt5_status() -> dict:
    s = svc()
    return {**(await asyncio.to_thread(s.mt5.health)), "mode": s.mode_label()}


@app.get("/api/mt5/symbols")
async def mt5_symbols() -> dict:
    s = svc()
    return {"candidates": await asyncio.to_thread(s.mt5.detect_symbols), "mapping": s.mt5.symbol_map}


class SymbolMapBody(BaseModel):
    mapping: dict[str, str]


@app.put("/api/mt5/symbols")
async def mt5_set_symbols(body: SymbolMapBody) -> dict:
    s = svc()
    s.mt5.set_symbol_map(body.mapping)
    h = await asyncio.to_thread(s.mt5.health)
    return {"ok": True, "mapping": s.mt5.symbol_map, "symbols": h.get("symbols", {})}


class LiveBody(BaseModel):
    enable: bool
    phrase: str = ""


@app.post("/api/mt5/live")
async def mt5_live(body: LiveBody) -> dict:
    s = svc()
    login = s.mt5.current_login()
    if not body.enable:
        s.mt5.unlock_live(False)
        if s.state.execution == "mt5" and s.mt5.account_mode() != "DEMO":
            orch().set_auto_trade(False)
        return {"ok": True, "live_unlocked": False, "message": "Live trading locked. DEMO ACCOUNT ONLY."}
    if settings.mt5_mode != "live":
        return {"ok": False, "live_unlocked": False,
                "message": "Live is hard-disabled: set MT5_MODE=live in .env and restart to allow unlocking."}
    if login is None:
        return {"ok": False, "live_unlocked": False, "message": "Log in to your MT5 account first."}
    if body.phrase.strip() != CONFIRM_PHRASE:
        return {"ok": False, "live_unlocked": False, "message": f'Type exactly "{CONFIRM_PHRASE}" to unlock live trading.'}
    s.mt5.unlock_live(True)
    await asyncio.to_thread(s.mt5.health)
    s.toast("error", "LIVE TRADING UNLOCKED", f"Account #{login}: orders may now be sent to a real-money account. Risk of loss is real.")
    return {"ok": True, "live_unlocked": True,
            "message": f"Live trading unlocked for account #{login} (remembered across restarts; another account must confirm again)."}


class LoginBody(BaseModel):
    login: int
    password: str
    server: str
    path: str = ""


@app.post("/api/mt5/login")
async def mt5_login(body: LoginBody) -> dict:
    """Log in to any MT5 account from the app. On success the credentials are saved to the local .env."""
    s = svc()
    if not s.mt5.available:
        return {"ok": False, "message": s.mt5.unavailable_reason()}
    if body.login <= 0 or not body.password or not body.server.strip():
        return {"ok": False, "message": "Enter your MT5 login number, password and server name."}
    s.mt5.set_credentials(body.login, body.password, body.server, body.path)
    await asyncio.to_thread(s.mt5.connect)
    h = await asyncio.to_thread(s.mt5.health)
    acc = h.get("account") or {}
    if not h.get("connected") or int(acc.get("login") or 0) != body.login:
        issue = next((i for i in h.get("issues", []) if i["code"] in ("account_mismatch", "terminal", "account")), None)
        msg = s.mt5.login_error or (issue["message"] if issue else "Login failed.")
        return {"ok": False, "message": f"Could not log in to {body.login} @ {body.server}: {msg} "
                                        "Check the login, the (master) password and the exact server name shown in MT5.",
                "health": h}
    update_env(ENV_PATH, {"MT5_LOGIN": body.login, "MT5_PASSWORD": body.password, "MT5_SERVER": body.server.strip(),
                          **({"MT5_PATH": body.path.strip().strip('"')} if body.path.strip() else {}),
                          "DEMO_MODE": "false"})
    s.state.last_seen_bar.clear()
    s.state.last_cycle.clear()  # scans from the previous account/broker no longer apply
    s.state.mt5_sync = {"positions": [], "deals": []}
    orch().resume_auto_trade()
    if s.state.data_source != "mt5":
        s.state.data_source, s.state.banner = "mt5", None
    s.toast("success", "MT5 connected", f"{acc.get('name', '')} · #{acc.get('login')} @ {acc.get('server')} ({acc.get('trade_mode')})")
    hub.emit("mt5_status", {**h, "mode": s.mode_label(), "auto_trade": s.state.auto_trade})
    return {"ok": True, "message": f"Logged in to #{acc.get('login')} @ {acc.get('server')} ({acc.get('trade_mode')}). Saved to .env.",
            "health": h, "mode": s.mode_label(), "auto_trade": s.state.auto_trade}


class TestOrderBody(BaseModel):
    instrument: str = "XAUUSD"


@app.post("/api/mt5/test-order")
async def mt5_test_order(body: TestOrderBody) -> dict:
    s = svc()
    if not s.mt5.is_ready():
        h = s.mt5.last_health
        return {"ok": False, "message": h["issues"][0]["fix"] if h.get("issues") else "MT5 is not connected."}
    res = await asyncio.to_thread(s.mt5.send_test_order, body.instrument, 3.0)
    s.toast("success" if res.get("ok") else "error", "MT5 test order", res.get("message", ""))
    return res


@app.post("/api/mt5/close/{ticket}")
async def mt5_close(ticket: int) -> dict:
    res = await asyncio.to_thread(svc().mt5.close_position, ticket, None, "Manual close")
    return res.to_dict()


@app.post("/api/mt5/reconnect")
async def mt5_reconnect() -> dict:
    s = svc()
    await asyncio.to_thread(s.mt5.connect)
    return await asyncio.to_thread(s.mt5.health)


# ============================================================ websocket
@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    await websocket.accept()
    hub.clients.add(websocket)
    s = svc()
    await websocket.send_json({"type": "hello", "data": {"mode": s.mode_label(), "pipeline": PIPELINE_ORDER}})
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_json({"type": "pong", "data": {}})
    except WebSocketDisconnect:
        pass
    finally:
        hub.clients.discard(websocket)
