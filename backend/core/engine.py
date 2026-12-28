"""Engine: saved broker accounts, deployments (activated strategies), the bar scheduler and the 7-agent pipeline.

* An **account** is a connection the user saved (paper, MT5, Delta Exchange, CoinDCX, Coinbase). Each one has its own
  AEGIS state (daily drawdown baseline, cooldowns, processed signals), persisted so a restart never resets a limit.
* A **deployment** is a strategy activated on one account for chosen instruments, with its own settings. Several
  deployments run at once; AEGIS limits stay account-wide, so more strategies never multiply the allowed risk.
* The **kill switch** is global and persisted: it blocks entries on every account and survives restarts.
* Every cycle runs Scout > Cartographer > Hunter > Analyst > Guardian > Executioner > Chronicler for one
  (deployment, instrument) pair on each new closed bar of the deployment's timeframe.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..agents import (AnalystAgent, CartographerAgent, ChroniclerAgent, ExecutionerAgent, GuardianAgent, HunterAgent,
                      PIPELINE_ORDER, ScoutAgent)
from ..agents.base import CycleContext
from ..agents.chronicler import build_daily_review
from ..brokers import BROKERS, REAL_MONEY_ENVS, build_adapter
from ..brokers.base import BrokerAdapter, DemoData, MarketData, OrderRequest, OrderResult, TF_SECONDS
from ..brokers.http import resample_bars
from ..config import CONFIRM_PHRASE, INSTRUMENTS, Settings
from ..strategies import DEFAULT, REGISTRY, Strategy, bar_seconds as tf_seconds, get as get_strategy
from .db import Database
from .demo_data import DemoFeed, demo_supported
from .events import EventHub
from .indicators import session_for, session_info
from .instruments import builtin_catalog, get_spec, quote_to_usd
from .llm import (
    AI_PROVIDERS,
    LLMError,
    PROVIDER_MAP,
    _env_for,
    build_client_for_provider,
    build_llm_from_ai_config,
    list_models_for_provider,
)
from .models import AgentStatus
from .mt5_client import MT5Bridge
from .power import keep_awake
from .risk import Check, GuardianState, RiskRules
from .scalper import TEST
from .secrets import default_store
from .strategy import map_liquidity, to_params

log = logging.getLogger("quantpilot.engine")

PERSISTED_EVENTS = {"toast", "trade_placed", "position_event", "kill_switch"}
LIVE_POLL_S = {"mt5": 2.0}  # other brokers: 5 s (exchange rate limits)
SYNC_EVERY_S = {"mt5": 2.0}  # other brokers: 5 s
ENV_LABEL = {"paper": "PAPER", "demo": "DEMO", "testnet": "TESTNET", "contest": "CONTEST", "live": "LIVE"}
ACCOUNT_MODE = {"paper": None, "demo": "DEMO", "testnet": "DEMO", "contest": "CONTEST", "live": "REAL"}


def demo_history_days() -> int:
    """Days of synthetic history the Demo feed pre-rolls: enough for the most demanding registered strategy."""
    need = [s.load_bars * tf_seconds(s.timeframe) / 86400 for s in REGISTRY.values() if tf_seconds(s.timeframe) > 300]
    return max([9] + [int(d) + 2 for d in need])


def _utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


# ====================================================================== account runtime
@dataclass
class AccountRuntime:
    record: dict
    adapter: BrokerAdapter
    guardian: GuardianState
    lock: threading.RLock = field(default_factory=threading.RLock)
    cached: list = field(default_factory=list)
    positions_ts: float = 0.0
    was_ok: Optional[bool] = None
    last_sync: float = 0.0
    last_closed_scan: float = 0.0
    last_equity_point: float = 0.0
    last_connect_try: float = 0.0

    @property
    def id(self) -> str:
        return self.record["id"]

    @property
    def kind(self) -> str:
        return self.record["broker"]

    @property
    def label(self) -> str:
        return self.record.get("label") or BROKERS[self.kind]["label"]

    @property
    def enabled(self) -> bool:
        return bool(self.record.get("enabled", True))

    @property
    def armed(self) -> bool:
        return self.kind == "paper" or bool(self.record.get("armed"))

    @property
    def data(self) -> MarketData:
        return self.adapter.data if self.kind == "paper" else self.adapter  # type: ignore[attr-defined]

    @property
    def data_id(self) -> str:
        d = self.data
        return "demo" if isinstance(d, DemoData) else getattr(d, "id", self.id)

    def environment(self) -> Optional[str]:
        try:
            return self.adapter.environment()
        except Exception:  # noqa: BLE001
            return None

    def positions(self, fresh: bool = False) -> list[dict]:
        """Unified open positions. Paper is in memory; brokers are cached and refreshed by the sync loop."""
        if self.kind == "paper" or fresh or time.time() - self.positions_ts > 30:
            if self.kind != "paper" and not self.adapter.connected:
                return self.cached
            try:
                self.cached = self.adapter.positions()
                self.positions_ts = time.time()
            except Exception:  # noqa: BLE001 - keep the last known list
                log.exception("%s positions failed", self.label)
        return self.cached

    def ours(self, fresh: bool = False) -> list[dict]:
        return [p for p in self.positions(fresh) if p.get("ours")]

    def equity(self) -> Optional[float]:
        try:
            return self.adapter.equity()
        except Exception:  # noqa: BLE001
            return None

    def balance(self) -> Optional[float]:
        try:
            return self.adapter.balance()
        except Exception:  # noqa: BLE001
            return None

    def clock(self) -> float:
        return self.data.clock()


# ====================================================================== engine
class Engine:
    """Owns every service the agents and the API use. Agents receive it as ``ctx.services``."""

    def __init__(self, settings: Settings, hub: EventHub, mt5_module: Any = None, secrets: Any = None) -> None:
        self.settings = settings
        self.hub = hub
        self.db = Database(settings.db_path)
        self.secrets = secrets or default_store(Path(settings.db_path).resolve().parent / ".secrets")
        self.feed = DemoFeed(INSTRUMENTS, history_days=demo_history_days())
        self.demo = DemoData(self.feed)
        self.bridge = MT5Bridge(self.db, login=settings.mt5_login, password=settings.mt5_password, server=settings.mt5_server,
                                path=settings.mt5_path, magic=settings.mt5_magic, deviation=settings.mt5_deviation,
                                mt5_module=mt5_module, allow_live_env=self.live_env_on("mt5"),
                                on_event=lambda kind, payload: self.hub.emit(kind, payload))
        self.analyst = AnalystAgent(build_llm_from_ai_config(self.db.kv_get("ai_config", None), settings))
        self.agents = [ScoutAgent(), CartographerAgent(), HunterAgent(), self.analyst, GuardianAgent(),
                       ExecutionerAgent(), ChroniclerAgent()]
        self.accounts: dict[str, AccountRuntime] = {}
        self.deployments: dict[str, dict] = {}
        self._tasks: list[asyncio.Task] = []
        self.paused = False
        self.scenario_until = 0.0
        self.cycles = 0
        self.trades_taken = 0
        self.mt5_sync: dict = {"positions": [], "deals": []}
        self.load()

    # ================================================================== loading / migration
    def load(self) -> None:
        db = self.db
        self.rules = RiskRules(**(db.kv_get("rules", {}) or {}))
        self.kill: dict = db.kv_get("kill_switch", None) or {"engaged": False, "ts": 0.0, "reason": "", "pending": []}
        self.last_cycle: dict[str, dict] = db.kv_get("last_cycle", {}) or {}
        self.last_seen_bar: dict[tuple, int] = {}
        self.last_poll: dict[tuple, float] = {}
        self.last_scanned: dict[str, int] = {}
        self.strategy_defaults: dict[str, dict] = {k: s.coerce(self._stored_params(k)) for k, s in REGISTRY.items()}
        self._first_boot()
        self.accounts.clear()
        recs = db.accounts()
        for rec in sorted(recs, key=lambda r: r["broker"] == "paper"):  # brokers first: paper may read their data
            try:
                self.accounts[rec["id"]] = self._build_runtime(rec)
            except Exception:  # noqa: BLE001 - one broken account must not stop the desk
                log.exception("Could not load account %s", rec.get("id"))
        self.deployments = {d["id"]: d for d in db.deployments() if d["account_id"] in self.accounts}
        self._ensure_demo_markets()

    def _stored_params(self, key: str) -> dict:
        stored = self.db.kv_get(f"params:{key}", None)
        if stored is None:  # settings saved before the plugin system
            legacy = {"liquidity_sweep": "params", TEST: "scalper_params"}.get(key)
            stored = self.db.kv_get(legacy, {}) if legacy else {}
        return stored or {}

    def _first_boot(self) -> None:
        """Turn a pre-accounts desk (one strategy, MT5 from .env) into accounts + one deployment. Runs once."""
        db, s = self.db, self.settings
        if db.accounts():
            return
        auto = bool(db.kv_get("auto_trade", False))
        paper = {"id": "paper-main", "broker": "paper", "label": "Paper account", "enabled": True, "armed": True,
                 "config": {"data_source": "demo", "starting_balance": s.starting_balance}}
        mt5 = None
        if s.mt5_login:
            mt5 = {"id": "mt5-main", "broker": "mt5", "label": f"MT5 #{s.mt5_login}", "enabled": True, "armed": auto,
                   "config": {"login": s.mt5_login, "server": s.mt5_server, "path": s.mt5_path}}
            db.save_account(mt5)
            if s.mt5_password:
                try:
                    self.secrets.set("mt5-main", {"password": s.mt5_password})
                except Exception:  # noqa: BLE001 - the .env password stays the fallback
                    log.warning("Could not store the MT5 password in the secret store; .env is used instead.")
            if not s.demo_mode:
                paper["config"]["data_source"] = "mt5-main"
        db.save_account(paper)
        if not db.deployments():
            key = db.kv_get("strategy", DEFAULT)
            key = key if key in REGISTRY else DEFAULT
            strat = REGISTRY[key]
            acc = "mt5-main" if (mt5 and auto) else "paper-main"
            db.save_deployment({"id": f"dep-{uuid.uuid4().hex[:8]}", "strategy": key, "account_id": acc,
                                "instruments": list(strat.instruments), "params": strat.coerce(self._stored_params(key)),
                                "status": "active"})
        log.info("First boot: created %s account(s) and the default deployment", 2 if mt5 else 1)

    def _build_runtime(self, rec: dict) -> AccountRuntime:
        kind = rec["broker"]
        secrets = {} if kind == "paper" else self._secrets_for(rec["id"])
        kw: dict[str, Any] = {}
        if kind == "paper":
            kw = {"data": self._data_for(rec), "starting_balance": self.settings.starting_balance}
        elif kind == "mt5":
            kw = {"bridge": self.bridge, "fallback_password": self.settings.mt5_password if rec["id"] == "mt5-main" else ""}
        adapter = build_adapter(rec, secrets, self.db, self.emit, **kw)
        gs = GuardianState.from_dict(self.db.kv_get(f"guardian:{rec['id']}", None))
        return AccountRuntime(rec, adapter, gs)

    def _secrets_for(self, account_id: str) -> dict:
        try:
            return self.secrets.get(account_id)
        except Exception:  # noqa: BLE001
            log.exception("Secret store unavailable for %s", account_id)
            return {}

    def _data_for(self, rec: dict) -> MarketData:
        src = (rec.get("config") or {}).get("data_source") or "demo"
        if src != "demo":
            rt = self.accounts.get(src)
            if rt is not None and rt.kind != "paper":
                return rt.adapter
        return self.demo

    def _ensure_demo_markets(self) -> None:
        """Create Demo markets for every instrument a demo-data account trades or holds, on the shared clock."""
        wanted: set[str] = set()
        for d in self.deployments.values():
            rt = self.accounts.get(d["account_id"])
            if rt and rt.data_id == "demo":
                wanted.update(d["instruments"])
        for rt in self.accounts.values():
            if rt.data_id == "demo":
                wanted.update(p["instrument"] for p in rt.positions())
        for inst in wanted:
            if demo_supported(inst):
                self.feed.market(inst)

    # ================================================================== events
    def emit(self, kind: str, data: Any) -> None:
        self.hub.emit(kind, data)
        if kind in PERSISTED_EVENTS:
            try:
                self.db.add_event(kind, data)
            except Exception:  # noqa: BLE001
                log.exception("event persistence failed")

    def toast(self, level: str, title: str, message: str) -> None:
        self.emit("toast", {"level": level, "title": title, "message": message})

    # ================================================================== strategy params (defaults for new deployments)
    def params_for(self, key: str) -> dict:
        return self.strategy_defaults.get(key) or get_strategy(key).default_params()

    @property
    def params(self):  # Liquidity Sweep defaults as the typed dataclass (demo scenario, older callers)
        return to_params(self.params_for("liquidity_sweep"))

    # ================================================================== live-trading gate
    def live_env_on(self, kind: str) -> bool:
        return self.settings.trading_mode == "live" or (kind == "mt5" and self.settings.mt5_mode == "live")

    def live_unlocked(self, rt: AccountRuntime) -> bool:
        if rt.kind == "mt5":
            return self.bridge.live_unlocked
        return rt.id in (self.db.kv_get("live_unlocked_accounts", []) or [])

    def live_allowed(self, rt: AccountRuntime) -> tuple[bool, str]:
        if not self.live_env_on(rt.kind):
            if rt.kind == "mt5":
                return False, "This is a REAL account. Set MT5_MODE=live in .env, restart, then unlock Live in Settings."
            return False, (f"{rt.label} trades real money. Set TRADING_MODE=live in .env, restart, then unlock live "
                           "trading for this account in Settings > Accounts.")
        if not self.live_unlocked(rt):
            return False, "This is a REAL account. Unlock Live in Settings (type the confirmation phrase once)."
        return True, ""

    def can_arm(self, rt: AccountRuntime) -> tuple[bool, str]:
        """Whether auto-trading may be switched on for this account right now, with the reason when not."""
        if rt.kind == "paper":
            return True, ""
        if not rt.enabled:
            return False, "Enable this account first."
        if rt.kind == "mt5" and not self.bridge.available:
            return False, self.bridge.unavailable_reason()
        if not rt.adapter.is_ready():
            issues = (rt.adapter.last_health or {}).get("issues") or []
            return False, issues[0]["fix"] if issues else f"Connect {rt.label} first."
        env = rt.environment()
        if env is None:
            return False, f"Could not detect whether {rt.label} is a demo or a real-money account."
        if env in REAL_MONEY_ENVS:
            return self.live_allowed(rt)
        return True, ""

    def can_trade(self, rt: AccountRuntime) -> tuple[bool, str]:
        if not rt.enabled:
            return False, f"{rt.label} is disabled."
        if not rt.armed:
            return False, f"Auto-trading is OFF for {rt.label}."
        if rt.kind == "paper":
            return (True, "") if rt.adapter.is_ready() else (False, f"{rt.label}: its market-data account is offline.")
        return self.can_arm(rt)

    # ================================================================== helpers used by agents
    def timeframe_for(self, dep: dict, rt: Optional[AccountRuntime] = None) -> tuple[str, int]:
        rt = rt or self.accounts[dep["account_id"]]
        tf = get_strategy(dep["strategy"]).timeframe
        if not rt.data.live and tf_seconds(tf) < 300:  # Demo data is 5-minute
            tf = "M5"
        return tf, tf_seconds(tf)

    def has_open_test_trade(self, rt: AccountRuntime, instrument: str) -> bool:
        return any(p.get("instrument") == instrument and (p.get("strategy") == TEST or "TEST" in (p.get("comment") or "")
                                                          or str(p.get("signal_id") or "").startswith("TEST-"))
                   for p in rt.ours(fresh=rt.kind != "paper"))

    def sizing_ticks(self, rt: AccountRuntime, instrument: str, snap: Optional[dict]) -> tuple[Optional[float], Optional[float]]:
        """(tick_value, tick_size) for AEGIS sizing in account currency. MT5 reports them; elsewhere a non-USD
        quote currency (USDJPY, EURGBP...) is converted with the data source's prices."""
        if rt.kind == "mt5" or (rt.kind == "paper" and getattr(rt.data, "kind", "") == "mt5"):
            snap = snap or {}
            if snap.get("tick_value") and snap.get("tick_size"):
                return float(snap["tick_value"]), float(snap["tick_size"])
            return None, None
        spec = rt.adapter.spec(instrument)
        try:
            rate = quote_to_usd(spec.quote, rt.data.price)
        except LookupError:
            return None, None
        if abs(rate - 1.0) < 1e-12:
            return None, None
        return spec.point * spec.contract_size * rate, spec.point

    def account_checks(self, ctx: CycleContext, positions: list[dict]) -> list[Check]:
        """Vetoes added for multi-account trading (on top of every AEGIS check, never instead of one)."""
        rt: AccountRuntime = ctx.account
        dep = ctx.deployment or {}
        setup = ctx.setup
        assert setup is not None
        out: list[Check] = []
        active = self.deployments.get(dep.get("id", ""), {}).get("status") == "active"
        out.append(Check("Deployment active", active, "Active" if active else "This strategy was stopped: no new entries."))
        ok, why = self.can_trade(rt)
        out.append(Check("Account ready", ok, f"{rt.label} ready" if ok else why))
        if setup.direction == "SHORT":
            can = rt.adapter.caps.can_short
            out.append(Check("Venue can short", can, "Short selling available" if can else
                             f"{rt.label} ({rt.adapter.caps.products}) cannot sell short."))
        if rt.adapter.caps.position_mode == "netting":
            sym = rt.adapter.symbol(ctx.instrument)
            held = [p for p in positions if p.get("instrument") == ctx.instrument or p.get("symbol") == sym]
            who = ", ".join(sorted({(p.get("strategy") or "manual trade") for p in held}))
            out.append(Check("Symbol free (netting)", not held, "No position on this symbol" if not held else
                             f"{ctx.instrument} already held on this netting account by {who}: one position per symbol."))
        env = rt.environment()
        if env in REAL_MONEY_ENVS:
            ok, why = self.live_allowed(rt)
            out.append(Check("Live trading allowed", ok, "Unlocked" if ok else why))
        return out

    def save_guardian(self, rt: AccountRuntime) -> None:
        self.db.kv_set(f"guardian:{rt.id}", rt.guardian.to_dict())

    def route_order(self, rt: AccountRuntime, req: OrderRequest) -> OrderResult:
        """The only way an order reaches a broker: live gate, (account, signal) idempotency claim, then the adapter."""
        ok, why = self.can_trade(rt)
        if not ok:
            return OrderResult(False, why)
        if self.kill.get("engaged"):
            return OrderResult(False, "Kill switch engaged: order not sent.")
        if rt.environment() in REAL_MONEY_ENVS and not self.live_allowed(rt)[0]:
            return OrderResult(False, self.live_allowed(rt)[1])
        if not self.db.claim_order(rt.id, req.signal_id, req.deployment_id, dataclasses.asdict(req)):
            return OrderResult(False, "Duplicate signal: it was already sent to this account.", duplicate=True)
        try:
            res = rt.adapter.place_order(req)
        except Exception as exc:  # noqa: BLE001 - outcome unknown: never retried automatically
            log.exception("place_order failed on %s", rt.label)
            res = OrderResult(False, f"{type(exc).__name__} while sending: check {rt.label} before retrying.")
        self.db.finish_order(rt.id, req.signal_id, "filled" if res.ok else ("duplicate" if res.duplicate else "failed"),
                             res.message, res.position_id)
        rt.positions_ts = 0.0
        return res

    def on_trade_placed(self, ctx: CycleContext, res: OrderResult) -> None:
        self.trades_taken += 1
        rt: AccountRuntime = ctx.account
        setup = ctx.setup
        assert setup is not None
        title = f"Trade placed on {rt.label}" + (f" · Ticket #{res.ticket}" if res.ticket else "")
        self.emit("trade_placed", {"venue": rt.kind, "account_id": rt.id, "account_label": rt.label, "ticket": res.ticket,
                                   "position_id": res.position_id, "price": res.price, "volume": res.volume,
                                   "instrument": ctx.instrument, "direction": setup.direction, "signal_id": setup.signal_id,
                                   "deployment_id": (ctx.deployment or {}).get("id"), "strategy": ctx.strategy,
                                   "first": self.trades_taken == 1})
        self.toast("success", title, f"{ctx.plugin.label}: {setup.direction} {res.volume} {ctx.instrument} @ {res.price}")

    # ================================================================== lifecycle
    async def start(self) -> None:
        for rt in list(self.accounts.values()):
            if rt.kind != "paper" and rt.enabled:
                await self._connect(rt)
        for rt in self.accounts.values():
            if rt.kind == "paper":
                rt.adapter.health()
            self._roll_day(rt)
        self._tasks = [asyncio.create_task(self._demo_loop(), name="demo"),
                       asyncio.create_task(self._live_loop(), name="live"),
                       asyncio.create_task(self._health_loop(), name="health"),
                       asyncio.create_task(self._sync_loop(), name="sync")]
        if self.kill.get("engaged"):
            self.toast("error", "Kill switch is still engaged",
                       "It was engaged before the restart: new orders stay blocked until you release it.")
        log.info("Engine started: %d account(s), %d deployment(s), analyst=%s", len(self.accounts),
                 len(self.deployments), self.analyst.mode)

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tasks = []
        keep_awake(False)
        for rt in self.accounts.values():
            if rt.kind not in ("paper", "mt5"):
                try:
                    rt.adapter.disconnect()
                except Exception:  # noqa: BLE001
                    pass
        await asyncio.to_thread(self.bridge.shutdown)

    async def restart(self) -> dict:
        """Stop every loop, reload everything from the database, reconnect, resume. Data is untouched."""
        await self.stop()
        self.load()
        await self.start()
        self.toast("success", "Engine restarted", f"{len(self.accounts)} account(s) and {len(self.deployments)} strategy deployment(s) reloaded.")
        self.emit("system", {"event": "restarted"})
        return {"ok": True, "message": "Engine restarted. Settings, positions and history were kept."}

    async def reset(self, forget_accounts: bool) -> dict:
        """Wipe local trading data. Refused while QuantPilot positions are open at a broker."""
        busy = [f"{rt.label} ({len(rt.ours(fresh=True))})" for rt in self.accounts.values()
                if rt.kind != "paper" and rt.enabled and rt.ours(fresh=True)]
        if busy:
            return {"ok": False, "message": "QuantPilot positions are still open at " + ", ".join(busy) +
                                           ". Close them first (or use the kill switch with Close all), then reset."}
        await self.stop()
        if forget_accounts:
            for rec in self.db.accounts():
                try:
                    self.secrets.delete(rec["id"])
                except Exception:  # noqa: BLE001
                    pass
        else:
            for rec in self.db.accounts():  # a fresh start never trades on its own
                if rec["broker"] != "paper" and rec.get("armed"):
                    rec["armed"] = False
                    self.db.save_account(rec)
        self.db.wipe(keep_accounts=not forget_accounts)
        now = time.time()
        for rec in self.db.accounts():  # broker history from before the reset must not flow back into the journal
            if rec["broker"] != "paper":
                self.db.kv_set(f"journal_since:{rec['id']}", now)
        self.trades_taken = 0
        self.mt5_sync = {"positions": [], "deals": []}
        self._ensure_default_deployment()
        self.load()
        await self.start()
        self.emit("system", {"event": "reset", "forget_accounts": forget_accounts})
        self.toast("success", "Fresh start", "Local trading data was wiped" + (" and saved accounts forgotten." if forget_accounts else "."))
        return {"ok": True, "message": "Reset complete."}

    def _ensure_default_deployment(self) -> None:
        if self.db.deployments():
            return
        paper = next((a for a in self.db.accounts() if a["broker"] == "paper"), None)
        if paper is None:
            return  # _first_boot (no accounts at all) creates both
        strat = REGISTRY[DEFAULT]
        self.db.save_deployment({"id": f"dep-{uuid.uuid4().hex[:8]}", "strategy": DEFAULT, "account_id": paper["id"],
                                 "instruments": list(strat.instruments), "params": strat.default_params(), "status": "active"})

    async def _connect(self, rt: AccountRuntime) -> None:
        rt.last_connect_try = time.time()
        try:
            await asyncio.to_thread(rt.adapter.connect)
            await asyncio.to_thread(rt.adapter.health)
        except Exception:  # noqa: BLE001
            log.exception("connect %s failed", rt.label)
        self._rebind_paper_data(rt.id)

    def _rebind_paper_data(self, account_id: str) -> None:
        src = self.accounts.get(account_id)
        for rt in self.accounts.values():
            if rt.kind == "paper" and (rt.record.get("config") or {}).get("data_source") == account_id and src is not None:
                rt.adapter.set_data(src.adapter)  # type: ignore[attr-defined]

    # ================================================================== day handling
    def _roll_day(self, rt: AccountRuntime) -> None:
        """Daily-drawdown baseline: set once per UTC day and persisted, so a restart never resets it."""
        try:
            key = _utc_day(rt.clock())
        except Exception:  # noqa: BLE001
            return
        gs = rt.guardian
        if gs.day_key == key and gs.day_start_equity > 0:
            return
        eq = rt.equity()
        if eq is None or eq <= 0:
            return
        prev = gs.day_key
        gs.day_key, gs.day_start_equity = key, float(eq)
        self.save_guardian(rt)
        if prev and prev != key and rt.id == self._review_account():
            try:
                asyncio.get_running_loop().run_in_executor(None, self.write_review, prev)
            except RuntimeError:
                pass

    def _review_account(self) -> Optional[str]:
        return next(iter(self.accounts), None)

    def write_review(self, day: str) -> str:
        since = time.time() - 86400
        text = build_daily_review(self.db.decisions_since(since), self.db.trades_since(since), self.analyst.client)
        self.db.save_review(day, text)
        self.emit("review", {"day": day, "text": text})
        return text

    # ================================================================== pipeline
    def run_pipeline(self, dep_id: str, instrument: str, pace: float = 0.0) -> CycleContext:
        """Run all seven agents for one (deployment, instrument). Blocking: call from a worker thread."""
        dep = self.deployments[dep_id]
        rt = self.accounts[dep["account_id"]]
        strat = get_strategy(dep["strategy"])
        tf, bs = self.timeframe_for(dep, rt)
        ctx = CycleContext(instrument=instrument, cycle_id=uuid.uuid4().hex[:8], services=self, strategy=strat.key,
                           bar_seconds=bs, timeframe=tf, deployment=dep, account=rt, data=rt.data)
        tags = {"instrument": instrument, "cycle_id": ctx.cycle_id, "deployment_id": dep_id, "account_id": rt.id,
                "strategy": strat.key}
        with rt.lock:
            self._roll_day(rt)
            self.hub.emit("cycle_start", tags)
            for agent in self.agents:
                if ctx.halted and agent.name != "Chronicler":
                    continue
                if agent.name == "Chronicler" and ctx.setup is None:
                    break
                res = agent.run(ctx)
                self.hub.emit("agent", {**tags, **res.model_dump()})
                if pace and ctx.setup is not None and agent.name != "Chronicler":
                    time.sleep(pace)
        summary = {**tags, "outcome": ctx.outcome, "ts": time.time(), "timeframe": tf, "strategy_label": strat.label,
                   "account_label": rt.label, "source": rt.data_id,
                   "setup": ctx.setup.model_dump() if ctx.setup else None,
                   "decision": ctx.decision.model_dump() if ctx.decision else None,
                   "checks": ctx.checks, "levels": [lv.model_dump() for lv in ctx.levels],
                   "trace": [r.model_dump() for r in ctx.trace], "execution": ctx.execution}
        key = f"{dep_id}:{instrument}"
        if ctx.setup is not None or key not in self.last_cycle:
            self.last_cycle[key] = summary
            if ctx.setup is not None:
                self.db.kv_set("last_cycle", self.last_cycle)
        else:  # keep the last interesting setup but refresh levels
            self.last_cycle[key]["levels"] = summary["levels"]
        self.hub.emit("cycle_end", summary)
        if ctx.setup is not None:
            self.db.add_event("cycle_end", summary)
        if ctx.outcome == "vetoed":
            veto = next((r for r in ctx.trace if r.status == AgentStatus.VETO), None)
            self.toast("warning", f"AEGIS veto · {strat.label} · {instrument}", veto.summary[:180] if veto else "Vetoed")
        return ctx

    def _handle_paper_events(self, rt: AccountRuntime, instrument: str, events: list[dict]) -> None:
        for ev in events:
            pos = ev["position"]
            self.emit("position_event", {"instrument": instrument, "account_id": rt.id, "account_label": rt.label, **ev})
            title = {"tp1": "TP1 hit · 50% closed", "tp2": "TP2 hit · trade closed", "be": "Stop moved to break-even",
                     "sl": "Stop loss hit", "stop": ev.get("reason", "Stopped")}.get(ev["type"], "Position update")
            level = "success" if ev["type"] in ("tp1", "tp2") else ("info" if ev["type"] in ("be", "stop") else "error")
            self.toast(level, title, f"{rt.label} · {pos['instrument']} {pos['direction']} · realized ${pos['realized_pnl']:,.2f}")

    def broadcast_market(self, candles: dict[str, dict], source: str, tf: str) -> None:
        self.emit("market", {"candles": candles, "source": source, "tf": tf, "kpis": self.kpis(),
                             "positions": self.positions(), "equity_points": self._equity_now(),
                             "session": session_info(datetime.fromtimestamp(self.clock(), tz=timezone.utc)),
                             "mode": self.mode_label()})

    def _equity_now(self) -> dict:
        out = {}
        for rt in self.accounts.values():
            eq = rt.equity()
            if eq is not None and rt.enabled:
                out[rt.id] = {"time": int(rt.clock()), "equity": round(eq, 2)}
        return out

    def active_deployments(self, data_id: Optional[str] = None) -> list[dict]:
        out = []
        for d in self.deployments.values():
            rt = self.accounts.get(d["account_id"])
            if d["status"] != "active" or rt is None or not rt.enabled or not rt.armed:
                continue
            if data_id is not None and rt.data_id != data_id:
                continue
            out.append(d)
        return out

    async def _demo_loop(self) -> None:
        while True:
            try:
                if self.paused:
                    await asyncio.sleep(0.5)
                    continue
                scenario = time.time() < self.scenario_until
                new = self.feed.advance()
                for rt in list(self.accounts.values()):
                    if rt.kind == "paper" and rt.data_id == "demo" and rt.enabled:
                        self._roll_day(rt)
                        for inst, candle in new.items():
                            self._handle_paper_events(rt, inst, rt.adapter.on_bar(inst, candle))  # type: ignore[attr-defined]
                self.broadcast_market(new, "demo", "M5")
                for d in self.active_deployments("demo"):
                    for inst in d["instruments"]:
                        if d["id"] in self.deployments and self.deployments[d["id"]]["status"] == "active":
                            await asyncio.to_thread(self.run_pipeline, d["id"], inst, 0.35)
                self.cycles += 1
                await asyncio.sleep(0.9 if scenario else self.settings.demo_cycle_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the desk alive
                log.exception("demo loop error")
                self.toast("error", "Cycle error", "An internal error occurred; the desk will retry automatically.")
                await asyncio.sleep(3)

    def _live_subscriptions(self) -> dict[tuple[str, str, str], list[str]]:
        subs: dict[tuple[str, str, str], list[str]] = {}
        for d in self.active_deployments():
            rt = self.accounts[d["account_id"]]
            if not rt.data.live:
                continue
            tf, _ = self.timeframe_for(d, rt)
            for inst in d["instruments"]:
                subs.setdefault((rt.data_id, inst, tf), []).append(d["id"])
        for rt in self.accounts.values():  # paper positions on real prices follow 1-minute bars
            if rt.kind == "paper" and rt.enabled and rt.data.live:
                for p in rt.positions():
                    subs.setdefault((rt.data_id, p["instrument"], "M1"), [])
        return subs

    def _data_by_id(self, data_id: str) -> Optional[MarketData]:
        if data_id == "demo":
            return self.demo
        rt = self.accounts.get(data_id)
        return rt.adapter if rt else None

    async def _live_loop(self) -> None:
        while True:
            try:
                if not self.paused:
                    await self._live_tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("live loop error")
                await asyncio.sleep(3)
            await asyncio.sleep(1.0)

    async def _live_tick(self) -> None:
        now = time.time()
        for key, dep_ids in self._live_subscriptions().items():
            data_id, inst, tf = key
            data = self._data_by_id(data_id)
            if data is None or not data.available:
                continue
            kind = getattr(data, "kind", "")
            if now - self.last_poll.get(key, 0.0) < LIVE_POLL_S.get(kind, 5.0):
                continue
            self.last_poll[key] = now
            bars = await asyncio.to_thread(data.candles, inst, tf, 3)
            if not bars:
                continue
            last = bars[-1]
            if last["time"] <= self.last_seen_bar.get(key, 0):
                continue
            self.last_seen_bar[key] = int(last["time"])
            if tf == "M1":
                for rt in list(self.accounts.values()):
                    if rt.kind == "paper" and rt.data_id == data_id and rt.enabled:
                        self._handle_paper_events(rt, inst, rt.adapter.on_bar(inst, last))  # type: ignore[attr-defined]
            self.broadcast_market({inst: last}, data_id, tf)
            # A stale bar seen right after (re)connect is scanned, then vetoed by AEGIS's "Fresh bar" check.
            for dep_id in dep_ids:
                d = self.deployments.get(dep_id)
                if d and d["status"] == "active":
                    await asyncio.to_thread(self.run_pipeline, dep_id, inst, 0.0)
            if dep_ids:
                self.cycles += 1

    async def _health_loop(self) -> None:
        last_tick = time.time()
        while True:
            try:
                keep_awake(any(rt.kind != "paper" and rt.armed and rt.enabled for rt in self.accounts.values()))
                gap = time.time() - last_tick
                last_tick = time.time()
                if gap > 90:  # this loop runs every 10 s: a long gap means the PC slept
                    mins = int(gap // 60)
                    log.warning("Desk was offline for %d min (PC asleep?)", mins)
                    self.toast("warning", "PC was asleep",
                               f"The desk was offline for {mins} min, so no candles were scanned and no trades could be taken. "
                               "Keep the PC awake (and the lid open) while auto-trading.")
                for rt in list(self.accounts.values()):
                    await self._check_health(rt)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("health loop error")
            await asyncio.sleep(10)

    async def _check_health(self, rt: AccountRuntime) -> None:
        if rt.kind == "paper":
            rt.adapter.health()
            self._roll_day(rt)
            return
        if not rt.enabled:
            return
        if not rt.adapter.connected and time.time() - rt.last_connect_try > 30:
            await self._connect(rt)
        try:
            h = await asyncio.to_thread(rt.adapter.health)
        except Exception:  # noqa: BLE001
            log.exception("health %s failed", rt.label)
            return
        ok = bool(h.get("connected")) and rt.adapter.is_ready()
        if rt.was_ok is not None and ok != rt.was_ok:
            if ok:
                self.toast("success", f"{rt.label} ready", "Connected.")
            elif h.get("issues"):
                self.toast("error", f"{rt.label} check failed", h["issues"][0]["fix"])
        rt.was_ok = ok
        self._roll_day(rt)
        self.hub.emit("account_status", self.account_info(rt))
        if rt.kind == "mt5":
            self.hub.emit("mt5_status", {**h, "mode": self.mode_label(), "auto_trade": rt.armed})

    async def _sync_loop(self) -> None:
        tick = 0
        while True:
            try:
                for rt in list(self.accounts.values()):
                    await self._sync_account(rt)
                await self._retry_flatten()
                self.hub.emit("positions", {"positions": self.positions(), "kpis": self.kpis()})
                tick += 1
                if tick % 5 == 0 and self.deployments:  # open trades and today's P/L per strategy, every ~10 s
                    self._emit_deployments()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("sync loop error")
            await asyncio.sleep(2.0)

    async def _sync_account(self, rt: AccountRuntime) -> None:
        if rt.kind == "paper" or not rt.enabled or not rt.adapter.connected:
            return
        now = time.time()
        if now - rt.last_sync < SYNC_EVERY_S.get(rt.kind, 5.0):
            return
        rt.last_sync = now
        # manage our positions even with auto-trading OFF: they still need break-even / partial / trailing
        events = await asyncio.to_thread(rt.adapter.manage)
        titles = {"tp1": "TP1 · 50% closed", "be": "Stop moved to break-even",
                  "tp1_nosplit": "TP1 reached · stop moved to break-even (no partial)",
                  "test_timeout": "Test trade closed at max hold time"}
        for ev in events:
            ref = ev.get("ticket") or ev.get("position_id")
            extra = f" · P/L ${ev['profit']:,.2f}" if ev.get("type") == "test_timeout" and "profit" in ev else ""
            self.toast("success" if str(ev.get("type", "")).startswith("tp1") else "info",
                       f"{rt.label}: {titles.get(ev.get('type'), 'Position update')}", f"Position #{ref}{extra}")
        if rt.kind == "mt5":
            snap = await asyncio.to_thread(self.bridge.sync)
            self.mt5_sync = snap
            self.hub.emit("mt5_sync", snap)
            rt.cached = rt.adapter.positions(snap)  # type: ignore[call-arg]
            rt.positions_ts = time.time()
        else:
            await asyncio.to_thread(rt.positions, True)
        if now - rt.last_closed_scan > 10:
            rt.last_closed_scan = now
            await asyncio.to_thread(self.record_closed_trades, rt)
        if now - rt.last_equity_point > 60:
            eq = rt.equity()
            if eq is not None:
                rt.last_equity_point = now
                self.db.add_equity_point(rt.id, int(now), eq)

    def record_closed_trades(self, rt: AccountRuntime) -> int:
        """Journal QuantPilot positions that closed at the broker (SL/TP/manual/kill switch) since the last scan."""
        fresh = 0
        since = float(self.db.kv_get(f"journal_since:{rt.id}", 0) or 0)  # set by Reset: older history stays wiped
        for t in rt.adapter.closed_trades(days=7):
            pid = t.pop("_position_id", None)
            if self.db.has_trade(t["id"]) or float(t.get("closed_at") or 0) < since:
                continue
            t.setdefault("account_id", rt.id)
            self.db.record_trade(t)
            if pid is not None:
                self.db.close_position_meta(rt.id, pid)
            fresh += 1
            if time.time() - float(t.get("closed_at") or 0) < 600:  # history found on connect is journaled silently
                self.emit("position_event", {"instrument": t["instrument"], "type": "broker_closed", "account_id": rt.id,
                                             "account_label": rt.label, "position": t})
                self.toast("success" if (t.get("realized_pnl") or 0) > 0 else "error",
                           f"{rt.label}: trade closed · {t.get('close_reason')}",
                           f"{t['instrument']} {t['direction']} · P/L ${float(t.get('realized_pnl') or 0):,.2f}")
        return fresh

    # ================================================================== kill switch
    @property
    def kill_engaged(self) -> bool:
        return bool(self.kill.get("engaged"))

    def _flatten(self, rt: AccountRuntime, reason: str) -> dict:
        ours = rt.ours(fresh=True)
        closed, failed = [], []
        if rt.kind != "paper" and not rt.adapter.connected and ours:
            return {"account_id": rt.id, "label": rt.label, "closed": [], "failed": [f"{rt.label} is not connected"]}
        for p in ours:
            try:
                r = rt.adapter.close_position(p["id"], None, reason)
            except Exception as exc:  # noqa: BLE001
                r = OrderResult(False, f"{type(exc).__name__}")
            (closed if r.ok else failed).append(p["id"] if r.ok else f"{p['instrument']} #{p['id']}: {r.message}")
        rt.positions_ts = 0.0
        return {"account_id": rt.id, "label": rt.label, "closed": closed, "failed": failed}

    def engage_kill_switch(self, engaged: bool, close_all: bool, reason: str = "Manual") -> dict:
        self.kill = {"engaged": engaged, "ts": time.time(), "reason": reason if engaged else "", "pending": []}
        report: list[dict] = []
        if engaged and close_all:
            for rt in self.accounts.values():
                if not rt.enabled:
                    continue
                r = self._flatten(rt, "Kill switch")
                if r["closed"] or r["failed"]:
                    report.append(r)
                if r["failed"]:
                    self.kill["pending"].append(rt.id)
        self.db.kv_set("kill_switch", self.kill)
        closed = [pid for r in report for pid in r["closed"]]
        self.emit("kill_switch", {"engaged": engaged, "closed": closed, "report": report, "pending": self.kill["pending"]})
        if engaged:
            msg = "New orders blocked on every account."
            if closed:
                msg += f" Closed {len(closed)} position(s)."
            if self.kill["pending"]:
                msg += " Some positions could not be closed yet: retrying automatically."
            self.toast("error", "KILL SWITCH ENGAGED", msg)
        else:
            self.toast("success", "Kill switch released", "AEGIS will accept new signals again.")
        return {"ok": True, "engaged": engaged, "closed": closed, "report": report, "pending": list(self.kill["pending"])}

    async def _retry_flatten(self) -> None:
        pending = list(self.kill.get("pending") or [])
        if not self.kill_engaged or not pending:
            return
        left = []
        for acc_id in pending:
            rt = self.accounts.get(acc_id)
            if rt is None:
                continue
            r = await asyncio.to_thread(self._flatten, rt, "Kill switch (retry)")
            if r["failed"]:
                left.append(acc_id)
            elif r["closed"]:
                self.toast("success", "Kill switch", f"{rt.label}: closed {len(r['closed'])} remaining position(s).")
        if left != pending:
            self.kill["pending"] = left
            self.db.kv_set("kill_switch", self.kill)
            self.emit("kill_switch", {"engaged": True, "closed": [], "report": [], "pending": left})

    # ================================================================== accounts
    def account_info(self, rt: AccountRuntime) -> dict:
        h = rt.adapter.last_health or {}
        ready, why = self.can_trade(rt) if rt.armed else self.can_arm(rt)
        cfg = {k: v for k, v in (rt.record.get("config") or {}).items() if k != "symbol_map"}
        try:
            masked = self.secrets.masked(rt.id) if rt.kind != "paper" else {}
        except Exception:  # noqa: BLE001
            masked = {}
        env = rt.environment()
        return {"id": rt.id, "broker": rt.kind, "broker_label": BROKERS[rt.kind]["label"], "label": rt.label,
                "enabled": rt.enabled, "armed": rt.armed, "environment": env, "env_label": ENV_LABEL.get(env or "", "UNKNOWN"),
                "real_money": env in REAL_MONEY_ENVS, "connected": bool(rt.adapter.connected),
                "ready": ready, "ready_reason": why, "issues": h.get("issues", []), "account": h.get("account") or {},
                "caps": rt.adapter.caps.to_dict(), "config": cfg, "symbol_map": dict(rt.adapter.symbol_overrides),
                "secrets": masked, "data_source": rt.data_id, "data_label": getattr(rt.data, "label", rt.data_id),
                "live_unlocked": self.live_unlocked(rt) if rt.kind != "paper" else False,
                "live_env_allowed": self.live_env_on(rt.kind), "kpis": self.account_kpis(rt),
                "positions": len(rt.ours()), "deployments": [d["id"] for d in self.deployments.values() if d["account_id"] == rt.id]}

    def _validate_account(self, broker: str, config: dict, account_id: Optional[str]) -> Optional[str]:
        if broker not in BROKERS:
            return f"Unknown broker {broker!r}."
        if broker == "mt5":
            others = [rt for rt in self.accounts.values() if rt.kind == "mt5" and rt.enabled and rt.id != account_id]
            if others and config.get("enabled", True):
                return (f"Only one MetaTrader 5 account can be enabled at a time (its Python API drives one terminal). "
                        f"Disable {others[0].label} first.")
            try:
                if int(config.get("login") or 0) <= 0:
                    return "Enter the MT5 login number."
            except (TypeError, ValueError):
                return "The MT5 login must be a number."
            if not str(config.get("server") or "").strip():
                return "Enter the MT5 server name exactly as MetaTrader 5 shows it."
        if broker == "paper":
            src = config.get("data_source") or "demo"
            if src != "demo" and (src not in self.accounts or self.accounts[src].kind == "paper"):
                return "A paper account's prices come from Demo data or from one of your broker accounts."
            try:
                if float(config.get("starting_balance") or 10000) <= 0:
                    return "The starting balance must be positive."
            except (TypeError, ValueError):
                return "The starting balance must be a number."
        if broker == "delta" and config.get("region", "india") not in ("india", "global"):
            return "Delta region must be india or global."
        return None

    @staticmethod
    def _clean_config(broker: str, config: dict) -> dict:
        allowed = set(BROKERS[broker]["fields"]) | {"symbol_map", "leverage", "data_source", "starting_balance"}
        out = {k: v for k, v in (config or {}).items() if k in allowed}
        if broker == "mt5":
            out["login"] = int(out.get("login") or 0)
            out["server"] = str(out.get("server") or "").strip()
            out["path"] = str(out.get("path") or "").strip().strip('"')
        if broker == "delta":
            out["region"] = out.get("region") or "india"
            out["testnet"] = bool(out.get("testnet", True))
        if broker == "paper":
            out["data_source"] = out.get("data_source") or "demo"
            out["starting_balance"] = float(out.get("starting_balance") or 10000.0)
        return out

    async def create_account(self, broker: str, label: str, config: dict, secrets: dict) -> dict:
        err = self._validate_account(broker, config or {}, None)
        if err:
            return {"ok": False, "message": err}
        acc_id = f"{broker}-{uuid.uuid4().hex[:6]}"
        rec = {"id": acc_id, "broker": broker, "label": (label or BROKERS[broker]["label"]).strip()[:60],
               "config": self._clean_config(broker, config), "enabled": True, "armed": False}
        clean = {k: str(v).strip() for k, v in (secrets or {}).items() if k in BROKERS[broker]["secrets"] and str(v).strip()}
        if clean:
            self.secrets.set(acc_id, clean)
        self.db.save_account(rec)
        rt = self._build_runtime(rec)
        self.accounts[acc_id] = rt
        if rt.kind == "paper":
            rt.adapter.health()
            self._roll_day(rt)
            self._ensure_demo_markets()
        else:
            await self._connect(rt)
            self._roll_day(rt)
        self.toast("success", "Account added", f"{rec['label']} ({BROKERS[broker]['label']})")
        self._emit_accounts()
        return {"ok": True, "account": self.account_info(rt)}

    async def update_account(self, account_id: str, label: Optional[str], config: Optional[dict], secrets: Optional[dict],
                             enabled: Optional[bool]) -> dict:
        rt = self.accounts.get(account_id)
        if rt is None:
            return {"ok": False, "message": "Account not found."}
        rec = dict(rt.record)
        cfg = {**(rec.get("config") or {}), **(config or {})}
        if enabled is not None:
            cfg_check = {**cfg, "enabled": enabled}
        else:
            cfg_check = {**cfg, "enabled": rec.get("enabled", True)}
        err = self._validate_account(rec["broker"], cfg_check, account_id)
        if err:
            return {"ok": False, "message": err}
        if enabled is False and rt.ours():
            return {"ok": False, "message": f"{rt.label} has open QuantPilot positions: close them before disabling it."}
        rec["config"] = self._clean_config(rec["broker"], cfg)
        if label:
            rec["label"] = label.strip()[:60]
        if enabled is not None:
            rec["enabled"] = enabled
            if not enabled:
                rec["armed"] = False
        clean = {k: str(v).strip() for k, v in (secrets or {}).items()
                 if k in BROKERS[rec["broker"]]["secrets"] and str(v).strip()}  # blank = keep the stored secret
        if clean:
            self.secrets.update(account_id, clean)
        self.db.save_account(rec)
        if rt.kind not in ("paper", "mt5"):
            try:
                rt.adapter.disconnect()
            except Exception:  # noqa: BLE001
                pass
        new = self._build_runtime(rec)
        new.guardian = rt.guardian
        self.accounts[account_id] = new
        if new.kind == "paper":
            new.adapter.health()
        elif new.enabled:
            await self._connect(new)
        elif new.kind == "mt5":
            await asyncio.to_thread(self.bridge.shutdown)
        self._rebind_paper_data(account_id)
        self._ensure_demo_markets()
        self._emit_accounts()
        return {"ok": True, "account": self.account_info(new)}

    def delete_account(self, account_id: str) -> dict:
        rt = self.accounts.get(account_id)
        if rt is None:
            return {"ok": False, "message": "Account not found."}
        active = [d for d in self.deployments.values() if d["account_id"] == account_id and d["status"] == "active"]
        if active:
            return {"ok": False, "message": "Stop the strategies running on this account first."}
        if rt.ours():
            return {"ok": False, "message": "This account has open QuantPilot positions: close them first."}
        users = [o.label for o in self.accounts.values() if o.kind == "paper" and o.data_id == account_id]
        if users:
            return {"ok": False, "message": f"{', '.join(users)} use this account's prices: change their data source first."}
        if rt.kind == "paper" and sum(1 for o in self.accounts.values() if o.kind == "paper") <= 1:
            return {"ok": False, "message": "Keep at least one paper account."}
        for d in [d for d in self.deployments.values() if d["account_id"] == account_id]:
            self.db.delete_deployment(d["id"])
            self.deployments.pop(d["id"], None)
        try:
            self.secrets.delete(account_id)
        except Exception:  # noqa: BLE001
            pass
        if rt.kind not in ("paper", "mt5"):
            rt.adapter.disconnect()
        self.db.delete_account(account_id)
        self.db.kv_delete(f"guardian:{account_id}")
        self.accounts.pop(account_id, None)
        self._emit_accounts()
        return {"ok": True}

    async def test_account(self, broker: str, config: dict, secrets: dict, account_id: Optional[str] = None) -> dict:
        """Connect with the given details without saving them, and report what was found."""
        err = self._validate_account(broker, {**(config or {}), "enabled": False}, account_id)
        if err:
            return {"ok": False, "message": err}
        stored = self._secrets_for(account_id) if account_id else {}
        merged = {**stored, **{k: str(v).strip() for k, v in (secrets or {}).items() if str(v).strip()}}
        rec = {"id": account_id or f"test-{broker}", "broker": broker, "label": "Test", "config": self._clean_config(broker, config)}
        if broker == "paper":
            return {"ok": True, "message": "Paper accounts need no connection.", "environment": "paper"}
        kw: dict[str, Any] = {"bridge": self.bridge, "fallback_password": ""} if broker == "mt5" else {}
        adapter = build_adapter(rec, merged, None, None, **kw)
        try:
            await asyncio.to_thread(adapter.connect)
            h = await asyncio.to_thread(adapter.health)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": f"Connection failed: {type(exc).__name__}"}
        finally:
            if broker == "mt5":  # put the saved MT5 account back on the terminal
                cur = next((rt for rt in self.accounts.values() if rt.kind == "mt5" and rt.enabled), None)
                if cur is not None and cur.id != account_id:
                    await self._connect(cur)
        issues = h.get("issues") or []
        blocking = [i for i in issues if i.get("blocking", True)]
        acc = h.get("account") or {}
        env = adapter.environment()
        return {"ok": bool(h.get("connected")) and not blocking, "environment": env, "env_label": ENV_LABEL.get(env or "", "UNKNOWN"),
                "account": acc, "issues": issues, "instruments": len(adapter.catalog()),
                "message": ("Connected" + (f" · {acc.get('name') or ''} balance {acc.get('balance')} {acc.get('currency', '')}" if acc else "")
                            if h.get("connected") and not blocking else (blocking[0]["message"] if blocking else "Not connected"))}

    def arm_account(self, account_id: str, armed: bool) -> dict:
        rt = self.accounts.get(account_id)
        if rt is None:
            return {"ok": False, "message": "Account not found."}
        if rt.kind == "paper":
            return {"ok": True, "armed": True, "message": "Paper accounts always trade automatically."}
        if armed:
            ok, why = self.can_arm(rt)
            if not ok:
                return {"ok": False, "armed": rt.armed, "message": why}
        rt.record["armed"] = armed
        self.db.save_account(rt.record)
        if armed:
            deps = [get_strategy(d["strategy"]).label for d in self.deployments.values()
                    if d["account_id"] == rt.id and d["status"] == "active"]
            self.toast("success", f"Auto-trading ON · {rt.label}",
                       (f"Running {', '.join(deps)}. " if deps else "No strategy is active on it yet. ") +
                       f"{ENV_LABEL.get(rt.environment() or '', '')} account: trades are placed automatically.")
        else:
            self.toast("info", f"Auto-trading OFF · {rt.label}", "No new orders. Open positions keep their SL/TP at the broker.")
        self._emit_accounts()
        return {"ok": True, "armed": armed, "mode": self.mode_label()}

    def unlock_live(self, account_id: str, enable: bool, phrase: str = "") -> dict:
        rt = self.accounts.get(account_id)
        if rt is None or rt.kind == "paper":
            return {"ok": False, "live_unlocked": False, "message": "Choose a broker account."}
        if not enable:
            if rt.kind == "mt5":
                self.bridge.unlock_live(False)
            else:
                ids = [i for i in (self.db.kv_get("live_unlocked_accounts", []) or []) if i != rt.id]
                self.db.kv_set("live_unlocked_accounts", ids)
            if rt.armed and rt.environment() in REAL_MONEY_ENVS:
                self.arm_account(rt.id, False)
            self._emit_accounts()
            return {"ok": True, "live_unlocked": False, "message": "Live trading locked for this account."}
        if not self.live_env_on(rt.kind):
            var = "MT5_MODE=live (or TRADING_MODE=live)" if rt.kind == "mt5" else "TRADING_MODE=live"
            return {"ok": False, "live_unlocked": False,
                    "message": f"Live is hard-disabled: set {var} in .env and restart to allow unlocking."}
        if phrase.strip() != CONFIRM_PHRASE:
            return {"ok": False, "live_unlocked": False, "message": f'Type exactly "{CONFIRM_PHRASE}" to unlock live trading.'}
        if rt.kind == "mt5":
            if self.bridge.current_login() is None:
                return {"ok": False, "live_unlocked": False, "message": "Log in to your MT5 account first."}
            self.bridge.unlock_live(True)
        else:
            ids = set(self.db.kv_get("live_unlocked_accounts", []) or [])
            ids.add(rt.id)
            self.db.kv_set("live_unlocked_accounts", sorted(ids))
        self.toast("error", "LIVE TRADING UNLOCKED", f"{rt.label}: orders may now be sent to a real-money account. Risk of loss is real.")
        self._emit_accounts()
        return {"ok": True, "live_unlocked": True, "message": f"Live trading unlocked for {rt.label} (remembered across restarts)."}

    def instruments_for(self, account_id: Optional[str], strategy: Optional[str] = None) -> list[dict]:
        """The account's instrument list (broker catalog), with whether ``strategy`` may trade each one."""
        if account_id and account_id in self.accounts:
            rt = self.accounts[account_id]
            entries = rt.adapter.catalog() if rt.kind != "paper" else rt.adapter.catalog()  # type: ignore[attr-defined]
        else:
            entries = builtin_catalog()
        strat = REGISTRY.get(strategy or "")
        out = []
        for e in entries:
            d = e.to_dict()
            if strat is not None:
                ok = strat.supports_instrument(e.canonical)
                d["allowed"] = ok and e.tradable
                d["reason"] = "" if d["allowed"] else (
                    "Not tradable at this broker" if not e.tradable else
                    f"{strat.label} is written for {', '.join(strat.instruments) or ', '.join(strat.asset_classes)}")
            out.append(d)
        return out

    def refresh_instruments(self, account_id: str) -> int:
        rt = self.accounts.get(account_id)
        if rt is None or rt.kind == "paper":
            return 0
        return len(rt.adapter.refresh_catalog())

    def set_symbol_map(self, account_id: str, mapping: dict[str, str]) -> dict:
        rt = self.accounts.get(account_id)
        if rt is None:
            return {"ok": False, "message": "Account not found."}
        rt.adapter.set_symbol_map(mapping)
        rt.record.setdefault("config", {})["symbol_map"] = dict(rt.adapter.symbol_overrides)
        self.db.save_account(rt.record)
        return {"ok": True, "symbol_map": dict(rt.adapter.symbol_overrides)}

    def _emit_accounts(self) -> None:
        self.hub.emit("accounts", {"accounts": [self.account_info(rt) for rt in self.accounts.values()],
                                   "mode": self.mode_label()})

    @staticmethod
    def _validate_lot_sizing(params: dict, default_comment: str = "") -> tuple[Optional[str], dict]:
        mode = str((params or {}).get("lot_mode", "dynamic")).strip().lower()
        if mode not in ("dynamic", "fixed"):
            return "Lot size mode must be 'fixed' or 'dynamic'.", {}
        raw_lot = (params or {}).get("fixed_lot", 0.01)
        try:
            lot = float(raw_lot)
        except (TypeError, ValueError):
            return "Fixed lot size must be a number.", {}
        if not (0 < lot <= 1000):
            return "Fixed lot size must be greater than 0 (and at most 1000).", {}
        raw_comment = (params or {}).get("order_comment")
        comment = str(default_comment if raw_comment is None else raw_comment).strip()[:64] or default_comment[:64]
        return None, {"lot_mode": mode, "fixed_lot": round(lot, 6), "order_comment": comment}

    # ================================================================== deployments
    def deployment_info(self, d: dict) -> dict:
        strat = get_strategy(d["strategy"])
        rt = self.accounts.get(d["account_id"])
        tf = self.timeframe_for(d, rt)[0] if rt else strat.timeframe
        state, reason = "stopped", ""
        if d["status"] == "active" and rt is not None:
            ok, why = self.can_trade(rt)
            state, reason = ("running", "") if ok else ("paused", why)
            if self.kill_engaged:
                state, reason = "paused", "Kill switch engaged"
        mine = [p for p in (rt.ours() if rt else []) if p.get("deployment_id") == d["id"]]
        today = _utc_day(time.time())
        pnl = sum(float(t.get("pnl") or 0) for t in self.db.trades(300, d["account_id"])
                  if t.get("deployment_id") == d["id"] and t.get("closed_at") and _utc_day(float(t["closed_at"])) == today)
        pnl += sum(float(p.get("unrealized_pnl") or 0) for p in mine)
        params = dict(d.get("params") or {})
        params.setdefault("lot_mode", "dynamic")
        params.setdefault("fixed_lot", 0.01)
        params.setdefault("order_comment", f"QP_{strat.label}")
        return {**d, "params": params, "strategy_label": strat.label, "account_label": rt.label if rt else "?", "broker": rt.kind if rt else "?",
                "timeframe": tf, "state": state, "state_reason": reason, "open_positions": len(mine),
                "today_pnl": round(pnl, 2), "demo_only": strat.demo_only, "info": strat.info(d.get("params"))}

    def _validate_deployment(self, strategy: str, account_id: str, instruments: list[str], params: dict,
                             dep_id: Optional[str] = None) -> tuple[Optional[str], dict]:
        if strategy not in REGISTRY:
            return f"Unknown strategy {strategy!r}.", {}
        strat = REGISTRY[strategy]
        rt = self.accounts.get(account_id)
        if rt is None:
            return "Choose an account.", {}
        if not rt.enabled:
            return f"{rt.label} is disabled.", {}
        if not instruments:
            return "Choose at least one instrument.", {}
        bad = [i for i in instruments if not strat.supports_instrument(i)]
        if bad:
            return (f"{strat.label} is written for {', '.join(strat.instruments) or ', '.join(strat.asset_classes)}: "
                    f"{', '.join(bad)} not supported."), {}
        missing = [i for i in instruments if not rt.adapter.supports(i)]
        if missing:
            return (f"{rt.label} does not offer {', '.join(missing)}"
                    + (" (connect it first, or set the symbol mapping)." if rt.kind != "paper" else ".")), {}
        if strat.demo_only and rt.environment() in REAL_MONEY_ENVS:
            return f"{strat.label} only runs on paper, demo or testnet accounts.", {}
        lot_err, sizing = self._validate_lot_sizing(params or {}, default_comment=f"QP_{strat.label}")
        if lot_err:
            return lot_err, {}
        merged = {**self.params_for(strategy), **{k: v for k, v in (params or {}).items() if k in strat.params}}
        errs = strat.validate_params(merged, self.rules)
        if errs:
            return " ".join(errs), {}
        for d in self.deployments.values():
            if (d["id"] != dep_id and d["status"] == "active" and d["strategy"] == strategy and d["account_id"] == account_id
                    and set(d["instruments"]) & set(instruments)):
                return f"{strat.label} is already running on {rt.label} for {', '.join(sorted(set(d['instruments']) & set(instruments)))}.", {}
        return None, {**strat.coerce(merged), **sizing}

    def create_deployment(self, strategy: str, account_id: str, instruments: list[str], params: Optional[dict] = None,
                          start: bool = True) -> dict:
        instruments = list(dict.fromkeys(instruments or []))
        err, coerced = self._validate_deployment(strategy, account_id, instruments, params or {})
        if err:
            return {"ok": False, "message": err}
        dep = {"id": f"dep-{uuid.uuid4().hex[:8]}", "strategy": strategy, "account_id": account_id, "instruments": instruments,
               "params": coerced, "status": "active" if start else "stopped", "created": time.time()}
        self.db.save_deployment(dep)
        self.deployments[dep["id"]] = dep
        self._ensure_demo_markets()
        msg = self._after_start(dep) if start else "Saved (stopped)."
        self._emit_deployments()
        return {"ok": True, "deployment": self.deployment_info(dep), "message": msg}

    def _after_start(self, dep: dict) -> str:
        rt = self.accounts[dep["account_id"]]
        strat = get_strategy(dep["strategy"])
        note = ""
        if rt.kind != "paper" and not rt.armed:
            res = self.arm_account(rt.id, True)
            note = "" if res["ok"] else f" Paused until auto-trading can start on {rt.label}: {res['message']}"
        if rt.adapter.caps.position_mode == "netting":
            others = [d for d in self.deployments.values() if d["id"] != dep["id"] and d["status"] == "active"
                      and d["account_id"] == rt.id and set(d["instruments"]) & set(dep["instruments"])]
            if others:
                note += " Note: this account holds one position per symbol, so these strategies take turns on shared symbols."
        if strat.key == TEST:
            self.toast("warning", "TEST strategy ON",
                       "Random BUY/SELL every 1-minute close, minimum lot, small TP/SL. For demonstrations only: it has no edge.")
        else:
            self.toast("success", f"{strat.label} ON", f"{rt.label} · {', '.join(dep['instruments'])}.{note}")
        return f"{strat.label} is active on {rt.label}.{note}"

    def update_deployment(self, dep_id: str, instruments: Optional[list[str]] = None, params: Optional[dict] = None,
                          account_id: Optional[str] = None) -> dict:
        d = self.deployments.get(dep_id)
        if d is None:
            return {"ok": False, "message": "Strategy deployment not found."}
        target_account = account_id if account_id is not None else d["account_id"]
        if target_account != d["account_id"] and d["status"] == "active":
            return {"ok": False, "message": "Stop the strategy before switching its account."}
        inst = list(dict.fromkeys(instruments)) if instruments is not None else d["instruments"]
        err, coerced = self._validate_deployment(d["strategy"], target_account, inst, {**d.get("params", {}), **(params or {})}, dep_id)
        if err:
            return {"ok": False, "message": err}
        d.update({"account_id": target_account, "instruments": inst, "params": coerced})
        self.db.save_deployment(d)
        self._ensure_demo_markets()
        self._emit_deployments()
        return {"ok": True, "deployment": self.deployment_info(d)}

    def deployment_positions(self, dep_id: str) -> list[dict]:
        d = self.deployments.get(dep_id)
        if d is None:
            return []
        rt = self.accounts.get(d["account_id"])
        return [p for p in (rt.ours(fresh=rt.kind != "paper") if rt else []) if p.get("deployment_id") == dep_id]

    def stop_deployment(self, dep_id: str, close_positions: bool = False) -> dict:
        d = self.deployments.get(dep_id)
        if d is None:
            return {"ok": False, "message": "Strategy deployment not found."}
        d["status"] = "stopped"  # first: blocks new entries ("Deployment active" veto) before anything is closed
        self.db.save_deployment(d)
        rt = self.accounts.get(d["account_id"])
        closed, failed = [], []
        if close_positions and rt is not None:
            for p in self.deployment_positions(dep_id):
                try:
                    r = rt.adapter.close_position(p["id"], None, "Strategy switched off")
                except Exception as exc:  # noqa: BLE001
                    r = OrderResult(False, type(exc).__name__)
                (closed if r.ok else failed).append(p["id"] if r.ok else f"{p['instrument']} #{p['id']}: {r.message}")
            rt.positions_ts = 0.0
        strat = get_strategy(d["strategy"])
        self.toast("info", f"{strat.label} OFF", f"{rt.label if rt else ''}" +
                   (f" · closed {len(closed)} trade(s)" if closed else "") + (f" · {len(failed)} could not be closed" if failed else ""))
        self._emit_deployments()
        return {"ok": not failed, "closed": closed, "failed": failed,
                "message": "Stopped." if not failed else "Stopped, but some trades could not be closed: " + "; ".join(failed)}

    def start_deployment(self, dep_id: str) -> dict:
        d = self.deployments.get(dep_id)
        if d is None:
            return {"ok": False, "message": "Strategy deployment not found."}
        err, coerced = self._validate_deployment(d["strategy"], d["account_id"], d["instruments"], d.get("params") or {}, dep_id)
        if err:
            return {"ok": False, "message": err}
        d.update({"status": "active", "params": coerced})
        self.db.save_deployment(d)
        self._ensure_demo_markets()
        msg = self._after_start(d)
        self._emit_deployments()
        return {"ok": True, "deployment": self.deployment_info(d), "message": msg}

    def delete_deployment(self, dep_id: str) -> dict:
        d = self.deployments.get(dep_id)
        if d is None:
            return {"ok": False, "message": "Strategy deployment not found."}
        if d["status"] == "active":
            self.stop_deployment(dep_id, False)
        self.db.delete_deployment(dep_id)
        self.deployments.pop(dep_id, None)
        self._emit_deployments()
        return {"ok": True}

    def switch(self, stop_ids: list[str], start: Optional[dict], close_positions: bool, start_id: Optional[str] = None) -> dict:
        """Stop some deployments (optionally closing their trades), then activate another: a new one (``start``) or a
        saved, stopped one (``start_id``). Manual trades and other strategies' trades are never touched."""
        stop_ids = [i for i in stop_ids if i != start_id]
        if start_id is not None:
            if start_id not in self.deployments:
                return {"ok": False, "message": "Strategy deployment not found."}
            d = self.deployments[start_id]
            start = None
            saved = {i: self.deployments[i]["status"] for i in stop_ids if i in self.deployments}
            for i in saved:
                self.deployments[i]["status"] = "stopped"
            err, _ = self._validate_deployment(d["strategy"], d["account_id"], d["instruments"], d.get("params") or {}, start_id)
            for i, st in saved.items():
                self.deployments[i]["status"] = st
            if err:
                return {"ok": False, "message": err}
        if start:
            # validate the new one first (ignoring the deployments being stopped) so a bad request changes nothing
            saved = {i: self.deployments[i]["status"] for i in stop_ids if i in self.deployments}
            for i in saved:
                self.deployments[i]["status"] = "stopped"
            err, _ = self._validate_deployment(start.get("strategy", ""), start.get("account_id", ""),
                                               list(start.get("instruments") or []), start.get("params") or {})
            for i, st in saved.items():
                self.deployments[i]["status"] = st
            if err:
                return {"ok": False, "message": err}
        reports = {i: self.stop_deployment(i, close_positions) for i in stop_ids if i in self.deployments}
        failed = [f for r in reports.values() for f in r.get("failed", [])]
        out: dict[str, Any] = {"ok": not failed, "stopped": list(reports), "closed": [c for r in reports.values() for c in r.get("closed", [])],
                               "failed": failed}
        if start or start_id is not None:
            res = (self.start_deployment(start_id) if start_id is not None else
                   self.create_deployment(start["strategy"], start["account_id"], list(start.get("instruments") or []),  # type: ignore[index]
                                          start.get("params") or {}, True))  # type: ignore[union-attr]
            out["started"] = res.get("deployment")
            out["ok"] = out["ok"] and res["ok"]
            out["message"] = res.get("message", "")
        if failed:
            out["message"] = (out.get("message", "") + " Some trades could not be closed: " + "; ".join(failed)).strip()
        return out

    def _emit_deployments(self) -> None:
        self.hub.emit("deployments", {"deployments": [self.deployment_info(d) for d in self.deployments.values()]})

    # ================================================================== settings
    def set_rules(self, values: dict, validate_only: bool = False) -> list[str]:
        errors = self.rules.validate(values)
        if errors or validate_only:
            return errors
        self.rules.update(values)
        self.db.kv_set("rules", self.rules.to_dict())
        return []

    def set_default_params(self, key: str, values: dict) -> list[str]:
        strat = REGISTRY[key]
        merged = {**self.params_for(key), **{k: v for k, v in (values or {}).items() if k in strat.params}}
        errs = strat.validate_params(merged, self.rules)
        if errs:
            return errs
        self.strategy_defaults[key] = strat.coerce(merged)
        self.db.kv_set(f"params:{key}", self.strategy_defaults[key])
        return []

    # ================================================================== reads
    def clock(self) -> float:
        demo_used = any(rt.data_id == "demo" for rt in self.accounts.values() if rt.enabled)
        return float(self.feed.clock()) if demo_used else time.time()

    def mode_label(self) -> str:
        armed = [rt for rt in self.accounts.values() if rt.kind != "paper" and rt.armed and rt.enabled]
        if armed:
            armed.sort(key=lambda rt: rt.environment() not in REAL_MONEY_ENVS)
            rt = armed[0]
            label = f"{rt.kind.upper()} {ENV_LABEL.get(rt.environment() or '', 'OFFLINE')}"
            return label + (f" +{len(armed) - 1}" if len(armed) > 1 else "")
        papers = [rt for rt in self.accounts.values() if rt.kind == "paper" and rt.enabled]
        return "PAPER" if any(rt.data.live for rt in papers) else "DEMO"

    def account_kpis(self, rt: AccountRuntime) -> dict:
        eq = rt.equity()
        bal = rt.balance()
        eqv = float(eq or 0.0)
        start = rt.guardian.day_start_equity or eqv
        trades = self.db.trades(500, rt.id)
        wins = [t for t in trades if (t["pnl"] or 0) > 0]
        dd = max(0.0, (start - eqv) / start * 100) if start and eq is not None else 0.0
        open_risk = 0.0
        for p in rt.ours():
            if not p.get("stop_loss"):
                continue
            spec = get_spec(p["instrument"])
            cs = spec.contract_size if spec else 1.0
            dist = (p["entry_price"] - p["stop_loss"]) if p["direction"] == "LONG" else (p["stop_loss"] - p["entry_price"])
            open_risk += max(0.0, dist) * float(p["volume"]) * cs
        return {"equity": round(eqv, 2), "balance": round(float(bal or 0.0), 2), "today_pnl": round(eqv - start, 2) if eq is not None else 0.0,
                "today_pnl_pct": round((eqv - start) / start * 100, 3) if start and eq is not None else 0.0,
                "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else 0.0, "trades": len(trades),
                "open_risk": round(open_risk, 2), "open_risk_pct": round(open_risk / eqv * 100, 2) if eqv else 0.0,
                "drawdown_pct": round(dd, 3), "dd_limit_pct": self.rules.daily_drawdown_kill_pct,
                "currency": (rt.adapter.last_health.get("account") or {}).get("currency", "USD"),
                "kill_switch": self.kill_engaged, "known": eq is not None}

    def kpis(self) -> dict:
        """Totals across enabled accounts (equity in each account's currency; USDT and USDC count as USD)."""
        per = [self.account_kpis(rt) for rt in self.accounts.values() if rt.enabled]
        per = [k for k in per if k["known"]]
        eq = sum(k["equity"] for k in per)
        start = sum(k["equity"] - k["today_pnl"] for k in per)
        trades = self.db.trades(500)
        wins = [t for t in trades if (t["pnl"] or 0) > 0]
        risk = sum(k["open_risk"] for k in per)
        return {"equity": round(eq, 2), "balance": round(sum(k["balance"] for k in per), 2), "today_pnl": round(eq - start, 2),
                "today_pnl_pct": round((eq - start) / start * 100, 3) if start else 0.0,
                "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else 0.0, "trades": len(trades),
                "open_risk": round(risk, 2), "open_risk_pct": round(risk / eq * 100, 2) if eq else 0.0,
                "drawdown_pct": max([k["drawdown_pct"] for k in per] or [0.0]), "dd_limit_pct": self.rules.daily_drawdown_kill_pct,
                "kill_switch": self.kill_engaged, "accounts": len(per)}

    def positions(self) -> list[dict]:
        out = []
        for rt in self.accounts.values():
            if not rt.enabled:
                continue
            for p in rt.positions():
                out.append({**p, "account_label": rt.label})
        return out

    def banner(self) -> Optional[str]:
        if self.kill_engaged:
            pend = self.kill.get("pending") or []
            return "Kill switch engaged: no new orders on any account." + (" Retrying to close remaining positions." if pend else "")
        for rt in self.accounts.values():
            if rt.kind != "paper" and rt.enabled and rt.armed:
                ok, why = self.can_trade(rt)
                if not ok:
                    return f"{rt.label}: auto-trading is ON but paused: {why}"
        for rt in self.accounts.values():
            if rt.kind == "paper" and rt.enabled and not rt.adapter.is_ready():
                return f"{rt.label}: its price source is offline, so its strategies are paused."
        return None

    def candles(self, instrument: str, source: Optional[str], tf: str, n: int) -> tuple[list[dict], str]:
        """Candles for the chart from the Demo feed or an account's data."""
        data: Optional[MarketData] = self.demo
        if source and source != "demo":
            rt = self.accounts.get(source)
            data = rt.data if rt else None
        if data is None or not data.supports(instrument):
            return [], "demo" if data is self.demo else (source or "demo")
        if isinstance(data, DemoData):
            if tf == "M5" or tf not in TF_SECONDS or TF_SECONDS[tf] < 300:
                return self.feed.candles(instrument, n), "demo"
            mult = TF_SECONDS[tf] // 300
            return resample_bars(self.feed.candles(instrument, n * mult + mult), TF_SECONDS[tf])[-n:], "demo"
        return data.candles(instrument, tf, n), getattr(data, "id", source or "")

    def latest_cycle(self, instrument: str) -> Optional[dict]:
        rows = [c for c in self.last_cycle.values() if c.get("instrument") == instrument]
        if not rows:
            return None
        with_setup = [c for c in rows if c.get("setup")]
        return max(with_setup or rows, key=lambda c: c.get("ts", 0))

    def strategy_catalog(self) -> list[dict]:
        out = []
        for k, s in REGISTRY.items():
            info = s.info(self.params_for(k))
            info["asset_classes"] = list(s.asset_classes)
            out.append(info)
        return out

    def watch_instruments(self) -> list[str]:
        seen: list[str] = []
        for d in self.deployments.values():
            if d["status"] == "active":
                for i in d["instruments"]:
                    if i not in seen:
                        seen.append(i)
        return seen or list(INSTRUMENTS)

    def get_ai_config(self) -> dict:
        cfg = self.db.kv_get("ai_config", None) or {}
        mode = str(cfg.get("mode") or ("none" if self.settings.ai_provider == "none" else "auto")).lower()
        if mode not in ("auto", "none"):
            mode = "auto"
        providers_cfg = cfg.get("providers") or {}
        default_timeout = float(self.settings.analyst_timeout_s)
        providers_out = []
        for meta in AI_PROVIDERS:
            pid = meta["id"]
            saved = providers_cfg.get(pid) or {}
            env_key, env_model, env_base = _env_for(pid, self.settings)
            saved_key = str(saved.get("api_key") or "").strip()
            has_key = bool(saved_key or env_key)
            key_source = "saved" if saved_key else ("env" if env_key else "none")
            providers_out.append({
                "id": pid,
                "label": meta["label"],
                "desc": meta["desc"],
                "models": meta["models"],
                "default_model": meta["default_model"],
                "default_base_url": meta["default_base_url"],
                "model": str(saved.get("model") or "").strip() or env_model,
                "base_url": str(saved.get("base_url") or "").strip().rstrip("/") or env_base,
                "timeout_s": float(saved.get("timeout_s") or default_timeout),
                "has_key": has_key,
                "key_source": key_source,
                "allow_empty_key": meta["allow_empty_key"],
            })
        active_id = self.analyst.client.mode if self.analyst.client else "none"
        return {
            "mode": mode,
            "active_provider": cfg.get("active_provider") or active_id,
            "active_label": self.analyst.label,
            "active_model": self.analyst.model,
            "analyst_mode": self.analyst.mode,
            "providers": providers_out,
        }

    def update_ai_config(self, payload: dict) -> dict:
        cfg = dict(self.db.kv_get("ai_config", None) or {})
        providers_cfg = dict(cfg.get("providers") or {})
        mode = str(payload.get("mode") or cfg.get("mode") or "auto").strip().lower()
        if mode not in ("auto", "none"):
            return {"ok": False, "message": "Mode must be 'auto' or 'none'."}
        cfg["mode"] = mode

        pid = str(payload.get("provider") or "").strip().lower()
        if pid:
            if pid not in PROVIDER_MAP:
                return {"ok": False, "message": f"Unknown AI provider {pid!r}."}
            meta = PROVIDER_MAP[pid]
            prev = dict(providers_cfg.get(pid) or {})
            if payload.get("clear_key"):
                prev.pop("api_key", None)
            elif payload.get("api_key") is not None and str(payload["api_key"]).strip():
                prev["api_key"] = str(payload["api_key"]).strip()
            if payload.get("model") is not None:
                prev["model"] = str(payload["model"]).strip() or meta["default_model"]
            if payload.get("base_url") is not None:
                prev["base_url"] = str(payload["base_url"]).strip().rstrip("/") or meta["default_base_url"]
            if payload.get("timeout_s") is not None:
                try:
                    t = float(payload["timeout_s"])
                except (TypeError, ValueError):
                    return {"ok": False, "message": "Timeout must be a number."}
                if not (1 <= t <= 300):
                    return {"ok": False, "message": "Timeout must be between 1 and 300 seconds."}
                prev["timeout_s"] = t
            providers_cfg[pid] = prev
            if payload.get("activate", True) and mode != "none":
                cfg["active_provider"] = pid

        cfg["providers"] = providers_cfg
        self.db.kv_set("ai_config", cfg)
        client = build_llm_from_ai_config(cfg, self.settings)
        self.analyst.set_client(client)
        self.hub.emit("settings", {
            "analyst_mode": self.analyst.mode,
            "model": self.analyst.model,
            "ai_provider": self.analyst.label,
        })
        return {"ok": True, **self.get_ai_config()}

    def test_ai_connection(self, payload: dict) -> dict:
        pid = str(payload.get("provider") or "").strip().lower()
        if pid not in PROVIDER_MAP:
            return {"ok": False, "models": [], "message": f"Unknown AI provider {pid!r}."}
        meta = PROVIDER_MAP[pid]
        cfg = self.db.kv_get("ai_config", None) or {}
        saved = (cfg.get("providers") or {}).get(pid) or {}
        env_key, _, env_base = _env_for(pid, self.settings)
        key = str(payload.get("api_key") or "").strip() or str(saved.get("api_key") or "").strip() or env_key
        base_url = str(payload.get("base_url") or "").strip().rstrip("/") or str(saved.get("base_url") or "").strip().rstrip("/") or env_base
        t0 = time.monotonic()
        models, err = list_models_for_provider(pid, key, base_url)
        ms = int((time.monotonic() - t0) * 1000)
        if err:
            return {"ok": False, "models": [], "message": err}
        return {"ok": True, "models": models, "latency_ms": ms,
                "message": f"Connected to {meta['label']} ({len(models)} models loaded) in {ms} ms."}

    def test_ai_config(self, payload: dict) -> dict:
        pid = str(payload.get("provider") or "").strip().lower()
        if pid not in PROVIDER_MAP:
            return {"ok": False, "message": f"Unknown AI provider {pid!r}."}
        meta = PROVIDER_MAP[pid]
        cfg = self.db.kv_get("ai_config", None) or {}
        saved = (cfg.get("providers") or {}).get(pid) or {}
        env_key, env_model, env_base = _env_for(pid, self.settings)
        key = str(payload.get("api_key") or "").strip() or str(saved.get("api_key") or "").strip() or env_key
        if not key and not meta["allow_empty_key"]:
            return {"ok": False, "message": f"Enter an API key for {meta['label']} first."}
        model = str(payload.get("model") or "").strip() or str(saved.get("model") or "").strip() or env_model
        base_url = str(payload.get("base_url") or "").strip().rstrip("/") or str(saved.get("base_url") or "").strip().rstrip("/") or env_base
        prompt = str(payload.get("prompt") or "hi").strip() or "hi"
        try:
            timeout_s = float(payload.get("timeout_s") or saved.get("timeout_s") or self.settings.analyst_timeout_s)
        except (TypeError, ValueError):
            timeout_s = float(self.settings.analyst_timeout_s)
        client = build_client_for_provider(pid, key, model, base_url, min(timeout_s, 30.0))
        if client is None:
            return {"ok": False, "message": f"Could not initialize {meta['label']}."}
        t0 = time.monotonic()
        try:
            reply = client.complete("You are a helpful assistant. Reply briefly.", [{"role": "user", "content": prompt}],
                                    max_tokens=64, json_mode=False)
        except LLMError as exc:
            return {"ok": False, "message": f"{meta['label']} response failed: {exc}"}
        ms = int((time.monotonic() - t0) * 1000)
        clean_reply = (reply or "").strip()
        return {"ok": True, "latency_ms": ms, "reply": clean_reply,
                "message": f"Response from {meta['label']} ({model}) in {ms} ms."}

    def state(self) -> dict:
        focus = next((rt for rt in self.accounts.values() if rt.enabled), None)
        return {
            "mode": self.mode_label(), "banner": self.banner(), "analyst_mode": self.analyst.mode, "model": self.analyst.model,
            "ai_provider": self.analyst.label, "pipeline": PIPELINE_ORDER, "confirm_phrase": CONFIRM_PHRASE,
            "trading_mode_env": self.settings.trading_mode, "mt5_mode_env": self.settings.mt5_mode,
            "kill_switch": self.kill_engaged, "kill": self.kill,
            "accounts": [self.account_info(rt) for rt in self.accounts.values()],
            "deployments": [self.deployment_info(d) for d in self.deployments.values()],
            "strategies": self.strategy_catalog(), "brokers": BROKERS,
            "kpis": self.kpis(), "positions": self.positions(),
            "equity_curves": {rt.id: self.db.equity_points(rt.id, 600) for rt in self.accounts.values() if rt.enabled},
            "focus_account": focus.id if focus else None,
            "last_cycle": self.last_cycle, "recent_events": self.db.events(250),
            "session": session_info(datetime.fromtimestamp(self.clock(), tz=timezone.utc)),
            "rules": self.rules.to_dict(), "instruments": self.watch_instruments(),
            "mt5": self.bridge.last_health, "mt5_sync": self.mt5_sync, "server_offset_s": self.bridge.server_offset_s,
            "cycles": self.cycles, "paused": self.paused,
        }

    # ================================================================== demo scenario
    def run_demo_scenario(self, instrument: Optional[str] = None) -> dict:
        """Plant a textbook sweep in the demo feed and speed up the replay so it plays out in ~30 s."""
        demo_deps = self.active_deployments("demo")
        insts = [i for d in demo_deps for i in d["instruments"] if d["strategy"] != TEST]
        if not insts:
            return {"ok": False, "message": "Demo scenarios need a strategy running on a Demo-data paper account."}
        if instrument is None:
            sess = session_for(self.feed.clock())
            instrument = "XAUUSD" if ("XAUUSD" in insts and sess in self.rules.allowed_sessions_xau) else (
                "BTCUSD" if "BTCUSD" in insts else insts[0])
        if not demo_supported(instrument):
            return {"ok": False, "message": f"No Demo market for {instrument}."}
        market = self.feed.market(instrument)
        if market.plan is not None:
            return {"ok": False, "message": "A sweep is already playing out. Watch the chart!"}
        from .indicators import to_frame

        df = to_frame(market.candles[-900:])
        levels = map_liquidity(df, instrument, self.params)
        plan = market.force_scenario([(lv.side, lv.price) for lv in levels])
        if not plan:
            return {"ok": False, "message": "No suitable liquidity level near price right now; try again shortly."}
        for rt in self.accounts.values():  # the planted level must not be on cooldown from earlier demo signals
            rt.guardian.recent_signals = {k: v for k, v in rt.guardian.recent_signals.items() if not k.startswith(instrument)}
        self.scenario_until = time.time() + 40
        self.toast("info", "Demo scenario armed", f"{instrument}: price will hunt the {plan['side']} at {plan['level']:.2f}.")
        return {"ok": True, "instrument": instrument, **plan}


__all__ = ["Engine", "AccountRuntime", "PIPELINE_ORDER", "demo_history_days"]
