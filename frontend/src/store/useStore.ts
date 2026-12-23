import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";
import type {
  AccountInfo, AgentName, AgentResult, BrokerMeta, Candle, CycleSummary, DeploymentInfo, Instrument, KillInfo, KillReport,
  Kpis, Mt5Deal, Mt5Health, Mt5LogRow, Mt5Position, Position, Rules, SessionInfo, StrategyInfo, Toast, ViewId,
} from "../lib/types";
import { safeStorage } from "../config/social";

export const UI_STORE_KEY = "qp_ui_v2";
export type SettingsTab = "strategies" | "accounts" | "guardrails" | "system";

const store = safeStorage();
const legacy = (k: string, d: boolean) => {
  const v = store?.getItem(k);
  return v == null ? d : v === "1";
};

export interface AgentLive {
  last?: AgentResult;
  history: AgentResult[];
  pulse: number; // increments on every event (drives beam/orb animation)
  vetoAt: number;
}

/** Pending strategy switch shown in the confirmation popup. */
export interface SwitchRequest {
  stop: string[]; // deployment ids to stop
  start?: { strategy: string; account_id: string; instruments: string[]; params?: Record<string, number | string> } | null;
  startId?: string | null; // resume a saved deployment instead of creating one
  title?: string;
  onDone?: () => void;
}

interface State {
  // shell (persisted: see partialize)
  introDone: boolean;
  view: ViewId;
  beginner: boolean;
  sound: boolean;
  force2D: boolean;
  selectedAgent: AgentName | null;
  instrument: Instrument;
  focusAccount: string | null; // null = all accounts
  chartSource: string; // "demo" or an account id
  chartTf: string;
  // shell (session only)
  paletteOpen: boolean;
  wsConnected: boolean;
  confettiKey: number;
  mt5Pulse: number;
  tourOpen: boolean;
  supportOpen: boolean;
  switchReq: SwitchRequest | null;
  settingsTab: SettingsTab;
  // data
  loaded: boolean;
  mode: string;
  banner: string | null;
  analystMode: string;
  aiProvider: string;
  model: string;
  paused: boolean;
  accounts: AccountInfo[];
  deployments: DeploymentInfo[];
  strategyInfo: StrategyInfo[];
  brokers: Record<string, BrokerMeta>;
  watchInstruments: string[];
  kpis: Kpis | null;
  kill: KillInfo | null;
  killReport: KillReport[];
  positions: Position[];
  equityCurves: Record<string, { time: number; equity: number }[]>;
  session: SessionInfo | null;
  rules: Rules | null;
  mt5: Mt5Health | null;
  mt5Positions: Mt5Position[];
  mt5Deals: Mt5Deal[];
  mt5Log: Mt5LogRow[];
  confirmPhrase: string;
  mt5ModeEnv: string;
  tradingModeEnv: string;
  lastCycle: Record<string, CycleSummary>; // keyed "deploymentId:instrument"
  candles: Record<string, Candle[]>; // keyed "source|tf|instrument"
  agents: Record<AgentName, AgentLive>;
  ticker: AgentResult[];
  toasts: Toast[];
  backtestProgress: number;
  // actions
  set: (p: Partial<State>) => void;
  setView: (v: ViewId) => void;
  toggle: (k: "beginner" | "sound" | "force2D") => void;
  pushToast: (t: Omit<Toast, "id">) => void;
  dropToast: (id: number) => void;
  onAgent: (r: AgentResult, quiet?: boolean) => void;
  appendCandle: (key: string, c: Candle) => void;
  resetSession: () => void;
}

const emptyAgents = () =>
  Object.fromEntries(
    (["Scout", "Cartographer", "Hunter", "Analyst", "Guardian", "Executioner", "Chronicler"] as AgentName[]).map((n) => [
      n, { history: [], pulse: 0, vetoAt: 0 } as AgentLive,
    ]),
  ) as unknown as Record<AgentName, AgentLive>;

export const candleKey = (source: string, tf: string, instrument: string) => `${source}|${tf}|${instrument}`;

let toastId = 1;

const memoryStorage = (): Storage => {
  const m = new Map<string, string>();
  return {
    get length() { return m.size; },
    clear: () => m.clear(),
    getItem: (k) => m.get(k) ?? null,
    key: (i) => Array.from(m.keys())[i] ?? null,
    removeItem: (k) => void m.delete(k),
    setItem: (k, v) => void m.set(k, v),
  };
};

export const useStore = create<State>()(
  persist(
    (set, get) => ({
      introDone: false,
      view: "constellation",
      beginner: legacy("qp_beginner", true),
      sound: legacy("qp_sound", false),
      force2D: legacy("qp_force2d", false),
      selectedAgent: null,
      instrument: "XAUUSD",
      focusAccount: null,
      chartSource: "demo",
      chartTf: "M5",
      paletteOpen: false,
      wsConnected: false,
      confettiKey: 0,
      mt5Pulse: 0,
      tourOpen: false,
      supportOpen: false,
      switchReq: null,
      settingsTab: "strategies",
      loaded: false,
      mode: "DEMO",
      banner: null,
      analystMode: "mock",
      aiProvider: "Rules",
      model: "",
      paused: false,
      accounts: [],
      deployments: [],
      strategyInfo: [],
      brokers: {},
      watchInstruments: ["XAUUSD", "BTCUSD"],
      kpis: null,
      kill: null,
      killReport: [],
      positions: [],
      equityCurves: {},
      session: null,
      rules: null,
      mt5: null,
      mt5Positions: [],
      mt5Deals: [],
      mt5Log: [],
      confirmPhrase: "I UNDERSTAND THE RISK",
      mt5ModeEnv: "demo_only",
      tradingModeEnv: "demo_only",
      lastCycle: {},
      candles: {},
      agents: emptyAgents(),
      ticker: [],
      toasts: [],
      backtestProgress: 0,

      set: (p) => set(p),
      setView: (v) => set({ view: v, paletteOpen: false }),
      toggle: (k) => set({ [k]: !get()[k] } as Partial<State>),
      pushToast: (t) => {
        const id = toastId++;
        set((s) => ({ toasts: [...s.toasts.slice(-4), { ...t, id }] }));
        window.setTimeout(() => get().dropToast(id), t.level === "error" ? 7000 : 4800);
      },
      dropToast: (id) => set((s) => ({ toasts: s.toasts.filter((t) => t.id !== id) })),
      onAgent: (r, quiet = false) =>
        set((s) => {
          const cur = s.agents[r.agent];
          if (!cur) return {};
          const live: AgentLive = {
            last: r,
            history: [r, ...cur.history].slice(0, 25),
            pulse: quiet ? cur.pulse : cur.pulse + 1,
            vetoAt: r.status === "veto" && !quiet ? Date.now() : cur.vetoAt,
          };
          const interesting = r.status !== "skip" || r.agent === "Hunter";
          return {
            agents: { ...s.agents, [r.agent]: live },
            ticker: interesting ? [r, ...s.ticker].slice(0, 40) : s.ticker,
          };
        }),
      appendCandle: (key, c) =>
        set((s) => {
          const arr = s.candles[key];
          if (!arr) return {};
          const last = arr[arr.length - 1];
          if (last && last.time > c.time) return {};
          if (last && last.time === c.time) return { candles: { ...s.candles, [key]: [...arr.slice(0, -1), c] } };
          return { candles: { ...s.candles, [key]: [...arr.slice(-1500), c] } };
        }),
      resetSession: () =>
        set({
          introDone: false, view: "constellation", selectedAgent: null, instrument: "XAUUSD", focusAccount: null,
          chartSource: "demo", chartTf: "M5", lastCycle: {}, candles: {}, agents: emptyAgents(), ticker: [],
          equityCurves: {}, positions: [], killReport: [],
        }),
    }),
    {
      name: UI_STORE_KEY,
      version: 1,
      storage: createJSONStorage(() => store ?? memoryStorage()),
      partialize: (s) => ({
        introDone: s.introDone, view: s.view, beginner: s.beginner, sound: s.sound, force2D: s.force2D,
        selectedAgent: s.selectedAgent, instrument: s.instrument, focusAccount: s.focusAccount,
        chartSource: s.chartSource, chartTf: s.chartTf, settingsTab: s.settingsTab,
      }),
    },
  ),
);

/** The most interesting recent cycle for an instrument across all deployments (setup first, then newest). */
export function latestCycleFor(lastCycle: Record<string, CycleSummary>, instrument: string): CycleSummary | undefined {
  const rows = Object.values(lastCycle).filter((c) => c.instrument === instrument);
  if (!rows.length) return undefined;
  const withSetup = rows.filter((c) => c.setup);
  return (withSetup.length ? withSetup : rows).reduce((a, b) => ((b.ts ?? 0) > (a.ts ?? 0) ? b : a));
}
