"""AEGIS risk rules: hard-coded vetoes and position sizing.

Nothing reaches execution unless every check here passes. The Analyst (LLM) can
only lower confidence or reject; it can never bypass these rules.
"""
from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field
from typing import Optional

from .indicators import SPECS, InstrumentSpec
from .instruments import get_spec

# Spread limits for instruments without their own setting, by asset class. Forex / metals in canonical points;
# crypto and other classes as a fraction of price (e.g. 0.0005 = 0.05%). XAUUSD / BTCUSD keep their own fields.
SPREAD_CLASS_DEFAULTS: dict[str, tuple[str, float]] = {
    "forex": ("points", 30.0), "metal": ("points", 50.0), "crypto": ("fraction", 0.0005),
    "index": ("fraction", 0.0005), "other": ("fraction", 0.0005),
}


@dataclass
class RiskRules:
    """Editable guardrails. Validation bounds are enforced in ``validate``."""

    risk_per_trade_pct: float = 1.0
    max_risk_per_trade_pct: float = 2.0
    daily_drawdown_kill_pct: float = 4.0
    max_open_trades: int = 2
    min_rr: float = 2.0
    min_confidence: int = 7
    spread_limit_xau_points: float = 35.0
    spread_limit_btc_points: float = 3000.0
    session_filter: bool = True
    allowed_sessions_xau: list[str] = field(default_factory=lambda: ["LONDON", "NEW_YORK"])
    cooldown_minutes: int = 30
    news_filter: bool = True
    news_hours_utc: list[int] = field(default_factory=list)
    max_entry_drift_r: float = 0.3  # live price may be at most this many R away from the planned entry
    max_bar_age_s: int = 360  # live data: the confirmation bar must have closed within this many seconds
    spread_limits: dict[str, float] = field(default_factory=dict)  # per-instrument overrides, in canonical points

    def spread_limit_for(self, instrument: str, price: float = 0.0, spec: Optional[InstrumentSpec] = None) -> float:
        """Maximum spread (canonical points) AEGIS accepts for ``instrument``."""
        if instrument in self.spread_limits:
            return float(self.spread_limits[instrument])
        if instrument == "XAUUSD":
            return float(self.spread_limit_xau_points)
        if instrument == "BTCUSD":
            return float(self.spread_limit_btc_points)
        spec = spec or get_spec(instrument)
        kind, val = SPREAD_CLASS_DEFAULTS.get(spec.asset_class if spec else "other", ("fraction", 0.0005))
        if kind == "points":
            return val
        point = spec.point if spec else 0.01
        return max(1.0, round(abs(price) * val / point, 1)) if price else float("inf")

    def to_dict(self) -> dict:
        return asdict(self)

    def validate(self, values: dict) -> list[str]:
        """Return a list of human-readable validation errors for proposed new values."""
        errs: list[str] = []
        merged = {**self.to_dict(), **values}
        if not 0.1 <= float(merged["risk_per_trade_pct"]) <= 2.0:
            errs.append("Risk per trade must be between 0.1% and 2%.")
        if float(merged["risk_per_trade_pct"]) > float(merged["max_risk_per_trade_pct"]):
            errs.append("Risk per trade cannot exceed the max risk per trade.")
        if not 0.5 <= float(merged["max_risk_per_trade_pct"]) <= 2.0:
            errs.append("Max risk per trade is capped at 2%.")
        if not 1.0 <= float(merged["daily_drawdown_kill_pct"]) <= 10.0:
            errs.append("Daily drawdown kill must be between 1% and 10%.")
        if not 1 <= int(merged["max_open_trades"]) <= 10:
            errs.append("Max open trades must be between 1 and 10.")
        if float(merged["min_rr"]) < 1.0:
            errs.append("Minimum RR cannot be below 1:1.")
        if not 1 <= int(merged["min_confidence"]) <= 10:
            errs.append("Minimum confidence must be between 1 and 10.")
        if float(merged["spread_limit_xau_points"]) <= 0 or float(merged["spread_limit_btc_points"]) <= 0:
            errs.append("Spread limits must be positive.")
        if int(merged["cooldown_minutes"]) < 0:
            errs.append("Cooldown cannot be negative.")
        if not 0.05 <= float(merged["max_entry_drift_r"]) <= 1.0:
            errs.append("Max entry drift must be between 0.05R and 1R.")
        if not 60 <= int(merged["max_bar_age_s"]) <= 3600:
            errs.append("Max bar age must be between 60 and 3600 seconds.")
        for sym, v in (merged.get("spread_limits") or {}).items():
            try:
                if float(v) <= 0:
                    errs.append(f"Spread limit for {sym} must be positive.")
            except (TypeError, ValueError):
                errs.append(f"Spread limit for {sym} must be a number.")
        return errs

    def update(self, values: dict) -> list[str]:
        errs = self.validate(values)
        if errs:
            return errs
        for k, v in values.items():
            if hasattr(self, k):
                cur = getattr(self, k)
                setattr(self, k, v if isinstance(cur, (list, dict)) else type(cur)(v))
        return []


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


def normalize_volume(raw: float, vmin: float, vstep: float, vmax: float) -> float:
    """Floor a volume to the broker's step and clamp to [min, max]. Returns 0 if below min."""
    if raw < vmin:
        return 0.0
    steps = math.floor((raw - vmin) / vstep + 1e-9)
    vol = vmin + steps * vstep
    vol = min(vol, vmax)
    decimals = max(0, -int(math.floor(math.log10(vstep)))) if vstep < 1 else 0
    return round(vol, decimals)


def lot_size(
    equity: float,
    risk_pct: float,
    entry: float,
    stop: float,
    spec: InstrumentSpec,
    tick_value: Optional[float] = None,
    tick_size: Optional[float] = None,
) -> tuple[float, float]:
    """Volume that risks ``risk_pct`` of equity between entry and stop.

    Returns (normalized_volume, actual_risk_amount). Uses broker tick value when
    provided (MT5), otherwise the static contract size.
    """
    dist = abs(entry - stop)
    if dist <= 0 or equity <= 0:
        return 0.0, 0.0
    risk_amount = equity * risk_pct / 100.0
    if tick_value and tick_size:
        loss_per_lot = dist / tick_size * tick_value
    else:
        loss_per_lot = dist * spec.contract_size
    raw = risk_amount / loss_per_lot
    vol = normalize_volume(raw, spec.volume_min, spec.volume_step, spec.volume_max)
    return vol, round(vol * loss_per_lot, 2)


@dataclass
class GuardianState:
    """Mutable state the Guardian needs across cycles."""

    kill_switch: bool = False
    day_start_equity: float = 0.0
    day_key: str = ""
    recent_signals: dict[str, float] = field(default_factory=dict)  # signal_id / level key -> ts
    processed_ids: set[str] = field(default_factory=set)

    def to_dict(self, now: Optional[float] = None) -> dict:
        """Persisted form (the kill switch is stored globally, not here). Old cooldowns are pruned."""
        now = now or time.time()
        recent = {k: v for k, v in self.recent_signals.items() if now - v < 2 * 86400}
        return {"day_start_equity": self.day_start_equity, "day_key": self.day_key, "recent_signals": recent,
                "processed_ids": sorted(self.processed_ids)[-3000:]}

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "GuardianState":
        d = d or {}
        return cls(day_start_equity=float(d.get("day_start_equity", 0.0) or 0.0), day_key=str(d.get("day_key", "")),
                   recent_signals={k: float(v) for k, v in (d.get("recent_signals") or {}).items()},
                   processed_ids=set(d.get("processed_ids") or []))


def evaluate_scalper(
    rules: RiskRules,
    state: GuardianState,
    *,
    instrument: str,
    spread_points: float,
    equity: float,
    open_trades: int,
    symbol_has_open_test_trade: bool,
    account_mode: Optional[str],
    bar_age_s: Optional[float],
    bar_seconds: int,
    volume: float,
    price: float = 0.0,
) -> list[Check]:
    """Guardrails for the random TEST scalper. It is a demonstration, so it may only ever trade a DEMO account
    (or the paper engine), with a tiny fixed lot, one trade per symbol at a time."""
    checks = [Check("Kill switch", not state.kill_switch, "Kill switch engaged: no new orders." if state.kill_switch else "Off")]
    demo_ok = account_mode in (None, "DEMO")
    checks.append(Check("Demo account only", demo_ok, f"{account_mode or 'paper'} account" if demo_ok else
                        f"{account_mode} account: the random test strategy never trades real money"))
    limit = rules.spread_limit_for(instrument, price)
    checks.append(Check("Spread", spread_points <= limit, f"{spread_points:.0f} pts (limit {limit:.0f})"))
    dd = max(0.0, (state.day_start_equity - equity) / state.day_start_equity * 100) if state.day_start_equity > 0 else 0.0
    checks.append(Check("Daily drawdown", dd < rules.daily_drawdown_kill_pct, f"{dd:.2f}% today (kill at {rules.daily_drawdown_kill_pct}%)"))
    checks.append(Check("One test trade per symbol", not symbol_has_open_test_trade,
                        "A test trade on this symbol is still open" if symbol_has_open_test_trade else "None open"))
    checks.append(Check("Max open trades", open_trades < rules.max_open_trades, f"{open_trades} open (max {rules.max_open_trades})"))
    if bar_age_s is not None:
        max_age = bar_seconds + 45
        checks.append(Check("Fresh bar", bar_age_s <= max_age, f"Bar closed {bar_age_s:.0f}s ago (max {max_age}s)"))
    checks.append(Check("Position size", volume > 0, f"{volume} lots (fixed test size)" if volume > 0 else "No valid lot size"))
    return checks


def evaluate(
    rules: RiskRules,
    state: GuardianState,
    *,
    instrument: str,
    direction: str,
    entry: float,
    stop: float,
    tp1: float,
    confidence: int,
    session: str,
    spread_points: float,
    equity: float,
    open_trades: int,
    signal_id: str,
    level_key: str,
    candle_hour_utc: int,
    analyst_bias: str,
    spec: Optional[InstrumentSpec] = None,
    tick_value: Optional[float] = None,
    tick_size: Optional[float] = None,
    now: Optional[float] = None,
    live_price: Optional[float] = None,
    bar_age_s: Optional[float] = None,
    fixed_lot: Optional[float] = None,
) -> tuple[list[Check], float, float]:
    """Run every AEGIS check. Returns (checks, volume, risk_amount). Approved iff all checks pass.

    ``live_price`` (the price a market order would fill at: ask for LONG, bid for SHORT) and ``bar_age_s``
    (seconds since the confirmation bar closed) are passed on live data. They add the fresh-bar and
    price-drift checks, and the lot size is computed from the live price to the stop.
    When ``fixed_lot`` is set, that lot size (normalized to the broker step/limits) is used instead of
    dynamic risk-% sizing; the max risk per trade guardrail still applies.
    """
    now = now or time.time()
    spec = spec or SPECS[instrument]
    checks: list[Check] = []

    checks.append(Check("Kill switch", not state.kill_switch, "Kill switch engaged: no new orders." if state.kill_switch else "Off"))

    bias_ok = analyst_bias != "NO_TRADE"
    checks.append(Check("Analyst bias", bias_ok, "Analyst returned NO_TRADE." if not bias_ok else analyst_bias))

    limit = rules.spread_limit_for(instrument, entry, spec)
    checks.append(Check("Spread", spread_points <= limit, f"{spread_points:.0f} pts (limit {limit:.0f})"))

    dd = 0.0
    if state.day_start_equity > 0:
        dd = max(0.0, (state.day_start_equity - equity) / state.day_start_equity * 100)
    checks.append(Check("Daily drawdown", dd < rules.daily_drawdown_kill_pct, f"{dd:.2f}% today (kill at {rules.daily_drawdown_kill_pct}%)"))

    checks.append(Check("Max open trades", open_trades < rules.max_open_trades, f"{open_trades} open (max {rules.max_open_trades})"))

    risk = abs(entry - stop)
    rr = abs(tp1 - entry) / risk if risk > 0 else 0.0
    geom_ok = (direction == "LONG" and stop < entry < tp1) or (direction == "SHORT" and stop > entry > tp1)
    checks.append(Check("Risk:Reward", geom_ok and rr + 1e-9 >= rules.min_rr, f"1:{rr:.2f} (min 1:{rules.min_rr:g})" if geom_ok else "Invalid SL/TP geometry"))

    checks.append(Check("Confidence", confidence >= rules.min_confidence, f"{confidence}/10 (min {rules.min_confidence})"))

    if rules.session_filter and spec.sessions_matter:
        ok = session in rules.allowed_sessions_xau
        checks.append(Check("Session", ok, f"{session} ({'allowed' if ok else 'gold trades London/NY only'})"))
    else:
        checks.append(Check("Session", True, f"{session} (context only)"))

    news_hit = rules.news_filter and candle_hour_utc in rules.news_hours_utc
    checks.append(Check("News filter", not news_hit, "High-impact news hour" if news_hit else "Clear"))

    dup = signal_id in state.processed_ids
    last = state.recent_signals.get(level_key)
    cooling = last is not None and (now - last) < rules.cooldown_minutes * 60
    checks.append(Check("Duplicate / cooldown", not dup and not cooling, "Duplicate signal" if dup else ("Level on cooldown" if cooling else "Fresh signal")))

    if bar_age_s is not None:
        fresh = bar_age_s <= rules.max_bar_age_s
        checks.append(Check("Fresh bar", fresh, f"Signal bar closed {bar_age_s:.0f}s ago (max {rules.max_bar_age_s}s)"
                            if fresh else f"Signal is stale: bar closed {bar_age_s:.0f}s ago (max {rules.max_bar_age_s}s)"))

    size_entry = entry
    if live_price is not None and risk > 0:
        long_ = direction == "LONG"
        drift_r = ((live_price - entry) if long_ else (entry - live_price)) / risk  # >0 = price ran in our favour
        live_risk = (live_price - stop) if long_ else (stop - live_price)
        live_rr = (((tp1 - live_price) if long_ else (live_price - tp1)) / live_risk) if live_risk > 0 else 0.0
        # A fill slightly better than the signal close shrinks RR a little; tolerate it in proportion to
        # the allowed drift, but never let the real trade degrade further than that.
        live_min_rr = rules.min_rr * (1 - rules.max_entry_drift_r)
        if live_risk <= 0:
            ok, detail = False, f"Live price {live_price} is already beyond the stop {stop}"
        elif abs(drift_r) > rules.max_entry_drift_r:
            ok, detail = False, f"Live price {live_price} is {drift_r:+.2f}R from entry {entry} (max ±{rules.max_entry_drift_r:g}R)"
        elif live_rr + 1e-9 < live_min_rr:
            ok, detail = False, f"At live price {live_price} RR to TP1 falls to 1:{live_rr:.2f} (min 1:{live_min_rr:.2f})"
        else:
            ok, detail = True, f"Live {live_price} ({drift_r:+.2f}R from entry, RR 1:{live_rr:.2f})"
        checks.append(Check("Price drift", ok, detail))
        if live_risk > 0:
            size_entry = live_price

    if fixed_lot is not None and fixed_lot > 0:
        dist = abs(size_entry - stop)
        loss_per_lot = (dist / tick_size * tick_value) if (tick_value and tick_size) else (dist * spec.contract_size)
        vol = normalize_volume(float(fixed_lot), spec.volume_min, spec.volume_step, spec.volume_max)
        risk_amt = round(vol * loss_per_lot, 2) if vol > 0 and dist > 0 else 0.0
        checks.append(Check(
            "Position size",
            vol > 0,
            f"{vol} lots (fixed) risking ${risk_amt:,.2f}" if vol > 0 else f"Fixed lot {fixed_lot:g} is below broker minimum {spec.volume_min}",
        ))
        if vol > 0 and equity > 0 and risk_amt / equity * 100 > rules.max_risk_per_trade_pct + 1e-6:
            checks[-1] = Check("Position size", False, f"Fixed lot {vol} risks {risk_amt / equity * 100:.2f}% (> {rules.max_risk_per_trade_pct}%)")
    else:
        risk_pct = min(rules.risk_per_trade_pct, rules.max_risk_per_trade_pct)
        vol, risk_amt = lot_size(equity, risk_pct, size_entry, stop, spec, tick_value, tick_size)
        checks.append(Check("Position size", vol > 0, f"{vol} lots risking ${risk_amt:,.2f} ({risk_pct}%)" if vol > 0 else "Stop too wide for minimum lot at this risk"))
        if vol > 0 and equity > 0 and risk_amt / equity * 100 > rules.max_risk_per_trade_pct + 1e-6:
            checks[-1] = Check("Position size", False, f"Minimum lot risks {risk_amt / equity * 100:.2f}% (> {rules.max_risk_per_trade_pct}%)")

    return checks, vol, risk_amt
