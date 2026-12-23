"""Executioner: sends Guardian-approved orders to the deployment's account through the engine's order router."""
from __future__ import annotations

from ..brokers.base import OrderRequest
from ..core.models import AgentResult, AgentStatus
from .base import Agent, CycleContext


class ExecutionerAgent(Agent):
    name = "Executioner"
    role = "Execution"

    def _run(self, ctx: CycleContext) -> AgentResult:
        svc = ctx.services
        rt = ctx.account
        # Hard gate: nothing executes without Guardian approval, regardless of Analyst output.
        if not ctx.approved or ctx.setup is None or ctx.decision is None:
            ctx.halted = True
            return AgentResult(agent=self.name, status=AgentStatus.SKIP, summary="Not approved by Guardian: nothing sent.")
        setup, plan = ctx.setup, ctx.decision.trade_plan
        meta, cooldown = ctx.plugin.order_meta(ctx.params)
        default_comment = f"QP_{ctx.plugin.label}"
        comment = str(ctx.params.get("order_comment") or default_comment).strip() or default_comment
        raw_magic = ctx.params.get("magic_number")
        magic = int(raw_magic) if raw_magic not in (None, "") else None
        req = OrderRequest(signal_id=setup.signal_id, deployment_id=(ctx.deployment or {}).get("id", ""), strategy=ctx.strategy,
                           instrument=ctx.instrument, direction=setup.direction, volume=ctx.volume, sl=plan.stop_loss,
                           tp1=plan.take_profit_1, tp2=plan.take_profit_2, entry=plan.entry_price, cooldown_s=cooldown,
                           extra_meta=meta, ts=setup.confirm_time, comment=comment, magic=magic)
        res = svc.route_order(rt, req)
        ctx.execution = {"venue": rt.kind, "account_id": rt.id, "account_label": rt.label, **res.to_dict()}
        if not res.ok:
            ctx.outcome = "vetoed" if res.duplicate else "error"
            return AgentResult(agent=self.name, status=AgentStatus.SKIP if res.duplicate else AgentStatus.ERROR,
                               summary=f"{rt.label}: {res.message}", data=ctx.execution)
        ctx.outcome = "taken"
        svc.on_trade_placed(ctx, res)
        where = "Paper" if rt.kind == "paper" else rt.label
        return AgentResult(agent=self.name, status=AgentStatus.OK, confidence=1.0,
                           summary=f"{where} {setup.direction} {res.volume} {res.symbol or ctx.instrument} @ {res.price} · "
                                   f"SL {plan.stop_loss} · TP1 {plan.take_profit_1} · TP2 {plan.take_profit_2}",
                           data=ctx.execution)
