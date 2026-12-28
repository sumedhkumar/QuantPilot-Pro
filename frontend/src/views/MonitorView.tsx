import { useEffect, useMemo, useState } from "react";
import { Glass } from "../components/Glass";
import type { AgentName, AgentResult, AgentStatus } from "../lib/types";
import { useStore } from "../store/useStore";

const AGENTS_META: { name: AgentName; role: string; desc: string }[] = [
  { name: "Scout", role: "Data", desc: "Pulls candles, spread, and account equity" },
  { name: "Cartographer", role: "Liquidity Mapper", desc: "Maps PDH/PDL, session ranges, and H4 trend" },
  { name: "Hunter", role: "Sweep Detector", desc: "Scans closed candles for strategy setups" },
  { name: "Analyst", role: "AI Judge", desc: "Evaluates setups via AI or rule-based judge" },
  { name: "Guardian", role: "AEGIS Risk", desc: "Checks risk %, spread, drawdown, and sizing" },
  { name: "Executioner", role: "Execution", desc: "Routes approved orders to MT5 or paper" },
  { name: "Chronicler", role: "Journal", desc: "Records cycle decisions and trade outcomes" },
];

const WINDOWS: { mins: number; label: string }[] = [
  { mins: 0, label: "All" },
  { mins: 5, label: "5m" },
  { mins: 10, label: "10m" },
  { mins: 15, label: "15m" },
];

const STATUS_STYLE: Record<AgentStatus | "idle" | "waiting" | "standby", { chip: string; dot: string; label: string }> = {
  ok: { chip: "border-profit/50 bg-profit/10 text-emerald-300", dot: "bg-emerald-400", label: "OK" },
  skip: { chip: "border-white/15 bg-white/[0.04] text-slate-300", dot: "bg-slate-400", label: "SKIP" },
  veto: { chip: "border-warn/50 bg-warn/10 text-amber-200", dot: "bg-amber-400", label: "VETO" },
  error: { chip: "border-loss/50 bg-loss/10 text-rose-200", dot: "bg-rose-400", label: "ERROR" },
  waiting: { chip: "border-cyan-neon/40 bg-cyan-500/10 text-cyan-200", dot: "bg-cyan-400 animate-pulse", label: "WAITING" },
  standby: { chip: "border-white/10 bg-white/[0.03] text-slate-400", dot: "bg-slate-500", label: "STANDBY" },
  idle: { chip: "border-white/10 bg-black/20 text-slate-500", dot: "bg-slate-600", label: "IDLE" },
};

const SCAN_AGENTS = new Set<AgentName>(["Scout", "Cartographer", "Hunter"]);

function toMs(ts: number): number {
  return ts < 1e12 ? ts * 1000 : ts;
}

function fmtClock(ts: number): string {
  return new Date(toMs(ts)).toLocaleTimeString([], { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function fmtAgo(ts: number, nowMs: number): string {
  const sec = Math.max(0, Math.floor((nowMs - toMs(ts)) / 1000));
  if (sec < 60) return `${sec}s ago`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}m ago`;
  return `${Math.floor(min / 60)}h ago`;
}

export function MonitorView() {
  const agents = useStore((s) => s.agents);
  const lastCycle = useStore((s) => s.lastCycle);
  const deployments = useStore((s) => s.deployments);
  const paused = useStore((s) => s.paused);
  const wsConnected = useStore((s) => s.wsConnected);
  const aiProvider = useStore((s) => s.aiProvider);
  const model = useStore((s) => s.model);
  const [windowMins, setWindowMins] = useState<number>(0);
  const [filterAgent, setFilterAgent] = useState<AgentName | null>(null);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);

  const cutoffMs = windowMins > 0 ? nowMs - windowMins * 60_000 : 0;
  const activeDeps = deployments.filter((d) => d.status === "active");
  const activeTfs = Array.from(new Set(activeDeps.map((d) => d.timeframe))).join("/") || "M5";

  const fallbackByAgent = useMemo(() => {
    const map: Partial<Record<AgentName, AgentResult>> = {};
    for (const c of Object.values(lastCycle)) {
      for (const r of c.trace ?? []) {
        const cur = map[r.agent];
        if (!cur || toMs(r.timestamp) > toMs(cur.timestamp)) {
          map[r.agent] = { ...r, instrument: r.instrument ?? c.instrument };
        }
      }
    }
    return map;
  }, [lastCycle]);

  const timeline = useMemo(() => {
    const all: AgentResult[] = [];
    for (const meta of AGENTS_META) {
      const live = agents[meta.name];
      if (!live) continue;
      for (const item of live.history) {
        if (cutoffMs > 0 && toMs(item.timestamp) < cutoffMs) continue;
        if (filterAgent && item.agent !== filterAgent) continue;
        all.push(item);
      }
    }
    return all.sort((a, b) => toMs(b.timestamp) - toMs(a.timestamp)).slice(0, 80);
  }, [agents, cutoffMs, filterAgent]);

  return (
    <div className="flex h-full flex-col gap-3 overflow-y-auto pb-2 pr-0.5">
      {/* Header & Time Window Controls */}
      <Glass className="p-4" glow={wsConnected ? "profit" : undefined}>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="label">Agent Activity Monitor</div>
            <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-slate-300">
              <span className={`inline-block h-2 w-2 rounded-full ${wsConnected ? "bg-emerald-400" : "bg-amber-400 animate-pulse"}`} />
              <span className="font-display text-sm font-semibold text-white">
                {activeDeps.length > 0
                  ? activeDeps.map((d) => `${d.strategy_label} (${d.timeframe} · ${d.account_label})`).join(" | ")
                  : "No active strategy"}
              </span>
              <span className="chip border-white/15 text-[10px] text-slate-300">{paused ? "PAUSED" : "RUNNING"}</span>
              <span className="chip border-white/15 text-[10px] text-slate-300">Events: {timeline.length}</span>
              <span className="chip border-cyan-neon/40 text-[10px] text-cyan-200">
                AI: {aiProvider}{model && model !== "rules" ? ` (${model})` : ""}
              </span>
            </div>
          </div>

          <div className="flex items-center gap-1 rounded-xl border border-white/10 bg-black/30 p-1" role="group" aria-label="Activity time window">
            {WINDOWS.map((w) => (
              <button
                key={w.mins}
                type="button"
                onClick={() => setWindowMins(w.mins)}
                className={`rounded-lg px-2.5 py-1 text-[11.5px] font-semibold transition-colors ${
                  windowMins === w.mins
                    ? "border border-cyan-400/60 bg-cyan-500/20 text-cyan-200 shadow-sm"
                    : "border border-transparent text-slate-400 hover:text-slate-200"
                }`}
              >
                {w.label}
              </button>
            ))}
          </div>
        </div>
      </Glass>

      {/* All 7 Agents at a glance */}
      <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2 xl:grid-cols-3">
        {AGENTS_META.map((meta) => {
          const live = agents[meta.name];
          const inWindow = (live?.history ?? []).filter((r) => cutoffMs === 0 || toMs(r.timestamp) >= cutoffMs);
          const latest = inWindow[0] ?? live?.last ?? fallbackByAgent[meta.name];
          const isRecent = latest ? (cutoffMs === 0 || toMs(latest.timestamp) >= cutoffMs) : false;
          const isRunning = activeDeps.length > 0 && !paused;
          const fallbackStatus: "waiting" | "standby" | "idle" = isRunning
            ? (SCAN_AGENTS.has(meta.name) ? "waiting" : "standby")
            : "idle";
          const statusKey: AgentStatus | "idle" | "waiting" | "standby" = isRecent && latest ? latest.status : fallbackStatus;
          const st = STATUS_STYLE[statusKey];
          const selected = filterAgent === meta.name;
          const idleSummary = isRunning
            ? (SCAN_AGENTS.has(meta.name)
              ? `Waiting for the next ${activeTfs} candle close…`
              : "Standby — runs when Hunter detects a setup.")
            : `Idle — ${meta.desc.toLowerCase()}.`;

          return (
            <button
              key={meta.name}
              type="button"
              onClick={() => setFilterAgent(selected ? null : meta.name)}
              className={`rounded-2xl border p-3.5 text-left transition-colors ${
                selected ? "border-cyan-400/60 bg-cyan-500/10" : "border-white/10 bg-black/25 hover:bg-white/[0.04]"
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2 min-w-0">
                  <span className={`h-2 w-2 shrink-0 rounded-full ${st.dot}`} />
                  <span className="truncate font-display text-sm font-semibold text-white">{meta.name}</span>
                  <span className="truncate text-[11px] text-slate-400">· {meta.role}</span>
                </div>
                <span className={`chip shrink-0 text-[10px] ${st.chip}`}>{st.label}</span>
              </div>

              <p className="mt-2 line-clamp-2 min-h-[34px] text-[12px] leading-snug text-slate-300">
                {latest ? latest.summary : idleSummary}
              </p>

              <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 border-t border-white/[0.06] pt-2 text-[10.5px] text-slate-400">
                <span>
                  {latest
                    ? `${fmtClock(latest.timestamp)} (${fmtAgo(latest.timestamp, nowMs)})`
                    : (isRunning ? (SCAN_AGENTS.has(meta.name) ? `Next ${activeTfs} close` : "On setup") : "Strategy stopped")}
                </span>
                <span className="num flex items-center gap-2">
                  {latest?.instrument && <span className="text-cyan-200">{latest.instrument}</span>}
                  {latest ? <span>{Math.round(latest.latency_ms)} ms</span> : null}
                  <span>{inWindow.length} {windowMins > 0 ? `in ${windowMins}m` : "runs"}</span>
                </span>
              </div>
            </button>
          );
        })}
      </div>

      {/* Live Chronological Feed */}
      <Glass
        className="p-4"
        title={filterAgent ? `${filterAgent} activity (${windowMins > 0 ? `last ${windowMins}m` : "all"})` : `Pipeline activity (${windowMins > 0 ? `last ${windowMins}m` : "all"})`}
        right={
          filterAgent ? (
            <button type="button" onClick={() => setFilterAgent(null)} className="btn-ghost px-2.5 py-1 text-[11px]">
              Show all agents
            </button>
          ) : undefined
        }
      >
        {timeline.length === 0 ? (
          <div className="py-6 text-center text-xs text-slate-400">
            No agent activity recorded in {windowMins > 0 ? `the last ${windowMins} minutes` : "this session"} yet.
          </div>
        ) : (
          <div className="mt-2 max-h-72 space-y-1.5 overflow-y-auto pr-1">
            {timeline.map((r, idx) => {
              const st = STATUS_STYLE[r.status] ?? STATUS_STYLE.idle;
              return (
                <div key={`${r.agent}-${r.timestamp}-${idx}`} className="flex flex-wrap items-center gap-2 rounded-lg border border-white/[0.06] bg-black/20 px-2.5 py-1.5 text-[11.5px]">
                  <span className="num shrink-0 text-[10.5px] text-slate-500">{fmtClock(r.timestamp)}</span>
                  <span className="w-24 shrink-0 font-semibold text-white">{r.agent}</span>
                  <span className={`chip shrink-0 px-1.5 py-0 text-[9.5px] ${st.chip}`}>{st.label}</span>
                  {r.instrument && <span className="shrink-0 text-[10.5px] text-cyan-200">{r.instrument}</span>}
                  <span className="min-w-0 flex-1 truncate text-slate-300" title={r.summary}>{r.summary}</span>
                  <span className="num shrink-0 text-[10.5px] text-slate-500">{Math.round(r.latency_ms)} ms</span>
                </div>
              );
            })}
          </div>
        )}
      </Glass>
    </div>
  );
}
