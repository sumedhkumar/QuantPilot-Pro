"""QUANT PILOT API: REST + WebSocket streaming of live agent events.

Run:  python -m uvicorn backend.main:app --port 8765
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
from .brokers import BROKERS
from .brokers.base import TF_SECONDS
from .config import CONFIRM_PHRASE, settings
from .core.backtest import run_backtest
from .core.demo_data import demo_supported
from .core.engine import Engine
from .core.events import EventHub
from .core.scalper import TEST
from .strategies import REGISTRY

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
log = logging.getLogger("quantpilot.api")

hub = EventHub()
engine: Optional[Engine] = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global engine
    hub.bind(asyncio.get_running_loop())
    engine = Engine(settings, hub)
    pump = asyncio.create_task(hub.pump())
    await engine.start()
    log.info("QUANT PILOT ready · %r", settings)
    yield
    await engine.stop()
    pump.cancel()


app = FastAPI(title="QUANT PILOT", version="2.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
                   allow_methods=["*"], allow_headers=["*"])


@app.exception_handler(Exception)
async def friendly_errors(_: Request, exc: Exception) -> JSONResponse:
    """Never leak stack traces to the UI."""
    log.exception("Unhandled API error")
    return JSONResponse(status_code=500, content={"ok": False, "message": "Something went wrong on the desk. It has been logged; please retry."})


def eng() -> Engine:
    assert engine is not None
    return engine


def _mt5_rt(e: Engine):
    return next((rt for rt in e.accounts.values() if rt.kind == "mt5" and rt.enabled), None) or \
        next((rt for rt in e.accounts.values() if rt.kind == "mt5"), None)


# ============================================================ read endpoints
@app.get("/api/health")
async def health() -> dict:
    e = eng()
    return {"ok": True, "mode": e.mode_label(), "analyst": e.analyst.mode, "ai_provider": e.analyst.label,
            "ai_model": e.analyst.model, "accounts": len(e.accounts),
            "deployments": len([d for d in e.deployments.values() if d["status"] == "active"]),
            "cycles": e.cycles, "ws_clients": len(hub.clients), "events_sent": hub.sent,
            "mt5_available": e.bridge.available, "mt5_connected": e.bridge.connected,
            "kill_switch": e.kill_engaged, "time": datetime.now(timezone.utc).isoformat()}


@app.get("/api/state")
async def state() -> dict:
    return await asyncio.to_thread(eng().state)


@app.get("/api/session")
async def session() -> dict:
    from .core.indicators import session_info

    e = eng()
    return session_info(datetime.fromtimestamp(e.clock(), tz=timezone.utc))


@app.get("/api/candles")
async def candles(instrument: str = "XAUUSD", n: int = 400, source: Optional[str] = None, tf: str = "M5") -> dict:
    e = eng()
    n = max(50, min(n, 2000))
    if tf not in TF_SECONDS:
        return {"ok": False, "message": f"Unknown timeframe {tf}."}
    data, src = await asyncio.to_thread(e.candles, instrument, source, tf, n)
    if not data:
        return {"ok": False, "instrument": instrument, "candles": [], "source": src, "tf": tf,
                "message": f"No {instrument} data from {source or 'Demo'}."}
    return {"ok": True, "instrument": instrument, "candles": data, "source": src, "tf": tf,
            "last_cycle": e.latest_cycle(instrument)}


@app.get("/api/journal")
async def journal(limit: int = 150, outcome: Optional[str] = None) -> dict:
    e = eng()
    return {"decisions": e.db.decisions(limit, outcome), "trades": e.db.trades(300), "reviews": e.db.reviews()}


@app.get("/api/events")
async def events(limit: int = 250) -> dict:
    return {"events": eng().db.events(max(1, min(limit, 600)))}


@app.get("/api/instruments")
async def instruments(account: Optional[str] = None, strategy: Optional[str] = None, refresh: bool = False) -> dict:
    e = eng()
    if refresh and account:
        try:
            await asyncio.to_thread(e.refresh_instruments, account)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": f"Could not refresh the instrument list: {exc}"}
    items = await asyncio.to_thread(e.instruments_for, account, strategy)
    return {"ok": True, "account": account, "strategy": strategy, "instruments": items}


@app.get("/api/mt5/log")
async def mt5_log(limit: int = 100) -> dict:
    return {"log": eng().db.mt5_log(limit)}


# ============================================================ accounts
class AccountBody(BaseModel):
    broker: str = "paper"
    label: str = ""
    config: dict[str, Any] = {}
    secrets: dict[str, str] = {}
    enabled: Optional[bool] = None


@app.get("/api/accounts")
async def list_accounts() -> dict:
    e = eng()
    return {"accounts": [e.account_info(rt) for rt in e.accounts.values()], "brokers": BROKERS}


@app.post("/api/accounts")
async def create_account(body: AccountBody) -> dict:
    return await eng().create_account(body.broker, body.label, body.config, body.secrets)


@app.put("/api/accounts/{account_id}")
async def update_account(account_id: str, body: AccountBody) -> dict:
    return await eng().update_account(account_id, body.label or None, body.config or None, body.secrets or None, body.enabled)


@app.delete("/api/accounts/{account_id}")
async def delete_account(account_id: str) -> dict:
    return await asyncio.to_thread(eng().delete_account, account_id)


@app.post("/api/accounts/test")
async def test_new_account(body: AccountBody) -> dict:
    return await eng().test_account(body.broker, body.config, body.secrets)


@app.post("/api/accounts/{account_id}/test")
async def test_account(account_id: str, body: AccountBody) -> dict:
    e = eng()
    rt = e.accounts.get(account_id)
    if rt is None:
        return {"ok": False, "message": "Account not found."}
    return await e.test_account(rt.kind, {**(rt.record.get("config") or {}), **body.config}, body.secrets, account_id)


@app.post("/api/accounts/{account_id}/reconnect")
async def reconnect_account(account_id: str) -> dict:
    e = eng()
    rt = e.accounts.get(account_id)
    if rt is None:
        return {"ok": False, "message": "Account not found."}
    if rt.kind != "paper":
        await e._connect(rt)  # noqa: SLF001 - API convenience
    else:
        rt.adapter.health()
    return {"ok": True, "account": e.account_info(rt)}


class ArmBody(BaseModel):
    armed: bool


@app.post("/api/accounts/{account_id}/arm")
async def arm_account(account_id: str, body: ArmBody) -> dict:
    e = eng()
    rt = e.accounts.get(account_id)
    if rt is not None and body.armed and rt.kind != "paper":
        await asyncio.to_thread(rt.adapter.health)
    return e.arm_account(account_id, body.armed)


class LiveBody(BaseModel):
    enable: bool
    phrase: str = ""


@app.post("/api/accounts/{account_id}/live")
async def account_live(account_id: str, body: LiveBody) -> dict:
    e = eng()
    rt = e.accounts.get(account_id)
    if rt is not None and rt.kind != "paper":
        await asyncio.to_thread(rt.adapter.health)
    return e.unlock_live(account_id, body.enable, body.phrase)


class SymbolMapBody(BaseModel):
    mapping: dict[str, str]


@app.put("/api/accounts/{account_id}/symbols")
async def account_symbols(account_id: str, body: SymbolMapBody) -> dict:
    return eng().set_symbol_map(account_id, body.mapping)


class CloseBody(BaseModel):
    volume: Optional[float] = None


@app.post("/api/accounts/{account_id}/positions/{position_id}/close")
async def close_position(account_id: str, position_id: str, body: Optional[CloseBody] = None) -> dict:
    e = eng()
    rt = e.accounts.get(account_id)
    if rt is None:
        return {"ok": False, "message": "Account not found."}
    res = await asyncio.to_thread(rt.adapter.close_position, position_id, body.volume if body else None, "Manual close")
    rt.positions_ts = 0.0
    if rt.kind != "paper":
        await asyncio.to_thread(e.record_closed_trades, rt)
    hub.emit("positions", {"positions": e.positions(), "kpis": e.kpis()})
    return res.to_dict()


# ============================================================ deployments (activated strategies)
class DeploymentBody(BaseModel):
    strategy: str
    account_id: str
    instruments: list[str]
    params: dict[str, Any] = {}
    start: bool = True


class DeploymentPatch(BaseModel):
    account_id: Optional[str] = None
    instruments: Optional[list[str]] = None
    params: Optional[dict[str, Any]] = None


class StopBody(BaseModel):
    close_positions: bool = False


class SwitchBody(BaseModel):
    stop: list[str] = []
    start: Optional[DeploymentBody] = None
    start_id: Optional[str] = None  # resume a saved (stopped) deployment instead of creating one
    close_positions: bool = False


@app.get("/api/deployments")
async def list_deployments() -> dict:
    e = eng()
    return {"deployments": [e.deployment_info(d) for d in e.deployments.values()]}


@app.post("/api/deployments")
async def create_deployment(body: DeploymentBody) -> dict:
    return await asyncio.to_thread(eng().create_deployment, body.strategy, body.account_id, body.instruments, body.params, body.start)


@app.patch("/api/deployments/{dep_id}")
async def update_deployment(dep_id: str, body: DeploymentPatch) -> dict:
    return await asyncio.to_thread(eng().update_deployment, dep_id, body.instruments, body.params, body.account_id)


@app.get("/api/deployments/{dep_id}/positions")
async def deployment_positions(dep_id: str) -> dict:
    return {"positions": await asyncio.to_thread(eng().deployment_positions, dep_id)}


@app.post("/api/deployments/{dep_id}/start")
async def start_deployment(dep_id: str) -> dict:
    return await asyncio.to_thread(eng().start_deployment, dep_id)


@app.post("/api/deployments/{dep_id}/stop")
async def stop_deployment(dep_id: str, body: Optional[StopBody] = None) -> dict:
    return await asyncio.to_thread(eng().stop_deployment, dep_id, bool(body and body.close_positions))


@app.delete("/api/deployments/{dep_id}")
async def delete_deployment(dep_id: str) -> dict:
    return await asyncio.to_thread(eng().delete_deployment, dep_id)


@app.post("/api/deployments/switch")
async def switch_deployment(body: SwitchBody) -> dict:
    start = body.start.model_dump() if body.start else None
    return await asyncio.to_thread(eng().switch, body.stop, start, body.close_positions, body.start_id)


# ============================================================ settings / system
class SettingsBody(BaseModel):
    rules: dict[str, Any] = {}
    params: dict[str, Any] = {}
    strategy: Optional[str] = None  # whose default params these are (new deployments start from them)
    validate_only: bool = False


@app.put("/api/settings")
async def update_settings(body: SettingsBody) -> dict:
    e = eng()
    key = body.strategy or "liquidity_sweep"
    if key not in REGISTRY:
        return {"ok": False, "errors": [f"Unknown strategy {key}."]}
    strat = REGISTRY[key]
    errors = e.rules.validate(body.rules) if body.rules else []
    if body.params:
        errors += strat.validate_params({**e.params_for(key), **body.params}, e.rules)
    if errors or body.validate_only:
        return {"ok": not errors, "errors": errors}
    if body.rules:
        errors = e.set_rules(body.rules)
    if body.params and not errors:
        errors = e.set_default_params(key, body.params)
    if errors:
        return {"ok": False, "errors": errors}
    payload = {"rules": e.rules.to_dict(), "strategies": e.strategy_catalog()}
    hub.emit("settings", payload)
    return {"ok": True, "errors": [], **payload}


class AiConfigBody(BaseModel):
    mode: Optional[str] = None
    provider: Optional[str] = None
    api_key: Optional[str] = None
    clear_key: bool = False
    model: Optional[str] = None
    base_url: Optional[str] = None
    timeout_s: Optional[float] = None
    activate: bool = True
    prompt: Optional[str] = None


@app.get("/api/ai-config")
async def get_ai_config() -> dict:
    return await asyncio.to_thread(eng().get_ai_config)


@app.put("/api/ai-config")
async def update_ai_config(body: AiConfigBody) -> dict:
    return await asyncio.to_thread(eng().update_ai_config, body.model_dump())


@app.post("/api/ai-config/connect")
async def test_ai_connection(body: AiConfigBody) -> dict:
    return await asyncio.to_thread(eng().test_ai_connection, body.model_dump())


@app.post("/api/ai-config/test")
async def test_ai_config(body: AiConfigBody) -> dict:
    return await asyncio.to_thread(eng().test_ai_config, body.model_dump())


class KillBody(BaseModel):
    engaged: bool
    close_all: bool = False


@app.post("/api/kill")
async def kill(body: KillBody) -> dict:
    return await asyncio.to_thread(eng().engage_kill_switch, body.engaged, body.close_all)


@app.post("/api/system/restart")
async def system_restart() -> dict:
    return await eng().restart()


class ResetBody(BaseModel):
    phrase: str
    forget_accounts: bool = False


@app.post("/api/system/reset")
async def system_reset(body: ResetBody) -> dict:
    if body.phrase.strip() != "RESET":
        return {"ok": False, "message": 'Type RESET (in capitals) to confirm.'}
    return await eng().reset(body.forget_accounts)


class PauseBody(BaseModel):
    paused: bool


@app.post("/api/system/pause")
async def system_pause(body: PauseBody) -> dict:
    e = eng()
    e.paused = body.paused
    hub.emit("system", {"event": "paused" if body.paused else "resumed"})
    return {"ok": True, "paused": e.paused}


class ScenarioBody(BaseModel):
    instrument: Optional[str] = None


@app.post("/api/demo/scenario")
async def demo_scenario(body: ScenarioBody) -> dict:
    return eng().run_demo_scenario(body.instrument)


class BacktestBody(BaseModel):
    instrument: str = "XAUUSD"
    days: int = 45
    seed: int = 42
    strategy: Optional[str] = None
    params: dict[str, Any] = {}


@app.post("/api/backtest")
async def backtest(body: BacktestBody) -> dict:
    e = eng()
    key = body.strategy or "liquidity_sweep"
    if key not in REGISTRY:
        return {"ok": False, "message": f"Unknown strategy {key}."}
    strat = REGISTRY[key]
    if not strat.supports_instrument(body.instrument):
        return {"ok": False, "message": f"{strat.label} trades {', '.join(strat.instruments) or ', '.join(strat.asset_classes)} only."}
    if not demo_supported(body.instrument):
        return {"ok": False, "message": f"The Backtest Lab has no synthetic history for {body.instrument}."}
    days = max(10, min(body.days, 180))
    params = {**e.params_for(key), **(body.params or {})}

    def prog(x: float) -> None:
        hub.emit("backtest_progress", {"progress": round(x, 3)})

    res = await asyncio.to_thread(run_backtest, body.instrument, days, e.rules, strat, settings.starting_balance, None,
                                  body.seed, prog, params)
    return {"ok": True, "strategy": key, **res}


@app.post("/api/review")
async def review_now() -> dict:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    text = await asyncio.to_thread(eng().write_review, day)
    return {"ok": True, "day": day, "text": text}


# ============================================================ older clients (kept working)
class AutoTradeBody(BaseModel):
    enabled: bool


@app.post("/api/autotrade")
async def autotrade(body: AutoTradeBody) -> dict:
    """Older clients: auto-trading on the MT5 account."""
    e = eng()
    rt = _mt5_rt(e)
    if rt is None:
        return {"ok": False, "message": "Add a MetaTrader 5 account in Settings > Accounts first."}
    if body.enabled:
        await asyncio.to_thread(rt.adapter.health)
    return e.arm_account(rt.id, body.enabled)


class StrategyBody(BaseModel):
    strategy: Optional[str] = None
    params: dict[str, Any] = {}


@app.post("/api/strategy")
async def set_strategy(body: StrategyBody) -> dict:
    """Older clients: edit a strategy's default settings."""
    e = eng()
    key = body.strategy or "liquidity_sweep"
    if key not in REGISTRY:
        return {"ok": False, "message": f"Unknown strategy {key}."}
    if body.params:
        errs = e.set_default_params(key, body.params)
        if errs:
            return {"ok": False, "message": " ".join(errs)}
    return {"ok": True, "strategies": e.strategy_catalog()}


@app.post("/api/paper/close/{pos_id}")
async def paper_close(pos_id: str) -> dict:
    e = eng()
    for rt in e.accounts.values():
        if rt.kind == "paper" and pos_id in rt.adapter.engine.positions:  # type: ignore[attr-defined]
            return (await asyncio.to_thread(rt.adapter.close_position, pos_id, None, "Manual close")).to_dict()
    return {"ok": False, "message": "Position not found (it may have just closed)."}


# ============================================================ MT5 endpoints (the enabled MT5 account)
@app.get("/api/mt5/status")
async def mt5_status() -> dict:
    e = eng()
    rt = _mt5_rt(e)
    h = await asyncio.to_thread(rt.adapter.health if rt else e.bridge.health)
    return {**h, "mode": e.mode_label(), "account_id": rt.id if rt else None, "auto_trade": bool(rt and rt.armed)}


@app.get("/api/mt5/symbols")
async def mt5_symbols() -> dict:
    e = eng()
    return {"candidates": await asyncio.to_thread(e.bridge.detect_symbols), "mapping": e.bridge.symbol_map}


@app.put("/api/mt5/symbols")
async def mt5_set_symbols(body: SymbolMapBody) -> dict:
    e = eng()
    rt = _mt5_rt(e)
    if rt is not None:
        e.set_symbol_map(rt.id, body.mapping)
    else:
        e.bridge.set_symbol_map(body.mapping)
    h = await asyncio.to_thread(e.bridge.health)
    return {"ok": True, "mapping": e.bridge.symbol_map, "symbols": h.get("symbols", {})}


@app.post("/api/mt5/live")
async def mt5_live(body: LiveBody) -> dict:
    e = eng()
    rt = _mt5_rt(e)
    if rt is None:
        return {"ok": False, "live_unlocked": False, "message": "Add a MetaTrader 5 account first."}
    await asyncio.to_thread(rt.adapter.health)
    return e.unlock_live(rt.id, body.enable, body.phrase)


class LoginBody(BaseModel):
    login: int
    password: str
    server: str
    path: str = ""
    label: str = ""


@app.post("/api/mt5/login")
async def mt5_login(body: LoginBody) -> dict:
    """Log in to an MT5 account from the app. The password goes to the OS secret store (never .env or the DB)."""
    e = eng()
    if not e.bridge.available:
        return {"ok": False, "message": e.bridge.unavailable_reason()}
    if body.login <= 0 or not body.password or not body.server.strip():
        return {"ok": False, "message": "Enter your MT5 login number, password and server name."}
    cfg = {"login": body.login, "server": body.server.strip(), "path": body.path.strip().strip('"')}
    rt = _mt5_rt(e)
    if rt is None:
        res = await e.create_account("mt5", body.label or f"MT5 #{body.login}", cfg, {"password": body.password})
    else:
        res = await e.update_account(rt.id, body.label or f"MT5 #{body.login}", cfg, {"password": body.password}, True)
    if not res.get("ok"):
        return res
    acc_info = res["account"]
    h = e.bridge.last_health
    acc = h.get("account") or {}
    if not h.get("connected") or int(acc.get("login") or 0) != body.login:
        issue = next((i for i in h.get("issues", []) if i["code"] in ("account_mismatch", "terminal", "account")), None)
        msg = e.bridge.login_error or (issue["message"] if issue else "Login failed.")
        return {"ok": False, "message": f"Could not log in to {body.login} @ {body.server}: {msg} "
                                        "Check the login, the (master) password and the exact server name shown in MT5.",
                "health": h, "account": acc_info}
    e.toast("success", "MT5 connected", f"{acc.get('name', '')} · #{acc.get('login')} @ {acc.get('server')} ({acc.get('trade_mode')})")
    hub.emit("mt5_status", {**h, "mode": e.mode_label()})
    return {"ok": True, "message": f"Logged in to #{acc.get('login')} @ {acc.get('server')} ({acc.get('trade_mode')}).",
            "health": h, "mode": e.mode_label(), "account": acc_info}


class TestOrderBody(BaseModel):
    instrument: str = "XAUUSD"


@app.post("/api/mt5/test-order")
async def mt5_test_order(body: TestOrderBody) -> dict:
    e = eng()
    if not e.bridge.is_ready():
        h = e.bridge.last_health
        return {"ok": False, "message": h["issues"][0]["fix"] if h.get("issues") else "MT5 is not connected."}
    res = await asyncio.to_thread(e.bridge.send_test_order, body.instrument, 3.0)
    e.toast("success" if res.get("ok") else "error", "MT5 test order", res.get("message", ""))
    return res


@app.post("/api/mt5/close/{ticket}")
async def mt5_close(ticket: int) -> dict:
    res = await asyncio.to_thread(eng().bridge.close_position, ticket, None, "Manual close")
    return res.to_dict()


@app.post("/api/mt5/reconnect")
async def mt5_reconnect() -> dict:
    e = eng()
    rt = _mt5_rt(e)
    if rt is not None:
        await e._connect(rt)  # noqa: SLF001
        return rt.adapter.last_health
    await asyncio.to_thread(e.bridge.connect)
    return await asyncio.to_thread(e.bridge.health)


# ============================================================ websocket
@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    await websocket.accept()
    hub.clients.add(websocket)
    e = eng()
    await websocket.send_json({"type": "hello", "data": {"mode": e.mode_label(), "pipeline": PIPELINE_ORDER,
                                                         "confirm_phrase": CONFIRM_PHRASE, "test_strategy": TEST}})
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_json({"type": "pong", "data": {}})
    except WebSocketDisconnect:
        pass
    finally:
        hub.clients.discard(websocket)
