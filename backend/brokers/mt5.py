"""MetaTrader 5 account adapter over the existing, tested ``MT5Bridge``.

The MetaTrader5 Python package attaches to ONE terminal per process, so only one MT5 account can be enabled at a
time (the account store enforces it). Order flow, stops validation, filling modes, idempotency, break-even /
partial / trailing management and deal-history journaling stay in the bridge.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Optional

from ..core.instruments import CatalogEntry
from ..core.mt5_client import MT5Bridge
from .base import BrokerAdapter, Capabilities, OrderRequest, OrderResult, catalog_entry_from, position_dict

log = logging.getLogger("quantpilot.mt5")

ENV = {"DEMO": "demo", "CONTEST": "contest", "REAL": "live"}


class MT5Adapter(BrokerAdapter):
    kind = "mt5"

    def __init__(self, account: dict, secrets: dict, db: Any, emit: Optional[Callable[[str, dict], None]] = None, *,
                 bridge: MT5Bridge, fallback_password: str = "") -> None:
        self.bridge = bridge
        super().__init__(account, secrets, db, emit)
        # the bridge's persisted XAUUSD/BTCUSD mapping (Settings > symbol mapping) keeps working
        for k, v in bridge.symbol_map.items():
            self.symbol_overrides.setdefault(k, v)
        self.fallback_password = fallback_password
        self._catalog_ts = 0.0

    @property
    def caps(self) -> Capabilities:  # type: ignore[override]
        netting = (self.bridge.last_health.get("account") or {}).get("margin_mode", 2) in (0, 1)
        return Capabilities(can_short=True, native_sl_tp=True, partial_close=True,
                            position_mode="netting" if netting else "hedging", has_testnet=True, products="CFD")

    # ------------------------------------------------------------------ connection
    def apply_credentials(self) -> None:
        login = int(self.config.get("login") or 0)
        password = self.secrets.get("password") or self.fallback_password
        server = str(self.config.get("server") or "")
        if login and password and server:
            self.bridge.set_credentials(login, password, server, str(self.config.get("path") or ""))

    def connect(self) -> bool:
        if not self.bridge.available:
            self.connected = False
            return False
        self.apply_credentials()
        ok = self.bridge.connect()
        self.connected = self.bridge.connected
        if ok and (not self._catalog or time.time() - self._catalog_ts > 6 * 3600):
            try:
                self.refresh_catalog()
            except Exception:  # noqa: BLE001 - the catalog is a convenience; trading works with mapped symbols
                log.exception("MT5 catalog refresh failed")
        return ok

    def disconnect(self) -> None:
        self.bridge.shutdown()
        self.connected = False

    @property
    def available(self) -> bool:  # type: ignore[override]
        return self.bridge.available and self.bridge.connected

    def health(self) -> dict:
        h = self.bridge.health()
        self.connected = self.bridge.connected
        acc = h.get("account")
        if acc:
            acc["environment"] = ENV.get(acc.get("trade_mode"), "live")
        for i in h.get("issues", []):
            i.setdefault("blocking", i["code"] in ("algo", "account_trade", "terminal", "account_mismatch", "server", "unavailable", "account"))
        self.last_health = h
        return h

    def environment(self) -> Optional[str]:
        return ENV.get(self.bridge.account_mode() or "", None) if self.bridge.account_mode() else None

    def is_ready(self) -> bool:
        return self.bridge.is_ready()

    # ------------------------------------------------------------------ instruments
    def fetch_catalog(self) -> list[CatalogEntry]:
        out: list[CatalogEntry] = []
        for s in self.bridge.all_symbols():
            name = getattr(s, "name", "")
            if not name:
                continue
            try:
                e = catalog_entry_from(name, base=getattr(s, "currency_base", "") or "", quote=getattr(s, "currency_profit", "") or "",
                                       hint=getattr(s, "path", "") or "", description=getattr(s, "description", "") or name,
                                       digits=int(getattr(s, "digits", 2)), point=float(getattr(s, "point", 0.01) or 0.01),
                                       contract_size=float(getattr(s, "trade_contract_size", 1.0) or 1.0),
                                       volume_min=float(getattr(s, "volume_min", 0.01) or 0.01),
                                       volume_step=float(getattr(s, "volume_step", 0.01) or 0.01),
                                       volume_max=float(getattr(s, "volume_max", 100.0) or 100.0),
                                       tradable=int(getattr(s, "trade_mode", 4) or 0) != 0)
            except Exception:  # noqa: BLE001
                continue
            out.append(e)
        out.sort(key=lambda e: (e.canonical, len(e.broker_symbol), e.broker_symbol))  # canonical names first
        self._catalog_ts = time.time()
        return out

    def symbol(self, instrument: str) -> str:
        if instrument in self.symbol_overrides:
            return self.symbol_overrides[instrument]
        return super().symbol(instrument)

    def supports(self, instrument: str) -> bool:
        if not self._catalog:  # catalog not fetched yet: fall back to the bridge's symbol check
            return bool((self.bridge.last_health.get("symbols") or {}).get(instrument))
        return super().supports(instrument) or instrument in self.symbol_overrides

    def _ensure(self, instrument: str) -> None:
        self.bridge.watch(instrument, self.symbol(instrument))

    def set_symbol_map(self, mapping: dict[str, str]) -> None:
        super().set_symbol_map(mapping)
        self.bridge.set_symbol_map(mapping)

    # ------------------------------------------------------------------ data
    def candles(self, instrument: str, timeframe: str, n: int) -> list[dict]:
        if not self.bridge.connected:
            return []
        self._ensure(instrument)
        return self.bridge.rates(instrument, timeframe, n)

    def snapshot(self, instrument: str) -> Optional[dict]:
        if not self.bridge.connected:
            return None
        self._ensure(instrument)
        return self.bridge.symbol_snapshot(instrument)

    # ------------------------------------------------------------------ trading
    def place_order(self, req: OrderRequest) -> OrderResult:
        self._ensure(req.instrument)
        meta = {**(req.extra_meta or {}), "deployment_id": req.deployment_id, "strategy": req.strategy, "account_id": self.id}
        r = self.bridge.place_order(signal_id=req.signal_id, instrument=req.instrument, direction=req.direction,
                                    volume=req.volume, sl=req.sl, tp1=req.tp1, tp2=req.tp2, cooldown_s=req.cooldown_s,
                                    extra_meta=meta, cooldown_key=f"{req.deployment_id}:{req.instrument}",
                                    comment=req.comment, magic=req.magic)
        return OrderResult(r.ok, r.message, position_id=str(r.ticket) if r.ticket else None, price=r.price, volume=r.volume,
                           symbol=r.symbol, duplicate=r.duplicate, retcode=r.retcode, ticket=r.ticket)

    def modify_stops(self, position_id: str, sl: float, tp: float, reason: str = "") -> OrderResult:
        r = self.bridge.modify_sl(int(position_id), sl, tp, reason or "Modify")
        return OrderResult(r.ok, r.message, position_id=position_id, retcode=r.retcode, ticket=r.ticket)

    def close_position(self, position_id: str, volume: Optional[float] = None, reason: str = "Close") -> OrderResult:
        r = self.bridge.close_position(int(position_id), volume, reason)
        return OrderResult(r.ok, r.message, position_id=position_id, price=r.price, volume=r.volume, symbol=r.symbol,
                           retcode=r.retcode, ticket=r.ticket)

    def positions(self, snap: Optional[dict] = None) -> list[dict]:
        snap = snap if snap is not None else (self.bridge.sync() if self.bridge.connected else {"positions": []})
        out = []
        for p in snap.get("positions", []):
            meta = self.bridge.meta.get(str(p["ticket"])) or {}
            out.append(position_dict(id=str(p["ticket"]), instrument=meta.get("instrument") or self.instrument_for(p["symbol"]),
                                     symbol=p["symbol"], direction="LONG" if p["type"] == "BUY" else "SHORT",
                                     volume=p["volume"], entry_price=p["price_open"], price_current=p["price_current"],
                                     sl=p["sl"], tp=p["tp"], profit=p["profit"], ours=bool(p.get("quantpilot")),
                                     opened_at=p["time"], meta=meta, account_id=self.id, venue="mt5")
                       | {"ticket": p["ticket"], "comment": p.get("comment", ""), "magic": p.get("magic")})
        return out

    def manage(self) -> list[dict]:
        return self.bridge.manage_positions()

    def closed_trades(self, days: int = 7) -> list[dict]:
        out = []
        for t in self.bridge.closed_trades(days):
            meta = self.bridge.meta.get(str(t["ticket"])) or {}
            t.update({"account_id": self.id, "deployment_id": meta.get("deployment_id"), "strategy": meta.get("strategy")})
            out.append(t)
        return out

    def close_all_ours(self, reason: str = "Kill switch", only: Optional[Callable[[dict], bool]] = None) -> list[OrderResult]:
        out = []
        for p in self.positions():
            if p["ours"] and (only is None or only(p)):
                out.append(self.close_position(p["id"], None, reason))
        return out
