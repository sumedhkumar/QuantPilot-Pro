"""Risk Guardian (AEGIS): hard-coded vetoes and automatic lot sizing, per account. Its veto is final."""
from __future__ import annotations

import time
from datetime import datetime, timezone

from ..core.instruments import spec_with
from ..core.models import AgentResult, AgentStatus
from ..core.risk import Check, evaluate, evaluate_scalper, normalize_volume
from .base import Agent, CycleContext

DEMO_ENVS = ("paper", "demo", "testnet")
ACCOUNT_MODE = {"paper": None, "demo": "DEMO", "testnet": "DEMO", "contest": "CONTEST", "live": "REAL"}


class GuardianAgent(Agent):
    name = "Guardian"
    role = "AEGIS Risk"

    def _run(self, ctx: CycleContext) -> AgentResult:
        svc = ctx.services
        rt = ctx.account
        setup, decision = ctx.setup, ctx.decision
        assert setup is not None and decision is not None
        plan = decision.trade_plan
        hour = datetime.fromtimestamp(setup.confirm_time, tz=timezone.utc).hour
        spec = rt.adapter.spec(ctx.instrument)
        live_price = bar_age = None
        if ctx.live:
            snap = ctx.data.snapshot(ctx.instrument) or ctx.snapshot  # fresh quote right before deciding
            if snap:
                upd = {k: float(snap[k]) for k in ("volume_min", "volume_step", "volume_max", "contract_size") if snap.get(k)}
                if upd:
                    spec = spec_with(spec, **upd)
                ctx.tick_value, ctx.tick_size = svc.sizing_ticks(rt, ctx.instrument, snap)
                live_price = snap.get("ask") if setup.direction == "LONG" else snap.get("bid")
            bar_age = time.time() - (setup.confirm_time + ctx.bar_seconds)  # bar times are open times (UTC)
        gs = rt.guardian
        gs.kill_switch = svc.kill_engaged  # one global, persisted kill switch
        positions = rt.positions(fresh=rt.kind != "paper")
        open_trades = len([p for p in positions if p.get("ours")])
        extra = svc.account_checks(ctx, positions)
        strat = ctx.plugin
        lot_mode = str(ctx.params.get("lot_mode", "dynamic")).lower()
        fixed_lot = float(ctx.params.get("fixed_lot", 0.01)) if lot_mode == "fixed" else None
        if strat.fixed_lot_test:  # the random test scalper's own (demo-only, minimum-lot) gate
            return self._run_test(ctx, spec, bar_age, open_trades, extra, fixed_lot=fixed_lot)
        checks, vol, risk_amt = evaluate(
            svc.rules, gs,
            instrument=ctx.instrument, direction=setup.direction, entry=plan.entry_price, stop=plan.stop_loss,
            tp1=plan.take_profit_1, confidence=decision.confidence_score, session=setup.session,
            spread_points=ctx.spread_points, equity=ctx.equity, open_trades=open_trades,
            signal_id=setup.signal_id, level_key=f"{ctx.instrument}:{setup.level.name}", candle_hour_utc=hour,
            analyst_bias=decision.bias, spec=spec, tick_value=ctx.tick_value, tick_size=ctx.tick_size,
            now=rt.clock(), live_price=live_price or None, bar_age_s=bar_age, fixed_lot=fixed_lot,
        )
        checks += extra
        if strat.demo_only:  # an extra gate on top of every AEGIS check, never instead of one
            env = rt.environment()
            ok = env in DEMO_ENVS
            checks.append(Check("Demo account only", ok, f"{env} account" if ok else
                                f"{env or 'unknown'} account: {strat.label} is limited to paper, demo and testnet accounts"))
        ctx.checks = [c.__dict__ for c in checks]
        ctx.volume, ctx.risk_amount = vol, risk_amt
        failed = [c for c in checks if not c.passed]
        gs.processed_ids.add(setup.signal_id)
        if failed:
            svc.save_guardian(rt)
            ctx.halted = True
            ctx.outcome = "vetoed"
            reasons = "; ".join(f"{c.name}: {c.detail}" for c in failed)
            return AgentResult(agent=self.name, status=AgentStatus.VETO, confidence=0.0,
                               summary=f"VETO: {reasons}", data={"checks": ctx.checks, "volume": vol})
        ctx.approved = True
        gs.recent_signals[f"{ctx.instrument}:{setup.level.name}"] = rt.clock()
        svc.save_guardian(rt)
        return AgentResult(agent=self.name, status=AgentStatus.OK, confidence=1.0,
                           summary=f"APPROVED: all {len(checks)} checks passed. {vol} lots, risking ${risk_amt:,.2f} on {rt.label}.",
                           data={"checks": ctx.checks, "volume": vol, "risk_amount": risk_amt})

    def _run_test(self, ctx: CycleContext, spec, bar_age, open_trades: int, extra: list[Check], fixed_lot: float | None = None) -> AgentResult:
        """Random TEST scalper: fixed tiny lot, demo accounts only, one trade per symbol."""
        svc = ctx.services
        rt = ctx.account
        setup = ctx.setup
        assert setup is not None
        wanted = fixed_lot if (fixed_lot is not None and fixed_lot > 0) else (float(ctx.params.get("lots", 0.0)) or spec.volume_min)
        wanted = min(wanted, 1.0)  # a fixed lot must not lift the test scalper above its own 1.0-lot cap
        vol = normalize_volume(max(wanted, spec.volume_min), spec.volume_min, spec.volume_step, spec.volume_max)
        env = rt.environment()
        account_mode = ACCOUNT_MODE.get(env or "", (env or "UNKNOWN").upper())
        checks = evaluate_scalper(
            svc.rules, rt.guardian, instrument=ctx.instrument, spread_points=ctx.spread_points, equity=ctx.equity,
            open_trades=open_trades, symbol_has_open_test_trade=svc.has_open_test_trade(rt, ctx.instrument),
            account_mode=account_mode, bar_age_s=bar_age, bar_seconds=ctx.bar_seconds, volume=vol,
            price=setup.entry_price)
        checks += extra
        risk_per_lot = abs(setup.entry_price - setup.stop_loss) * spec.contract_size
        risk_amt = round(vol * risk_per_lot, 2)
        ctx.checks = [c.__dict__ for c in checks]
        ctx.volume, ctx.risk_amount = vol, risk_amt
        failed = [c for c in checks if not c.passed]
        if failed:
            ctx.halted = True
            ctx.outcome = "vetoed"
            return AgentResult(agent=self.name, status=AgentStatus.VETO, confidence=0.0,
                               summary="VETO (test): " + "; ".join(f"{c.name}: {c.detail}" for c in failed),
                               data={"checks": ctx.checks, "volume": vol})
        ctx.approved = True
        return AgentResult(agent=self.name, status=AgentStatus.OK, confidence=1.0,
                           summary=f"APPROVED (test): {vol} lots, about ${risk_amt:,.2f} at the stop.",
                           data={"checks": ctx.checks, "volume": vol, "risk_amount": risk_amt})
