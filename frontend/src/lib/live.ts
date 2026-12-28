import { candleKey, UI_STORE_KEY, useStore } from "../store/useStore";
import { api } from "./api";
import { play } from "./sound";
import type {
  AccountInfo, AgentResult, Candle, CycleSummary, DeploymentInfo, KillInfo, Kpis, Mt5Health, Mt5LogRow, Position, SessionInfo,
} from "./types";
import { SOCIAL_TOAST_KEY, safeStorage } from "../config/social";

const S = () => useStore.getState();

/** Replay persisted cycles so the agent orbs, ticker and "Why this trade?" look exactly as before a reload. */
function hydrateFromEvents(events: { kind: string; ts: number; data: any }[]): void {
  const s = S();
  if (s.ticker.length) return; // already live: don't duplicate
  for (const ev of events) {
    if (ev.kind !== "cycle_end") continue;
    const c = ev.data as CycleSummary;
    for (const r of c.trace ?? []) {
      s.onAgent({ ...r, instrument: c.instrument, cycle_id: c.cycle_id, deployment_id: c.deployment_id, account_id: c.account_id }, true);
    }
  }
}

/** Load the full desk snapshot (called on boot, after reconnects and after restarts). */
export async function loadState(): Promise<void> {
  const d = await api<Record<string, any>>("/api/state");
  const accounts = (d.accounts ?? []) as AccountInfo[];
  const s = S();
  const focus = s.focusAccount && accounts.some((a) => a.id === s.focusAccount) ? s.focusAccount : null;
  const liveFeed = accounts.find((a) => a.enabled && a.broker === "mt5" && a.connected)
    ?? accounts.find((a) => a.enabled && a.broker !== "paper" && a.connected);
  const source = !s.loaded && s.chartSource === "demo" && liveFeed
    ? liveFeed.id
    : (s.chartSource === "demo" || accounts.some((a) => a.id === s.chartSource) ? s.chartSource : "demo");
  s.set({
    loaded: true,
    mode: d.mode, banner: d.banner ?? null, analystMode: d.analyst_mode, model: d.model, aiProvider: d.ai_provider ?? "Rules",
    paused: !!d.paused,
    accounts, deployments: (d.deployments ?? []) as DeploymentInfo[], strategyInfo: d.strategies ?? [], brokers: d.brokers ?? {},
    watchInstruments: d.instruments ?? ["XAUUSD", "BTCUSD"],
    kpis: d.kpis as Kpis, kill: d.kill as KillInfo, positions: (d.positions ?? []) as Position[],
    equityCurves: d.equity_curves ?? {}, session: d.session as SessionInfo, rules: d.rules,
    mt5: d.mt5 as Mt5Health, confirmPhrase: d.confirm_phrase, mt5ModeEnv: d.mt5_mode_env, tradingModeEnv: d.trading_mode_env,
    lastCycle: d.last_cycle ?? {},
    mt5Positions: d.mt5_sync?.positions ?? [], mt5Deals: d.mt5_sync?.deals ?? [],
    focusAccount: focus, chartSource: source,
  });
  hydrateFromEvents(d.recent_events ?? []);
}

export async function loadCandles(instrument: string, source?: string, tf?: string): Promise<void> {
  const src = source ?? S().chartSource;
  const t = tf ?? S().chartTf;
  const qs = new URLSearchParams({ instrument, n: "500", tf: t });
  if (src && src !== "demo") qs.set("source", src);
  const d = await api<{ ok: boolean; candles: Candle[]; message?: string }>(`/api/candles?${qs}`);
  S().set({ candles: { ...S().candles, [candleKey(src, t, instrument)]: d.candles ?? [] } });
}

export async function loadMt5Log(): Promise<void> {
  const d = await api<{ log: Mt5LogRow[] }>("/api/mt5/log?limit=80");
  S().set({ mt5Log: d.log });
}

function maybeSocialToast(): void {
  const st = safeStorage();
  if (st?.getItem(SOCIAL_TOAST_KEY)) return;
  st?.setItem(SOCIAL_TOAST_KEY, "1");
  window.setTimeout(() => S().pushToast({ level: "info", title: "Enjoying QUANT PILOT?",
    message: "Support the creator: Subscribe on YouTube or Follow on Instagram (top bar). Totally optional." }), 2500);
}
export { maybeSocialToast };

/** Throttled reload for the chart when the live bar stream is on a different timeframe than the chart. */
let reloadTimer: number | undefined;
function scheduleChartReload(): void {
  if (reloadTimer) return;
  reloadTimer = window.setTimeout(() => {
    reloadTimer = undefined;
    loadCandles(S().instrument).catch(() => undefined);
  }, 15000);
}

/** After a Reset: forget the UI session too and show the intro again. */
export function clearLocalSession(): void {
  const st = safeStorage();
  try {
    st?.removeItem(UI_STORE_KEY);
  } catch {
    /* ignore */
  }
  S().resetSession();
}

type Msg = { type: string; data: any; ts: number };

function handle(msg: Msg): void {
  const s = S();
  const d = msg.data;
  switch (msg.type) {
    case "agent":
      s.onAgent(d as AgentResult);
      if ((d as AgentResult).status === "veto") play("veto");
      break;
    case "cycle_end": {
      const c = d as CycleSummary;
      const key = `${c.deployment_id ?? "x"}:${c.instrument}`;
      const prev = s.lastCycle[key];
      if (c.setup || !prev) s.set({ lastCycle: { ...s.lastCycle, [key]: c } });
      else s.set({ lastCycle: { ...s.lastCycle, [key]: { ...prev, levels: c.levels } } });
      break;
    }
    case "market": {
      const candles = d.candles as Record<string, Candle>;
      for (const [inst, c] of Object.entries(candles)) {
        if (d.source !== s.chartSource || inst !== s.instrument) continue;
        if (d.tf === s.chartTf) s.appendCandle(candleKey(d.source, d.tf, inst), c);
        else scheduleChartReload();
      }
      const curves = { ...s.equityCurves };
      for (const [acc, pt] of Object.entries((d.equity_points ?? {}) as Record<string, { time: number; equity: number }>)) {
        const cur = curves[acc] ?? [];
        const last = cur[cur.length - 1];
        if (!last || pt.time > last.time) curves[acc] = [...cur, pt].slice(-800);
      }
      s.set({ kpis: d.kpis, positions: d.positions, session: d.session, mode: d.mode, equityCurves: curves });
      break;
    }
    case "positions":
      s.set({ positions: d.positions, ...(d.kpis ? { kpis: d.kpis } : {}) });
      break;
    case "accounts":
      s.set({ accounts: d.accounts, ...(d.mode ? { mode: d.mode } : {}) });
      break;
    case "account_status": {
      const a = d as AccountInfo;
      const exists = s.accounts.some((x) => x.id === a.id);
      s.set({ accounts: exists ? s.accounts.map((x) => (x.id === a.id ? a : x)) : [...s.accounts, a] });
      break;
    }
    case "deployments":
      s.set({ deployments: d.deployments });
      api<Record<string, any>>("/api/state").then((st) => S().set({ watchInstruments: st.instruments ?? S().watchInstruments,
        banner: st.banner ?? null, mode: st.mode })).catch(() => undefined);
      break;
    case "toast":
      s.pushToast(d);
      break;
    case "trade_placed":
      play("trade");
      if (d.venue === "mt5") s.set({ mt5Pulse: s.mt5Pulse + 1 });
      maybeSocialToast();
      break;
    case "position_event":
      if (d.type === "tp1" || d.type === "tp2") {
        s.set({ confettiKey: s.confettiKey + 1 });
        play("tp");
      }
      break;
    case "mt5_status":
      s.set({ mt5: d as Mt5Health, ...(d.mode ? { mode: d.mode } : {}) });
      break;
    case "mt5_sync":
      s.set({ mt5Positions: d.positions, mt5Deals: d.deals });
      break;
    case "mt5_log":
      s.set({ mt5Log: [d as Mt5LogRow, ...s.mt5Log].slice(0, 120) });
      if ((d as Mt5LogRow).kind === "order_filled") s.set({ mt5Pulse: s.mt5Pulse + 1 });
      break;
    case "settings":
      s.set({ ...(d.rules ? { rules: d.rules } : {}), ...(d.strategies ? { strategyInfo: d.strategies } : {}) });
      break;
    case "kill_switch": {
      play("kill");
      const kill: KillInfo = { engaged: d.engaged, ts: msg.ts, reason: s.kill?.reason ?? "", pending: d.pending ?? [] };
      s.set({
        kill, kpis: s.kpis ? { ...s.kpis, kill_switch: d.engaged } : s.kpis,
        ...(d.report && d.report.length ? { killReport: d.report } : {}),
        ...(!d.engaged ? { killReport: [] } : {}),
      });
      loadState().catch(() => undefined);
      break;
    }
    case "system":
      if (d.event === "reset") {
        clearLocalSession();
        loadState().catch(() => undefined);
      } else if (d.event === "restarted") {
        s.set({ candles: {} });
        loadState().then(() => loadCandles(S().instrument)).catch(() => undefined);
      }
      break;
    case "backtest_progress":
      s.set({ backtestProgress: d.progress });
      break;
    default:
      break;
  }
}

/** Connect to /ws with exponential-backoff reconnects. */
export function connectLive(): () => void {
  let ws: WebSocket | null = null;
  let retry = 0;
  let closed = false;
  let ping: number | undefined;
  const open = () => {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.onopen = () => {
      if (retry > 0) S().pushToast({ level: "success", title: "Reconnected", message: "Live agent stream restored." });
      const wasRetry = retry > 0;
      retry = 0;
      S().set({ wsConnected: true });
      loadState().then(() => { if (wasRetry) loadCandles(S().instrument).catch(() => undefined); }).catch(() => undefined);
      ping = window.setInterval(() => ws?.readyState === 1 && ws.send("ping"), 20000);
    };
    ws.onmessage = (e) => {
      try {
        handle(JSON.parse(e.data));
      } catch {
        /* ignore malformed frames */
      }
    };
    ws.onclose = () => {
      window.clearInterval(ping);
      S().set({ wsConnected: false });
      if (closed) return;
      if (retry === 1) S().pushToast({ level: "warning", title: "Live stream lost", message: "Reconnecting to the agent desk..." });
      retry += 1;
      window.setTimeout(open, Math.min(8000, 500 * 2 ** retry));
    };
  };
  open();
  return () => {
    closed = true;
    ws?.close();
  };
}
