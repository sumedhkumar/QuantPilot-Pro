"""TEST strategy: a random 1-minute scalper for demonstrations (e.g. a tutorial video).

It has NO edge: on every closed 1-minute candle, for each symbol without an open test trade, it flips a
coin for BUY/SELL and places the smallest lot with a take-profit and a stop-loss a small distance away
(a multiple of the 1-minute ATR), so the broker books a small profit or a small loss within minutes. A
trade that has hit neither is closed after ``max_hold_s``. It exists to show the full order flow on an
MT5 chart quickly. It is refused on REAL accounts.
"""
from __future__ import annotations

import random
from dataclasses import asdict, dataclass
from typing import Optional

import pandas as pd

from .indicators import SPECS, session_for
from .models import AnalystDecision, LiquidityLevel, Setup, SweepDetails, TradePlan

STRATEGIES = {
    "liquidity_sweep": "Liquidity Sweep (real strategy, 5-minute)",
    "test_scalper": "Test: random 1-minute scalper (demo accounts only)",
}
TEST = "test_scalper"


@dataclass
class ScalperParams:
    """Settings of the random test scalper (editable from Settings)."""

    lots: float = 0.0  # 0 = broker minimum lot
    take_profit_atr: float = 1.0  # TP distance in 1-minute ATRs
    stop_loss_atr: float = 1.0  # SL distance in 1-minute ATRs
    max_hold_s: int = 180  # close the trade after this long if neither TP nor SL was hit
    atr_period: int = 14

    def to_dict(self) -> dict:
        return asdict(self)

    def update(self, values: dict) -> list[str]:
        errs = []
        merged = {**self.to_dict(), **values}
        if not 0 <= float(merged["lots"]) <= 1.0:
            errs.append("Test lots must be between 0 (broker minimum) and 1.0.")
        if not 0.2 <= float(merged["take_profit_atr"]) <= 10 or not 0.2 <= float(merged["stop_loss_atr"]) <= 10:
            errs.append("Test TP/SL must be between 0.2 and 10 ATRs.")
        if not 30 <= int(merged["max_hold_s"]) <= 3600:
            errs.append("Test max hold must be between 30 and 3600 seconds.")
        if errs:
            return errs
        for k, v in values.items():
            if hasattr(self, k):
                setattr(self, k, type(getattr(self, k))(v))
        return []


def atr(df: pd.DataFrame, period: int = 14) -> float:
    """Average true range of the last ``period`` closed bars."""
    h, lo, c = df["high"], df["low"], df["close"]
    tr = pd.concat([h - lo, (h - c.shift()).abs(), (lo - c.shift()).abs()], axis=1).max(axis=1)
    val = float(tr.tail(period).mean())
    return val if val > 0 else float((h - lo).tail(period).mean() or 0.0)


def random_setup(df: pd.DataFrame, instrument: str, params: ScalperParams, *, bid: Optional[float] = None,
                 ask: Optional[float] = None, min_distance: float = 0.0, rng: Optional[random.Random] = None) -> Optional[Setup]:
    """Coin-flip direction; TP/SL from the 1-minute ATR, never closer than ``min_distance`` (broker stops level + spread)."""
    if len(df) < params.atr_period + 2:
        return None
    rng = rng or random.Random()
    direction = rng.choice(["LONG", "SHORT"])
    last = df.iloc[-1]
    entry = float(ask if direction == "LONG" and ask else bid if direction == "SHORT" and bid else last["close"])
    a = atr(df, params.atr_period)
    sl_d = max(a * params.stop_loss_atr, min_distance)
    tp_d = max(a * params.take_profit_atr, min_distance)
    if sl_d <= 0 or tp_d <= 0:
        return None
    sign = 1 if direction == "LONG" else -1
    digits = SPECS[instrument].digits
    sl, tp = round(entry - sign * sl_d, digits), round(entry + sign * tp_d, digits)
    t = int(last["time"])
    return Setup(
        signal_id=f"TEST-{instrument}-{t}", instrument=instrument, direction=direction,  # type: ignore[arg-type]
        level=LiquidityLevel(name="RANDOM", price=round(entry, digits), side="low" if direction == "LONG" else "high"),
        sweep_time=t, confirm_time=t, sweep_extreme=round(entry, digits), extension_depth=0.0,
        extension_unit="pips" if instrument == "XAUUSD" else "pct", displacement_ratio=0.0, volume_spike=False,
        entry_price=round(entry, digits), stop_loss=sl, take_profit_1=tp, take_profit_2=tp,
        risk_reward_ratio=round(tp_d / sl_d, 2), session=session_for(t),
    )


def scalper_decision(setup: Setup) -> AnalystDecision:
    """The test strategy has no judgement to make: always 'take it', with an honest explanation."""
    return AnalystDecision(
        instrument=setup.instrument, bias="BULLISH_SWEEP_LONG" if setup.direction == "LONG" else "BEARISH_SWEEP_SHORT",
        confidence_score=10, htf_level_targeted="none (random test trade)",
        sweep_details=SweepDetails(extension_depth="n/a", displacement_quality="n/a"),
        trade_plan=TradePlan(entry_price=setup.entry_price, stop_loss=setup.stop_loss, take_profit_1=setup.take_profit_1,
                             take_profit_2=setup.take_profit_2, risk_reward_ratio=setup.risk_reward_ratio),
        reasoning=(f"TEST strategy: the direction ({setup.direction}) was chosen by a coin flip. "
                   "Take-profit and stop-loss sit about one 1-minute ATR away so the trade closes within minutes. "
                   "This has no edge and only demonstrates the order flow."),
        invalidation_conditions=["Stop-loss hit", "Max hold time reached"],
    )
