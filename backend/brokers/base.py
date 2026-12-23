"""Broker adapter interface shared by Paper, MT5, Delta Exchange, CoinDCX and Coinbase.

Every method is synchronous (the async engine calls them through ``asyncio.to_thread``) and must never raise for
ordinary broker problems: it returns an ``OrderResult`` with ``ok=False`` and a human-readable message, or an empty
list. Health reports use the same ``{"code", "message", "fix"}`` issue shape everywhere so the UI can show fixes.

Positions are normalized to one dict shape (see ``position_dict``) so the engine, AEGIS and the UI never care which
broker they came from. QuantPilot's own positions carry metadata in the ``positions_meta`` table (deployment,
strategy, signal, initial stop, TP1/TP2, break-even/partial flags): the generic ``manage`` below uses it to apply
break-even at 1R, a 50% partial at TP1 and a trailing stop on any broker that can modify stops and close partially.
"""
from __future__ import annotations

import logging
import math
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..core.instruments import SPECS, CatalogEntry, InstrumentSpec, builtin_catalog, canonicalize, classify, get_spec, register

log = logging.getLogger("quantpilot.brokers")

REAL_MONEY_ENVS = {"live", "contest"}  # environments where orders move real money (or are not a sandbox)
TF_SECONDS = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}


@dataclass
class Capabilities:
    can_short: bool = True
    native_sl_tp: bool = True
    partial_close: bool = True
    position_mode: str = "hedging"  # hedging | netting
    has_testnet: bool = False
    timeframes: tuple[str, ...] = ("M1", "M5", "M15", "M30", "H1", "H4")
    products: str = "CFD"  # shown in the UI: "CFD", "Perpetual futures", "Spot (long only)"

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class OrderRequest:
    signal_id: str
    deployment_id: str
    strategy: str
    instrument: str
    direction: str  # LONG | SHORT
    volume: float  # in the broker's lots/contracts/base units (already normalized by AEGIS sizing)
    sl: float
    tp1: float
    tp2: float
    entry: float  # the plan entry (paper fills here on synthetic data)
    cooldown_s: float = 60.0
    extra_meta: Optional[dict] = None
    ts: Optional[float] = None
    comment: Optional[str] = None
    magic: Optional[int] = None


@dataclass
class OrderResult:
    ok: bool
    message: str
    position_id: Optional[str] = None
    price: Optional[float] = None
    volume: Optional[float] = None
    symbol: Optional[str] = None
    duplicate: bool = False
    retcode: Optional[int] = None
    ticket: Optional[int] = None

    def to_dict(self) -> dict:
        return dict(self.__dict__)


CATALOG_VERSION = 2  # bump when canonicalization changes, so cached broker catalogs are rebuilt


def position_dict(*, id: str, instrument: str, symbol: str, direction: str, volume: float, entry_price: float,
                  price_current: float, sl: float, tp: float, profit: float, ours: bool, opened_at: float,
                  meta: Optional[dict] = None, account_id: str = "", venue: str = "") -> dict:
    m = meta or {}
    return {"id": str(id), "instrument": instrument, "symbol": symbol, "direction": direction, "volume": volume,
            "entry_price": entry_price, "price_current": price_current, "stop_loss": sl, "take_profit": tp,
            "take_profit_1": m.get("tp1"), "take_profit_2": m.get("tp2", tp), "unrealized_pnl": round(float(profit or 0.0), 2),
            "ours": ours, "opened_at": opened_at, "account_id": account_id, "venue": venue,
            "deployment_id": m.get("deployment_id"), "strategy": m.get("strategy"), "signal_id": m.get("signal_id"),
            "tp1_hit": bool(m.get("tp1_hit")), "breakeven": bool(m.get("be"))}


def round_step(x: float, step: float) -> float:
    if step <= 0:
        return x
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return round(round(x / step) * step, decimals + 2)


def floor_step(x: float, step: float) -> float:
    if step <= 0:
        return x
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return round(math.floor(x / step + 1e-9) * step, decimals)


class MarketData(ABC):
    """Where a desk reads candles and quotes: the synthetic Demo feed or a connected broker."""

    id: str = ""
    live: bool = False
    label: str = ""

    @abstractmethod
    def candles(self, instrument: str, timeframe: str, n: int) -> list[dict]: ...

    @abstractmethod
    def price(self, instrument: str) -> Optional[float]: ...

    def snapshot(self, instrument: str) -> Optional[dict]:
        return None

    def spread_points(self, instrument: str) -> float:
        snap = self.snapshot(instrument) or {}
        sp = float(snap.get("spread_price") or 0.0)
        spec = get_spec(instrument)
        return sp / spec.point if (sp and spec) else float(snap.get("spread_points", 0.0))

    def supports(self, instrument: str) -> bool:
        return True

    def clock(self) -> float:
        return time.time()

    @property
    def available(self) -> bool:
        return True


class DemoData(MarketData):
    """The synthetic 5-minute Demo feed (one shared clock)."""

    id = "demo"
    live = False
    label = "Demo (synthetic)"

    def __init__(self, feed: Any) -> None:
        self.feed = feed

    def candles(self, instrument: str, timeframe: str, n: int) -> list[dict]:
        return self.feed.candles(instrument, n)

    def price(self, instrument: str) -> Optional[float]:
        return self.feed.price_or_none(instrument)

    def spread_points(self, instrument: str) -> float:
        return self.feed.spread_points(instrument)

    def supports(self, instrument: str) -> bool:
        return self.feed.has(instrument)

    def clock(self) -> float:
        return float(self.feed.clock())


class BrokerAdapter(MarketData):
    """Base class of every broker connection. Subclasses implement the abstract primitives."""

    kind: str = ""
    caps = Capabilities()
    live = True

    def __init__(self, account: dict, secrets: dict, db: Any, emit: Optional[Callable[[str, dict], None]] = None) -> None:
        self.account = account
        self.id = account["id"]
        self.label = account.get("label") or self.kind
        self.config: dict = dict(account.get("config") or {})
        self.secrets = secrets or {}
        self.db = db
        self.emit = emit or (lambda kind, payload: None)
        self.connected = False
        self.last_health: dict = {}
        self._catalog: dict[str, CatalogEntry] = {}
        self._raw: list[CatalogEntry] = []
        self._by_symbol: dict[str, str] = {}
        self.symbol_overrides: dict[str, str] = dict(self.config.get("symbol_map") or {})
        cached = db.catalog(self.id) if db is not None else None
        if cached and all(r.get("v") == CATALOG_VERSION for r in cached):  # older caches used older symbol rules
            self._load_catalog_dicts(cached)

    # ------------------------------------------------------------------ connection
    @abstractmethod
    def connect(self) -> bool: ...

    def disconnect(self) -> None:
        self.connected = False

    @abstractmethod
    def health(self) -> dict: ...

    def environment(self) -> Optional[str]:
        return (self.last_health.get("account") or {}).get("environment") or self.config.get("environment")

    def is_ready(self) -> bool:
        h = self.last_health
        return bool(h.get("connected")) and not any(i.get("blocking", True) for i in h.get("issues", []))

    def position_mode(self) -> str:
        return self.caps.position_mode

    def equity(self) -> Optional[float]:
        acc = self.last_health.get("account") or {}
        return float(acc["equity"]) if acc.get("equity") is not None else None

    def balance(self) -> Optional[float]:
        acc = self.last_health.get("account") or {}
        return float(acc["balance"]) if acc.get("balance") is not None else None

    # ------------------------------------------------------------------ instruments
    def fetch_catalog(self) -> list[CatalogEntry]:
        """Instruments the broker offers (network call). Default: nothing beyond the built-in list."""
        return builtin_catalog()

    def refresh_catalog(self) -> list[CatalogEntry]:
        entries = self.fetch_catalog()
        if entries:
            self._set_catalog(entries)
            if self.db is not None:
                self.db.save_catalog(self.id, [self._entry_to_store(e) for e in entries])
        return list(self._catalog.values())

    def _set_catalog(self, entries: list[CatalogEntry]) -> None:
        # several broker symbols may canonicalize to the same market (BTC-USD and BTC-USDC): keep the first
        self._raw = list(entries)
        cat: dict[str, CatalogEntry] = {}
        for e in entries:
            if e.canonical not in cat:
                cat[e.canonical] = e
            register(InstrumentSpec(**{**e.spec.__dict__, "symbol": e.canonical, "broker_symbol": ""}))
        for canon, sym in self.symbol_overrides.items():  # user's manual mapping wins
            hit = next((e for e in entries if e.broker_symbol == sym), None)
            if hit is not None:
                cat[canon] = CatalogEntry(canon, sym, hit.asset_class, hit.spec, hit.description, hit.tradable, hit.note)
        self._catalog = cat
        self._by_symbol = {e.broker_symbol: c for c, e in cat.items()}

    @staticmethod
    def _entry_to_store(e: CatalogEntry) -> dict:
        return {"canonical": e.canonical, "symbol": e.broker_symbol, "asset_class": e.asset_class, "spec": e.spec.to_dict(),
                "description": e.description, "tradable": e.tradable, "note": e.note, "v": CATALOG_VERSION}

    def _load_catalog_dicts(self, rows: list[dict]) -> None:
        entries = []
        for r in rows:
            sp = dict(r["spec"])
            sp["demo_spread_points"] = tuple(sp.get("demo_spread_points") or (10, 20))
            try:
                entries.append(CatalogEntry(r["canonical"], r["symbol"], r["asset_class"], InstrumentSpec(**sp),
                                            r.get("description", ""), r.get("tradable", True), r.get("note", "")))
            except TypeError:
                continue
        self._set_catalog(entries)

    def catalog(self) -> list[CatalogEntry]:
        return list(self._catalog.values())

    def entry(self, instrument: str) -> Optional[CatalogEntry]:
        return self._catalog.get(instrument)

    def supports(self, instrument: str) -> bool:
        e = self._catalog.get(instrument)
        return bool(e and e.tradable)

    def symbol(self, instrument: str) -> str:
        e = self._catalog.get(instrument)
        return e.broker_symbol if e else self.symbol_overrides.get(instrument, instrument)

    def instrument_for(self, symbol: str) -> str:
        return self._by_symbol.get(symbol) or canonicalize(symbol)

    def spec(self, instrument: str) -> InstrumentSpec:
        e = self._catalog.get(instrument)
        if e is not None:
            return e.spec
        return SPECS[instrument]

    def set_symbol_map(self, mapping: dict[str, str]) -> None:
        self.symbol_overrides.update({k: v for k, v in mapping.items() if v})
        self.config["symbol_map"] = dict(self.symbol_overrides)
        if self._raw:
            self._set_catalog(self._raw)

    # ------------------------------------------------------------------ market data
    @property
    def available(self) -> bool:
        return self.connected

    def price(self, instrument: str) -> Optional[float]:
        """Mid price, cached for 2 s (equity and P/L ask for it often; brokers rate-limit)."""
        cache = self.__dict__.setdefault("_price_cache", {})
        hit = cache.get(instrument)
        if hit and time.time() - hit[0] < 2.0:
            return hit[1]
        px: Optional[float] = None
        try:
            snap = self.snapshot(instrument) or {}
            bid, ask = snap.get("bid"), snap.get("ask")
            if bid and ask:
                px = (float(bid) + float(ask)) / 2
            else:
                bars = self.candles(instrument, "M1", 2)
                px = float(bars[-1]["close"]) if bars else None
        except Exception:  # noqa: BLE001 - a price is best effort
            px = None
        if px is not None:
            cache[instrument] = (time.time(), px)
        return px if px is not None else (hit[1] if hit else None)

    # ------------------------------------------------------------------ trading primitives
    @abstractmethod
    def place_order(self, req: OrderRequest) -> OrderResult: ...

    @abstractmethod
    def modify_stops(self, position_id: str, sl: float, tp: float, reason: str = "") -> OrderResult: ...

    @abstractmethod
    def close_position(self, position_id: str, volume: Optional[float] = None, reason: str = "Close") -> OrderResult: ...

    @abstractmethod
    def positions(self) -> list[dict]: ...

    def closed_trades(self, days: int = 7) -> list[dict]:
        """Journal records for QuantPilot positions that closed (generic: from metadata + last price)."""
        return self._reconcile_closed()

    def close_all_ours(self, reason: str = "Kill switch") -> list[OrderResult]:
        return [self.close_position(p["id"], None, reason) for p in self.positions() if p["ours"]]

    # ------------------------------------------------------------------ generic management (exchanges)
    def meta(self) -> dict[str, dict]:
        return self.db.positions_meta(self.id) if self.db is not None else {}

    def save_meta(self, position_id: str, data: dict) -> None:
        self.db.save_position_meta(self.id, position_id, data)

    def manage(self) -> list[dict]:
        """Break-even at 1R, 50% partial at TP1 (when the size can be split), trailing stop after TP1."""
        events: list[dict] = []
        if not self.connected:
            return events
        metas = self.meta()
        for p in self.positions():
            m = metas.get(p["id"])
            if not m or not p["ours"]:
                continue
            long_ = m["direction"] == "LONG"
            r = abs(float(m["entry"]) - float(m["initial_sl"]))
            if r <= 0:
                continue
            px = float(p["price_current"] or 0.0)
            if px <= 0:
                continue
            gain = (px - m["entry"]) if long_ else (m["entry"] - px)
            changed = False
            if not m.get("be") and gain >= r:
                if self.modify_stops(p["id"], float(m["entry"]), float(m["tp2"]), "Break-even at 1R").ok:
                    m["be"], changed = True, True
                    events.append({"type": "be", "position_id": p["id"]})
            hit_tp1 = (px >= m["tp1"]) if long_ else (px <= m["tp1"])
            if not m.get("tp1_hit") and hit_tp1:
                spec = self.spec(p["instrument"])
                half = floor_step(p["volume"] / 2, spec.volume_step)
                if self.caps.partial_close and half >= spec.volume_min and p["volume"] - half >= spec.volume_min - 1e-9:
                    res = self.close_position(p["id"], half, "Partial 50% at TP1")
                    events.append({"type": "tp1", "position_id": p["id"], "ok": res.ok})
                else:
                    if not m.get("be") and self.modify_stops(p["id"], float(m["entry"]), float(m["tp2"]), "Break-even at TP1").ok:
                        m["be"] = True
                    events.append({"type": "tp1_nosplit", "position_id": p["id"], "ok": True})
                m["tp1_hit"], changed = True, True
            if m.get("tp1_hit"):
                trail = px - r if long_ else px + r
                cur = float(p["stop_loss"] or 0.0)
                better = (trail > cur) if long_ else (trail < cur or cur == 0)
                if better and abs(trail - cur) > r * 0.1:
                    if self.modify_stops(p["id"], trail, float(m["tp2"]), "Trailing stop").ok:
                        m["sl"], changed = trail, True
            if changed:
                self.save_meta(p["id"], m)
        return events

    def _reconcile_closed(self) -> list[dict]:
        """Metadata of positions no longer open at the broker -> trade records (exit estimated from the last price
        when the adapter cannot fetch exact fills)."""
        out = []
        open_ids = {p["id"] for p in self.positions()}
        for pid, m in self.meta().items():
            if pid in open_ids or time.time() - float(m.get("opened_ts", 0)) < 5:
                continue
            exit_px, pnl, reason = self.realized(pid, m)
            out.append({"id": f"{self.kind}-{self.id}-{pid}", "signal_id": m.get("signal_id", ""), "instrument": m["instrument"],
                        "direction": m["direction"], "venue": self.kind, "ticket": None,
                        "initial_volume": float(m.get("initial_volume", 0.0)), "entry_price": float(m["entry"]),
                        "exit_price": exit_px, "realized_pnl": round(pnl, 2), "opened_at": float(m.get("opened_ts", time.time())),
                        "closed_at": time.time(), "close_reason": reason, "account_id": self.id,
                        "deployment_id": m.get("deployment_id"), "strategy": m.get("strategy"), "_position_id": pid})
        return out

    def realized(self, position_id: str, m: dict) -> tuple[float, float, str]:
        """(exit price, realized P/L in account currency, reason). Override with exact fills where available."""
        px = self.price(m["instrument"]) or float(m["entry"])
        spec = self.spec(m["instrument"])
        sign = 1 if m["direction"] == "LONG" else -1
        pnl = (px - float(m["entry"])) * sign * float(m.get("initial_volume", 0.0)) * spec.contract_size
        sl = float(m.get("sl", m.get("initial_sl", 0.0)))
        reason = "Stop loss" if abs(px - sl) < abs(px - float(m["tp2"])) else "Take profit"
        return px, pnl, f"{reason} (estimated)"

    # ------------------------------------------------------------------ helpers
    def issue(self, code: str, message: str, fix: str, blocking: bool = True) -> dict:
        return {"code": code, "message": message, "fix": fix, "blocking": blocking}

    def info(self) -> dict:
        return {"id": self.id, "kind": self.kind, "label": self.label, "caps": self.caps.to_dict(),
                "environment": self.environment(), "connected": self.connected}


def catalog_entry_from(symbol: str, *, base: str = "", quote: str = "", hint: str = "", description: str = "",
                       digits: int, point: float, contract_size: float, volume_min: float, volume_step: float,
                       volume_max: float, note: str = "", tradable: bool = True) -> CatalogEntry:
    """Build a catalog entry for a broker symbol, inheriting pip size / sessions from the built-in spec when known."""
    canon = canonicalize(symbol, base, quote)
    known = get_spec(canon)
    ac = classify(canon, hint)
    spec = InstrumentSpec(canon, known.pip_size if known else point * 10, point, contract_size, volume_min, volume_step,
                          volume_max, digits, known.sessions_matter if known else ac == "metal", ac,
                          base or (known.base if known else ""), "USD" if (quote or "USD").upper() in {"USDT", "USDC"} else (quote or "USD"),
                          description or (known.description if known else symbol), symbol)
    return CatalogEntry(canon, symbol, ac, spec, description or spec.description, tradable, note)


__all__ = ["BrokerAdapter", "MarketData", "DemoData", "Capabilities", "OrderRequest", "OrderResult", "position_dict",
           "catalog_entry_from", "REAL_MONEY_ENVS", "TF_SECONDS", "round_step", "floor_step", "field"]
