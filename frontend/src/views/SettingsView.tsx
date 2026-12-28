import { useEffect, useRef, useState } from "react";
import { motion } from "framer-motion";
import { useStore, type SettingsTab } from "../store/useStore";
import { Glass } from "../components/Glass";
import { SocialPills } from "../components/TopBar";
import { post, put } from "../lib/api";
import { clearLocalSession, loadState } from "../lib/live";
import type { Rules } from "../lib/types";
import { Tip, useDebounced } from "../components/settings/common";
import { AccountsSection } from "../components/settings/AccountsSection";
import { AiConfigSection } from "../components/settings/AiConfigSection";
import { StrategiesSection } from "../components/settings/StrategiesSection";

const RULE_FIELDS: { k: keyof Rules; label: string; tip: string; step: number; basic?: boolean }[] = [
  { k: "risk_per_trade_pct", label: "Risk per trade %", tip: "Share of equity risked between entry and stop. Lot size is computed from this. Max 2%.", step: 0.1, basic: true },
  { k: "max_risk_per_trade_pct", label: "Max risk per trade %", tip: "Hard ceiling. If the minimum lot would risk more than this, the trade is vetoed.", step: 0.1 },
  { k: "daily_drawdown_kill_pct", label: "Daily drawdown kill %", tip: "When today's equity drop reaches this, every new signal is vetoed until tomorrow.", step: 0.5, basic: true },
  { k: "max_open_trades", label: "Max open trades", tip: "Maximum simultaneous QuantPilot positions per account, shared by all strategies on it.", step: 1, basic: true },
  { k: "min_rr", label: "Minimum RR (1:x)", tip: "Reward to TP1 divided by risk to SL must be at least this.", step: 0.1, basic: true },
  { k: "min_confidence", label: "Minimum confidence", tip: "Analyst confidence (1-10) required to trade.", step: 1, basic: true },
  { k: "spread_limit_xau_points", label: "XAUUSD spread limit (pts)", tip: "Veto when gold's spread exceeds this many points (1 pt = $0.01).", step: 1 },
  { k: "spread_limit_btc_points", label: "BTCUSD spread limit (pts)", tip: "Veto when BTC's spread exceeds this many points.", step: 100 },
  { k: "cooldown_minutes", label: "Cooldown (minutes)", tip: "After a trade on a level, ignore that same level for this long (duplicate-signal protection).", step: 5 },
  { k: "max_entry_drift_r", label: "Max entry drift (R)", tip: "Live data only: if the live price has moved more than this many R from the signal close, the trade is skipped instead of chased.", step: 0.05 },
  { k: "max_bar_age_s", label: "Max signal age (s)", tip: "Live data only: the confirmation candle must have closed within this many seconds, so old signals are never traded.", step: 30 },
];

function Guardrails() {
  const rules = useStore((s) => s.rules);
  const beginner = useStore((s) => s.beginner);
  const [r, setR] = useState<Rules | null>(rules);
  const [errors, setErrors] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const first = useRef(true);
  useEffect(() => { if (rules && !r) setR(rules); }, [rules, r]);
  const dr = useDebounced(r, 300);
  useEffect(() => {
    if (!dr) return;
    if (first.current) { first.current = false; return; }
    put<{ ok: boolean; errors: string[] }>("/api/settings", { rules: dr, validate_only: true }).then((x) => setErrors(x.errors)).catch(() => undefined);
  }, [dr]);
  if (!r) return <div className="skeleton h-80 rounded-2xl" />;
  const save = async () => {
    setSaving(true);
    try {
      const x = await put<{ ok: boolean; errors: string[] }>("/api/settings", { rules: r });
      setErrors(x.errors);
      if (x.ok) useStore.getState().pushToast({ level: "success", title: "Guardrails saved", message: "AEGIS uses the new rules from the next candle." });
    } catch { /* toast shown */ } finally { setSaving(false); }
  };
  return (
    <Glass className="p-4" title="AEGIS guardrails (every strategy, every account)" glow="profit" right={
      <button onClick={save} disabled={saving || errors.length > 0} className="btn-primary px-4 py-1.5 text-xs">{saving ? "Saving…" : "Save rules"}</button>}>
      {errors.length > 0 && (
        <motion.ul initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="mt-3 space-y-1 rounded-lg border border-loss/40 bg-loss/10 p-2.5 text-[12px] text-rose-200">
          {errors.map((e) => <li key={e}>• {e}</li>)}
        </motion.ul>
      )}
      <div className="mt-3 grid grid-cols-2 gap-x-4 gap-y-3 lg:grid-cols-3">
        {RULE_FIELDS.filter((f) => !beginner || f.basic).map((f) => (
          <label key={f.k} className="text-[11.5px] text-slate-400">
            <span className="flex items-center">{f.label}<Tip text={f.tip} /></span>
            <input type="number" step={f.step} className="input mt-1 py-1.5" value={r[f.k] as number}
              onChange={(e) => setR({ ...r, [f.k]: Number(e.target.value) })} />
          </label>
        ))}
        <label className="flex items-center gap-2 text-[12px] text-slate-300">
          <input type="checkbox" checked={r.session_filter} onChange={(e) => setR({ ...r, session_filter: e.target.checked })} className="accent-emerald-500" />
          Gold session filter (London/NY)<Tip text="Gold respects sessions: setups outside London and New York are vetoed. BTC trades 24/7 with session tags as context only." />
        </label>
        <label className="flex items-center gap-2 text-[12px] text-slate-300">
          <input type="checkbox" checked={r.news_filter} onChange={(e) => setR({ ...r, news_filter: e.target.checked })} className="accent-emerald-500" />
          News-hour filter<Tip text="Vetoes setups whose candle hour (UTC) is in the news hours list below." />
        </label>
        {!beginner && <SpreadLimits r={r} setR={setR} />}
        {!beginner && (
          <label className="text-[11.5px] text-slate-400">
            <span className="flex items-center">News hours UTC (comma list)<Tip text="e.g. 12,13 for 12:30 UTC US data releases." /></span>
            <input className="input mt-1 py-1.5" value={r.news_hours_utc.join(",")}
              onChange={(e) => setR({ ...r, news_hours_utc: e.target.value.split(",").map((x) => parseInt(x.trim(), 10)).filter((x) => !Number.isNaN(x) && x >= 0 && x < 24) })} />
          </label>
        )}
      </div>
    </Glass>
  );
}

/** Per-instrument spread limits for the instruments your strategies trade (XAUUSD/BTCUSD have their own fields). */
function SpreadLimits({ r, setR }: { r: Rules; setR: (r: Rules) => void }) {
  const watch = useStore((s) => s.watchInstruments).filter((i) => i !== "XAUUSD" && i !== "BTCUSD");
  if (!watch.length) return null;
  const lim = r.spread_limits ?? {};
  return (
    <div className="col-span-2 lg:col-span-3">
      <div className="flex items-center text-[11.5px] text-slate-400">Spread limits for other instruments (points)<Tip text="Blank uses a safe default for the asset class (forex: a few pips; crypto: a small fraction of price)." /></div>
      <div className="mt-1 grid grid-cols-2 gap-2 md:grid-cols-4">
        {watch.map((i) => (
          <label key={i} className="text-[11px] text-slate-500">{i}
            <input type="number" min={0} step={1} className="input mt-0.5 py-1" placeholder="default" value={lim[i] ?? ""}
              onChange={(e) => {
                const next = { ...lim };
                if (e.target.value === "") delete next[i]; else next[i] = Number(e.target.value);
                setR({ ...r, spread_limits: next });
              }} />
          </label>
        ))}
      </div>
    </div>
  );
}

function SystemCard() {
  const [busy, setBusy] = useState<"" | "restart" | "reset">("");
  const [phrase, setPhrase] = useState("");
  const [forget, setForget] = useState(false);
  const toast = useStore.getState().pushToast;
  const restart = async () => {
    setBusy("restart");
    try {
      const r = await post<{ ok: boolean; message?: string }>("/api/system/restart", {});
      toast({ level: r.ok ? "success" : "warning", title: r.ok ? "Engine restarted" : "Restart failed", message: r.message ?? "All data kept." });
      await loadState();
    } catch { /* toast */ } finally { setBusy(""); }
  };
  const reset = async () => {
    setBusy("reset");
    try {
      const r = await post<{ ok: boolean; message?: string }>("/api/system/reset", { phrase, forget_accounts: forget });
      if (r.ok) {
        clearLocalSession();
        await loadState();
      } else toast({ level: "warning", title: "Reset refused", message: r.message ?? "" });
    } catch { /* toast */ } finally { setBusy(""); setPhrase(""); }
  };
  return (
    <Glass className="p-4" title="System">
      <div className="mt-3 flex items-center justify-between gap-3">
        <div className="text-[12.5px] text-slate-300">
          <div className="font-semibold text-white">Restart engine</div>
          Stops every loop, reconnects all accounts and resumes your strategies. Settings, history, positions and the kill switch are kept.
        </div>
        <button className="btn-primary whitespace-nowrap px-4 py-1.5 text-xs" disabled={!!busy} onClick={restart}>{busy === "restart" ? "Restarting…" : "Restart engine"}</button>
      </div>
      <div className="mt-4 rounded-xl border border-loss/30 bg-loss/[0.06] p-3">
        <div className="font-display text-sm font-semibold text-rose-200">Reset to fresh start</div>
        <p className="mt-1 text-[11.5px] text-slate-400">Wipes paper balances and positions, the journal, events, equity history and strategies, and replays the intro. Refused while QuantPilot positions are open at a broker: close them first (or use the kill switch).</p>
        <label className="mt-2 flex items-center gap-2 text-[12px] text-slate-300">
          <input type="checkbox" checked={forget} onChange={(e) => setForget(e.target.checked)} className="accent-rose-500" />
          Also forget saved broker accounts and their keys
        </label>
        <div className="mt-2 flex gap-2">
          <input className="input py-1.5" placeholder="Type RESET to confirm" value={phrase} onChange={(e) => setPhrase(e.target.value)} aria-label="Type RESET to confirm" />
          <button className="btn-danger whitespace-nowrap px-3 py-1.5 text-xs" disabled={!!busy || phrase.trim() !== "RESET"} onClick={reset}>{busy === "reset" ? "Resetting…" : "Reset everything"}</button>
        </div>
      </div>
    </Glass>
  );
}

function Display() {
  const { force2D, sound, beginner, toggle, set } = useStore();
  const Row = ({ label, on, onClick }: { label: string; on: boolean; onClick: () => void }) => (
    <button onClick={onClick} className="flex w-full items-center justify-between rounded-lg px-2 py-2 text-sm text-slate-200 hover:bg-white/[0.04]">
      {label}
      <span className={`relative h-5 w-9 rounded-full transition-colors ${on ? "bg-cyan-500/70" : "bg-white/10"}`}>
        <motion.span layout className="absolute top-0.5 h-4 w-4 rounded-full bg-white" style={{ left: on ? 18 : 2 }} />
      </span>
    </button>
  );
  return (
    <Glass className="p-4" title="Display & help">
      <div className="mt-2">
        <Row label="Beginner mode (simplified)" on={beginner} onClick={() => toggle("beginner")} />
        <Row label="Sound effects" on={sound} onClick={() => toggle("sound")} />
        <Row label="2D low-power layout" on={force2D} onClick={() => toggle("force2D")} />
        <button className="btn-ghost mt-2 w-full text-xs" onClick={() => set({ tourOpen: true })}>Replay onboarding tour</button>
      </div>
      <div className="label mt-4">Support the creator (optional)</div>
      <div className="mt-2"><SocialPills small /></div>
    </Glass>
  );
}

const TABS: { id: SettingsTab; label: string }[] = [
  { id: "ai", label: "AI Configuration" }, { id: "strategies", label: "Strategies" }, { id: "accounts", label: "Accounts" }, { id: "guardrails", label: "AEGIS guardrails" }, { id: "system", label: "System & display" },
];

export function SettingsView() {
  const tab = useStore((s) => s.settingsTab);
  const set = useStore((s) => s.set);
  return (
    <div className="flex h-full flex-col gap-3">
      <div role="tablist" className="flex flex-wrap gap-1.5 rounded-xl border border-white/[0.07] bg-black/20 p-1">
        {TABS.map((t) => (
          <button key={t.id} role="tab" aria-selected={tab === t.id} onClick={() => set({ settingsTab: t.id })}
            className={`rounded-lg px-3.5 py-1.5 text-xs font-semibold ${tab === t.id ? "bg-cyan-500/15 text-white shadow-glow" : "text-slate-400 hover:text-slate-200"}`}>{t.label}</button>
        ))}
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto pb-2">
        {tab === "ai" && <AiConfigSection />}
        {tab === "strategies" && <StrategiesSection />}
        {tab === "accounts" && <AccountsSection />}
        {tab === "guardrails" && <Guardrails />}
        {tab === "system" && (
          <div className="grid gap-3 xl:grid-cols-2">
            <SystemCard />
            <Display />
          </div>
        )}
      </div>
    </div>
  );
}
