"""Hunter: rule-based sweep + displacement detection with exact trade numbers (or the random TEST scalper)."""
from __future__ import annotations

from ..core.indicators import SPECS
from ..core.models import AgentResult, AgentStatus
from ..core.scalper import TEST, atr, random_setup
from ..core.strategy import detect_latest
from .base import Agent, CycleContext


class HunterAgent(Agent):
    name = "Hunter"
    role = "Sweep Detector"

    def _run(self, ctx: CycleContext) -> AgentResult:
        if ctx.strategy == TEST:
            return self._run_test(ctx)
        setups = detect_latest(ctx.frames["5M"], ctx.instrument, ctx.levels, ctx.services.params)
        ctx.setups = setups
        if not setups:
            ctx.halted = True
            return AgentResult(agent=self.name, status=AgentStatus.SKIP, summary="Scanning: no sweep + displacement on the last close.")
        best = max(setups, key=lambda s: (s.level.strength, s.displacement_ratio))
        ctx.setup = best
        unit = "pips" if best.extension_unit == "pips" else "%"
        return AgentResult(
            agent=self.name, status=AgentStatus.OK, confidence=min(1.0, best.displacement_ratio / 3),
            summary=(f"{best.direction} candidate: {best.level.name} {best.level.price:.2f} swept by "
                     f"{best.extension_depth:g}{unit}, displacement {best.displacement_ratio:.2f}x avg body."),
            data={"setup": best.model_dump(), "candidates": len(setups)},
        )

    def _run_test(self, ctx: CycleContext) -> AgentResult:
        svc = ctx.services
        if svc.has_open_test_trade(ctx.instrument):
            ctx.halted = True
            return AgentResult(agent=self.name, status=AgentStatus.SKIP,
                               summary="Test strategy: waiting for the open test trade on this symbol to close.")
        snap = ctx.snapshot or {}
        point = float(snap.get("point") or SPECS[ctx.instrument].point)
        spread = float(snap.get("spread_price") or ctx.spread_points * SPECS[ctx.instrument].point)
        # never closer than the broker's stops level, and comfortably outside the spread
        min_dist = max(float(snap.get("stops_level") or 0) * point * 1.5, spread * 2)
        df = ctx.frames["base"]
        setup = random_setup(df, ctx.instrument, svc.scalper, bid=snap.get("bid"), ask=snap.get("ask"), min_distance=min_dist)
        if setup is None:
            ctx.halted = True
            return AgentResult(agent=self.name, status=AgentStatus.SKIP, summary="Test strategy: not enough bars yet.")
        ctx.setup = setup
        a = atr(df, svc.scalper.atr_period)
        return AgentResult(
            agent=self.name, status=AgentStatus.OK, confidence=0.5,
            summary=(f"TEST {setup.direction} (coin flip) @ {setup.entry_price} · TP {setup.take_profit_1} · "
                     f"SL {setup.stop_loss} · ATR {a:.2f}"),
            data={"setup": setup.model_dump(), "atr": a, "strategy": TEST},
        )
