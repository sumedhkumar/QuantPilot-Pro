"""Analyst: an LLM (DeepSeek or Claude) reviews the Hunter's candidate and returns strict JSON (validated by Pydantic).

The AI judge may only refine or reject the candidate. It can never invent prices: the
entry and stop are pinned to the Hunter's numbers and targets are clamped to the
candidate's range. Without an API key a deterministic rule-based mock is used.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Optional

from pydantic import ValidationError

from ..core.llm import LLMClient, LLMRateLimit, LLMRefused, LLMTimeout, LLMUnavailable
from ..core.models import AgentResult, AgentStatus, AnalystDecision, Setup, SweepDetails, TradePlan
from ..strategies import get as get_strategy
from ..strategies.liquidity_sweep import mock_decision  # noqa: F401  (re-exported for callers and tests)
from .base import Agent, CycleContext

log = logging.getLogger("quantpilot.analyst")

SYSTEM_PROMPT = """You are the Analyst agent in QUANT PILOT, an educational rule-based trading desk.
A deterministic Hunter agent has detected a candidate trade for the strategy described below. Your job is to
judge its quality and either confirm (optionally refine) it or reject it with NO_TRADE.

Rules:
- You may only refine or reject. Never invent prices: entry_price and stop_loss must equal the candidate's.
  take_profit_1 / take_profit_2 may only be moved closer to entry, never beyond the candidate's TP2.
- bias must match the candidate direction (LONG -> BULLISH_SWEEP_LONG, SHORT -> BEARISH_SWEEP_SHORT) or be NO_TRADE.
- confidence_score is an integer 1-10. Use 7+ only for clean, textbook examples of the strategy in an appropriate session.
- reasoning: at most 3 sentences.
- Reply with ONE JSON object only, no markdown, matching exactly this schema:
{"instrument": str, "bias": "BULLISH_SWEEP_LONG"|"BEARISH_SWEEP_SHORT"|"NO_TRADE", "confidence_score": int,
 "htf_level_targeted": str, "sweep_details": {"extension_depth": str, "displacement_quality": str},
 "trade_plan": {"entry_price": float, "stop_loss": float, "take_profit_1": float, "take_profit_2": float,
 "risk_reward_ratio": float}, "reasoning": str, "invalidation_conditions": [str]}"""


def _bias(setup: Setup) -> str:
    return "BULLISH_SWEEP_LONG" if setup.direction == "LONG" else "BEARISH_SWEEP_SHORT"


def _plan(setup: Setup) -> TradePlan:
    return TradePlan(entry_price=setup.entry_price, stop_loss=setup.stop_loss, take_profit_1=setup.take_profit_1,
                     take_profit_2=setup.take_profit_2, risk_reward_ratio=setup.risk_reward_ratio)


def _strategy(ctx: CycleContext):
    return get_strategy(getattr(ctx, "strategy", "liquidity_sweep"))


def _extract_json(text: str) -> str:
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ValueError("no JSON object in response")
    return m.group(0)


def clamp_to_candidate(decision: AnalystDecision, setup: Setup) -> tuple[AnalystDecision, list[str]]:
    """Enforce 'refine or reject only': pin entry/SL, keep targets inside the candidate's range."""
    notes: list[str] = []
    if decision.bias == "NO_TRADE":
        return decision, notes
    if decision.bias != _bias(setup):
        notes.append("Analyst bias contradicted the candidate direction: treated as NO_TRADE.")
        decision.bias = "NO_TRADE"
        return decision, notes
    p = decision.trade_plan
    if abs(p.entry_price - setup.entry_price) > 1e-6 or abs(p.stop_loss - setup.stop_loss) > 1e-6:
        notes.append("Entry/SL pinned to Hunter's numbers.")
    p.entry_price, p.stop_loss = setup.entry_price, setup.stop_loss
    sign = 1 if setup.direction == "LONG" else -1
    risk = abs(setup.entry_price - setup.stop_loss)

    def inside(tp: float, fallback: float) -> float:
        dist = (tp - setup.entry_price) * sign
        max_dist = (setup.take_profit_2 - setup.entry_price) * sign
        if dist <= 0 or dist > max_dist + 1e-9:
            notes.append(f"Target {tp} outside candidate range: reset to {fallback}.")
            return fallback
        return tp

    p.take_profit_1 = inside(p.take_profit_1, setup.take_profit_1)
    p.take_profit_2 = inside(p.take_profit_2, setup.take_profit_2)
    if (p.take_profit_2 - p.take_profit_1) * sign < 0:
        p.take_profit_2 = p.take_profit_1
    p.risk_reward_ratio = round(abs(p.take_profit_1 - p.entry_price) / risk, 2) if risk else 0.0
    return decision, notes


class AnalystAgent(Agent):
    name = "Analyst"
    role = "AI judge"

    def __init__(self, client: Optional[LLMClient] = None) -> None:
        self.set_client(client)

    def set_client(self, client: Optional[LLMClient] = None) -> None:
        self.client = client
        self.model = getattr(client, "model", "rules")
        self.role = f"AI judge ({client.label})" if client else "Rule-based judge"

    @property
    def mode(self) -> str:
        return self.client.mode if self.client else "mock"

    @property
    def label(self) -> str:
        return self.client.label if self.client else "Rules"

    def _prompt(self, ctx: CycleContext, setup: Setup) -> str:
        df = (ctx.frames.get("base") if "base" in ctx.frames else ctx.frames["5M"]).tail(12)
        recent = [[int(r.time), round(r.open, 2), round(r.high, 2), round(r.low, 2), round(r.close, 2)] for r in df.itertuples()]
        h4 = ctx.frames.get("4H")
        trend = "up" if h4 is not None and len(h4) > 6 and h4["close"].iloc[-1] > h4["close"].iloc[-6] else "down"
        tf = getattr(ctx, "timeframe", "M5").lower()
        return json.dumps({
            "candidate": setup.model_dump(),
            "context": {"session": setup.session, "spread_points": ctx.spread_points, "h4_trend_last_24h": trend,
                        "nearby_levels": [{"name": lv.name, "price": lv.price, "side": lv.side} for lv in ctx.levels][:12],
                        f"last_12_{tf}_candles_t_o_h_l_c": recent},
        })

    @staticmethod
    def system_prompt(ctx: CycleContext) -> str:
        extra = _strategy(ctx).judge_prompt().strip()
        return SYSTEM_PROMPT + (f"\n\nStrategy notes:\n{extra}" if extra else "")

    def _ask_llm(self, user: str, system: str = SYSTEM_PROMPT) -> AnalystDecision:
        assert self.client is not None
        messages: list[dict] = [{"role": "user", "content": user}]
        last_err = ""
        for attempt in range(2):  # one retry on invalid JSON
            try:
                text = self.client.complete(system, messages, max_tokens=2048, json_mode=True)
            except LLMRefused as exc:
                raise ValueError("model declined") from exc
            try:
                return AnalystDecision.model_validate_json(_extract_json(text))
            except (ValidationError, ValueError) as exc:
                last_err = str(exc)[:400]
                log.warning("Analyst JSON invalid (attempt %d): %s", attempt + 1, last_err)
                messages = messages + [
                    {"role": "assistant", "content": text or "{}"},
                    {"role": "user", "content": f"That was not valid against the schema: {last_err}. Reply with the corrected JSON object only."},
                ]
        raise ValueError(f"invalid JSON after retry: {last_err}")

    def _run(self, ctx: CycleContext) -> AgentResult:
        setup = ctx.setup
        assert setup is not None
        strat = _strategy(ctx)
        if not strat.uses_ai_judge:
            ctx.decision = strat.rule_decision(setup)
            return AgentResult(agent=self.name, status=AgentStatus.OK, confidence=1.0,
                               summary=f"{strat.label}: AI judge skipped (mechanical strategy). {setup.direction} accepted.",
                               data={"decision": ctx.decision.model_dump(), "source": "strategy rules", "notes": []})
        source = "rule-based"
        notes: list[str] = []
        if self.client:
            name = self.client.label
            try:
                decision = self._ask_llm(self._prompt(ctx, setup), self.system_prompt(ctx))
                source = name
            except ValueError as exc:
                decision = strat.rule_decision(setup)
                decision.bias = "NO_TRADE"
                decision.reasoning = f"{name} response could not be validated ({exc}); defaulting to NO_TRADE."
                source = f"{name} (invalid)"
            except LLMRateLimit:
                decision = strat.rule_decision(setup)
                source = "rule-based fallback"
                ctx.services.toast("warning", f"{name} rate-limited", "The Analyst used rule-based scoring for this setup.")
            except LLMTimeout:
                decision = strat.rule_decision(setup)
                source = "rule-based fallback"
                ctx.services.toast("warning", f"{name} timed out", "The Analyst used rule-based scoring for this setup.")
            except LLMUnavailable as exc:
                decision = strat.rule_decision(setup)
                source = "rule-based fallback"
                ctx.services.toast("warning", f"{name} unavailable", f"API error ({exc.status}). Rule-based scoring used.")
        else:
            decision = strat.rule_decision(setup)
        decision, notes = clamp_to_candidate(decision, setup)
        ctx.decision = decision
        if decision.bias == "NO_TRADE":
            ctx.halted = True
            ctx.outcome = "skipped"
            return AgentResult(agent=self.name, status=AgentStatus.VETO, confidence=decision.confidence_score / 10,
                               summary=f"NO_TRADE ({source}). {decision.reasoning}",
                               data={"decision": decision.model_dump(), "source": source, "notes": notes})
        return AgentResult(
            agent=self.name, status=AgentStatus.OK, confidence=decision.confidence_score / 10,
            summary=f"{decision.bias} · confidence {decision.confidence_score}/10 ({source}). {decision.reasoning}",
            data={"decision": decision.model_dump(), "source": source, "notes": notes},
        )
