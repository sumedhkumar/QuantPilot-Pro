import { motion } from "framer-motion";
import { Wordmark } from "./Logo";
import { Magnetic } from "./Magnetic";
import { SOCIAL, openSocial } from "../config/social";
import { useStore } from "../store/useStore";
import { post } from "../lib/api";

const MODE_STYLE: Record<string, string> = {
  DEMO: "border-cyan-neon/50 text-cyan-200 bg-cyan-500/10",
  PAPER: "border-violet-neon/50 text-violet-200 bg-violet-500/10",
  "MT5 DEMO": "border-profit/60 text-emerald-200 bg-emerald-500/10",
  "MT5 LIVE": "border-loss text-white bg-loss/70 shadow-loss",
};

export function ModePill() {
  const mode = useStore((s) => s.mode);
  const autoTrade = useStore((s) => s.autoTrade);
  const execution = useStore((s) => s.execution);
  const analystMode = useStore((s) => s.analystMode);
  const aiProvider = useStore((s) => s.aiProvider);
  const autoLabel = execution === "mt5" ? "AUTO ON" : autoTrade ? "AUTO PAUSED" : null;
  return (
    <span className="inline-flex items-center gap-1.5">
      <span data-cursor="Mode" className={`chip font-mono tracking-widest ${MODE_STYLE[mode] ?? MODE_STYLE.DEMO}`}>
        <span className={`h-1.5 w-1.5 rounded-full ${mode === "MT5 LIVE" ? "bg-white animate-pulse" : "bg-current"}`} />
        {mode}
      </span>
      {autoLabel && (
        <span title="Auto-trading (Settings)" className={`chip font-mono text-[10px] tracking-widest ${execution === "mt5" ? "border-profit/60 text-emerald-200" : "border-warn/50 text-amber-200"}`}>
          {autoLabel}
        </span>
      )}
      <span title="AI judge for each setup" className="chip hidden text-[10px] tracking-wide text-violet-200 border-violet-neon/40 md:inline-flex">
        AI · {analystMode === "mock" ? "Rules" : aiProvider}
      </span>
    </span>
  );
}

/** Two-way switch between the real strategy and the random 1-minute TEST scalper. */
export function StrategySwitch() {
  const strategy = useStore((s) => s.strategy);
  const timeframe = useStore((s) => s.timeframe);
  const test = strategy === "test_scalper";
  const choose = async (name: string) => {
    if (name === strategy) return;
    const r = await post<{ ok: boolean; message?: string }>("/api/strategy", { strategy: name });
    if (!r.ok) useStore.getState().pushToast({ level: "warning", title: "Strategy unchanged", message: r.message ?? "" });
  };
  const seg = (on: boolean, danger: boolean) =>
    `rounded-md px-2.5 py-1 text-[11px] font-semibold transition-colors ${on ? (danger ? "bg-amber-500/25 text-amber-100 shadow-[0_0_12px_rgba(245,158,11,0.35)]" : "bg-cyan-500/20 text-white shadow-glow") : "text-slate-400 hover:text-slate-200"}`;
  return (
    <div className="flex items-center gap-0.5 rounded-lg border border-white/10 bg-black/30 p-0.5" title="Which strategy places trades">
      <button data-cursor="Strategy" className={seg(!test, false)} onClick={() => choose("liquidity_sweep")}>Liquidity Sweep</button>
      <button data-cursor="Strategy" className={seg(test, true)} onClick={() => choose("test_scalper")}>
        Test 1-min{test ? ` · ${timeframe}` : ""}
      </button>
    </div>
  );
}

/** Session badge with a day/night arc: the sun travels across the UTC day. */
export function SessionBadge() {
  const s = useStore((st) => st.session);
  if (!s) return <div className="skeleton h-9 w-40 rounded-xl" />;
  const p = s.day_progress;
  const ang = Math.PI * (1 - p);
  const cx = 22 + Math.cos(ang) * 18;
  const cy = 22 - Math.sin(ang) * 14;
  const night = p < 0.25 || p > 0.875;
  const color = s.session === "LONDON" ? "#22d3ee" : s.session === "NEW_YORK" ? "#8b5cf6" : s.session === "ASIAN" ? "#f59e0b" : "#64748b";
  return (
    <div data-cursor="Session" className="glass flex items-center gap-2 rounded-xl px-2.5 py-1">
      <svg width="44" height="26" viewBox="0 0 44 26" aria-hidden>
        <path d="M4 22 A18 14 0 0 1 40 22" fill="none" stroke="rgba(255,255,255,.15)" strokeDasharray="2 3" />
        <circle cx={cx} cy={cy} r="4" fill={night ? "#c7d2fe" : "#fcd34d"} style={{ filter: `drop-shadow(0 0 4px ${night ? "#a5b4fc" : "#fbbf24"})` }} />
        <line x1="2" x2="42" y1="22.5" y2="22.5" stroke="rgba(255,255,255,.2)" />
      </svg>
      <div className="leading-tight">
        <div className="text-[11px] font-semibold" style={{ color }}>{s.session.replace("_", " ")}</div>
        <div className="num text-[10px] text-slate-400">{s.utc} UTC · {s.ist} IST</div>
      </div>
    </div>
  );
}

export function SocialPills({ small = false }: { small?: boolean }) {
  return (
    <div className="flex items-center gap-2">
      <Magnetic
        cursor="Subscribe"
        onClick={() => openSocial("youtube")}
        className={`btn rounded-full border border-red-500/50 bg-red-600/15 text-red-100 shadow-[0_0_18px_rgba(239,68,68,.45)] hover:bg-red-600/30 ${small ? "px-3 py-1 text-xs" : "px-3.5 py-1.5 text-xs"}`}
      >
        <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden><path d="M23 7.2a3 3 0 0 0-2.1-2.1C19 4.6 12 4.6 12 4.6s-7 0-8.9.5A3 3 0 0 0 1 7.2 31 31 0 0 0 .5 12a31 31 0 0 0 .5 4.8 3 3 0 0 0 2.1 2.1c1.9.5 8.9.5 8.9.5s7 0 8.9-.5a3 3 0 0 0 2.1-2.1 31 31 0 0 0 .5-4.8 31 31 0 0 0-.5-4.8ZM9.7 15.1V8.9L15.5 12l-5.8 3.1Z" /></svg>
        {SOCIAL.youtube.label}
      </Magnetic>
      <Magnetic
        cursor="Follow"
        onClick={() => openSocial("instagram")}
        className={`btn rounded-full bg-gradient-to-r from-pink-500/80 via-fuchsia-500/80 to-violet-600/80 text-white shadow-[0_0_18px_rgba(217,70,239,.45)] hover:brightness-110 ${small ? "px-3 py-1 text-xs" : "px-3.5 py-1.5 text-xs"}`}
      >
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden><rect x="3" y="3" width="18" height="18" rx="5" /><circle cx="12" cy="12" r="4" /><circle cx="17.5" cy="6.5" r="1" fill="currentColor" /></svg>
        {SOCIAL.instagram.label}
      </Magnetic>
    </div>
  );
}

export function TopBar() {
  const { beginner, sound, toggle, set, wsConnected, dataSource } = useStore();
  const runScenario = async () => {
    const r = await post<{ ok: boolean; message?: string; instrument?: string }>("/api/demo/scenario", {});
    if (!r.ok) useStore.getState().pushToast({ level: "warning", title: "Scenario", message: r.message ?? "Unavailable" });
    else useStore.getState().set({ instrument: (r.instrument as never) ?? "XAUUSD" });
  };
  return (
    <header className="relative z-40 flex h-14 items-center gap-3 border-b border-white/[0.06] bg-space-900/70 px-4 backdrop-blur-xl">
      <Wordmark compact />
      <div className="ml-2 hidden items-center gap-2 md:flex">
        <ModePill />
        <span title={wsConnected ? "Live stream connected" : "Reconnecting"} className={`h-2 w-2 rounded-full ${wsConnected ? "bg-profit shadow-profit" : "bg-warn animate-pulse"}`} />
      </div>
      <div className="mx-auto hidden lg:block"><SessionBadge /></div>
      <div className="ml-auto flex items-center gap-2">
        <StrategySwitch />
        <motion.button
          data-tour="scenario"
          data-cursor="Play"
          whileHover={{ scale: 1.04 }}
          whileTap={{ scale: 0.95 }}
          disabled={dataSource !== "demo"}
          onClick={runScenario}
          className="btn-primary px-3 py-1.5 text-xs"
        >
          ▶ Run Demo Scenario
        </motion.button>
        <div className="hidden xl:block"><SocialPills small /></div>
        <button onClick={() => toggle("beginner")} data-cursor="Toggle" className="btn-ghost px-2.5 py-1.5 text-xs">
          <span className={beginner ? "text-cyan-200" : "text-slate-500"}>Beginner</span>
          <span className="text-slate-600">/</span>
          <span className={!beginner ? "text-violet-200" : "text-slate-500"}>Pro</span>
        </button>
        <button onClick={() => toggle("sound")} data-cursor={sound ? "Mute" : "Sound"} aria-label="Toggle sound" className="btn-ghost px-2.5 py-1.5 text-xs">
          {sound ? "🔊" : "🔇"}
        </button>
        <button onClick={() => set({ paletteOpen: true })} data-cursor="Search" className="btn-ghost hidden px-2.5 py-1.5 font-mono text-[11px] md:inline-flex">
          Ctrl K
        </button>
      </div>
    </header>
  );
}
