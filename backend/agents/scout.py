"""Scout: market data (5M/15M/4H/Daily), spread and account snapshot from MT5 or Demo."""
from __future__ import annotations

from ..core.indicators import SPECS, resample, to_frame
from ..core.models import AgentResult, AgentStatus
from .base import Agent, CycleContext

MT5_BARS = 3000  # ~10 trading days of 5M bars: enough for PDH/PDL, Asian range and 4H swings


class ScoutAgent(Agent):
    name = "Scout"
    role = "Data"

    def _run(self, ctx: CycleContext) -> AgentResult:
        svc = ctx.services
        source = svc.state.data_source
        if source == "mt5" and svc.mt5.connected:
            tf = "M1" if ctx.bar_seconds == 60 else "M5"
            candles = svc.mt5.rates(ctx.instrument, tf, 300 if tf == "M1" else MT5_BARS)
            snap = svc.mt5.symbol_snapshot(ctx.instrument) or {}
            ctx.live, ctx.snapshot = True, snap
            # Express the spread in the instrument's canonical points (XAU: $0.01, BTC: $0.01) so the
            # Guardian's limits mean the same thing on 2-, 3- or 5-digit brokers.
            spread_price = float(snap.get("spread_price") or 0.0)
            ctx.spread_points = spread_price / SPECS[ctx.instrument].point if spread_price else float(snap.get("spread_points", 0.0))
            ctx.tick_value, ctx.tick_size = snap.get("tick_value"), snap.get("tick_size")
            if snap.get("contract_size"):
                svc.contract_sizes[ctx.instrument] = float(snap["contract_size"])
        else:
            source = "demo"
            candles = svc.feed.candles(ctx.instrument, 2500)
            ctx.spread_points = svc.feed.spread_points(ctx.instrument)
        if len(candles) < (30 if ctx.bar_seconds == 60 else 100):
            ctx.halted = True
            return AgentResult(agent=self.name, status=AgentStatus.ERROR, summary=f"Not enough {ctx.instrument} data ({len(candles)} candles).")
        ctx.candles = candles
        df = to_frame(candles)
        if ctx.bar_seconds == 60:  # test scalper on 1-minute bars: no higher-timeframe context needed
            ctx.frames = {"base": df}
        else:
            ctx.frames = {"base": df, "5M": df, "15M": resample(df, "15min"), "4H": resample(df, "4h"), "D": resample(df, "1D")}
        ctx.equity = svc.equity()
        last = candles[-1]
        tf_label = "1M" if ctx.bar_seconds == 60 else "5M"
        return AgentResult(
            agent=self.name, status=AgentStatus.OK, confidence=1.0,
            summary=f"{ctx.instrument} {last['close']:.2f} · spread {ctx.spread_points:.0f} pts · {len(candles)} {tf_label} bars ({source})",
            data={"source": source, "last": last, "spread_points": ctx.spread_points, "equity": ctx.equity,
                  "bars": {k: len(v) for k, v in ctx.frames.items()}},
        )
