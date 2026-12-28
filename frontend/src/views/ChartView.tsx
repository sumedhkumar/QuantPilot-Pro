import { useEffect, useRef, useState } from "react";
import { createChart, LineStyle, type IChartApi, type IPriceLine, type ISeriesApi, type UTCTimestamp, type SeriesMarker, type Time } from "lightweight-charts";
import { candleKey, latestCycleFor, useStore } from "../store/useStore";
import { api } from "../lib/api";
import { Glass } from "../components/Glass";
import { SweepVisualizer } from "../components/SweepVisualizer";
import type { InstrumentEntry } from "../lib/types";
import { digitsFor, px, registerDigits } from "../lib/format";

const TFS_DEMO = ["M5", "M15", "M30", "H1", "H4"];
const TFS_LIVE = ["M1", "M5", "M15", "M30", "H1", "H4"];

export function InstrumentTabs() {
  const instrument = useStore((s) => s.instrument);
  const source = useStore((s) => s.chartSource);
  const tf = useStore((s) => s.chartTf);
  const watch = useStore((s) => s.watchInstruments);
  const set = useStore((s) => s.set);
  const candles = useStore((s) => s.candles);
  const [catalog, setCatalog] = useState<InstrumentEntry[]>([]);
  const [q, setQ] = useState("");
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const qs = source !== "demo" ? `?account=${encodeURIComponent(source)}` : "";
    api<{ instruments: InstrumentEntry[] }>(`/api/instruments${qs}`)
      .then((r) => { registerDigits(r.instruments); setCatalog(r.instruments); })
      .catch(() => setCatalog([]));
  }, [source]);
  const tabs = Array.from(new Set([...watch, instrument])).slice(0, 8);
  const hits = q ? catalog.filter((c) => `${c.canonical} ${c.symbol} ${c.description}`.toLowerCase().includes(q.toLowerCase())).slice(0, 40) : [];
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <div className="flex gap-1.5 rounded-xl border border-white/[0.07] bg-black/20 p-1">
        {tabs.map((i) => {
          const arr = candles[candleKey(source, tf, i)];
          const c = arr?.[arr.length - 1];
          return (
            <button key={i} onClick={() => set({ instrument: i })} data-cursor="Switch"
              className={`rounded-lg px-3 py-1.5 text-left text-xs transition-colors ${instrument === i ? "bg-cyan-500/15 text-white shadow-glow" : "text-slate-400 hover:text-slate-200"}`}>
              <div className="font-display font-semibold">{i}</div>
              <div className="num text-[10.5px] opacity-80">{c ? px(c.close, i) : "…"}</div>
            </button>
          );
        })}
      </div>
      <div className="relative">
        <input value={q} onChange={(e) => { setQ(e.target.value); setOpen(true); }} onFocus={() => setOpen(true)} onBlur={() => window.setTimeout(() => setOpen(false), 150)}
          placeholder={`Search ${catalog.length || ""} pairs…`} aria-label="Search instruments" className="input w-40 py-1.5 text-xs" />
        {open && hits.length > 0 && (
          <ul className="glass-strong absolute left-0 top-9 z-30 max-h-72 w-64 overflow-y-auto p-1 text-xs">
            {hits.map((c) => (
              <li key={c.canonical}>
                <button className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-white/5"
                  onMouseDown={(e) => e.preventDefault()} onClick={() => { set({ instrument: c.canonical }); setQ(""); setOpen(false); }}>
                  <span className="font-semibold text-white">{c.canonical}</span>
                  <span className="truncate text-slate-500">{c.description}</span>
                  <span className="ml-auto text-[10px] uppercase text-slate-500">{c.asset_class}</span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

function SourcePicker() {
  const source = useStore((s) => s.chartSource);
  const tf = useStore((s) => s.chartTf);
  const accounts = useStore((s) => s.accounts);
  const set = useStore((s) => s.set);
  const feeds = accounts.filter((a) => a.enabled && a.broker !== "paper");
  const tfs = source === "demo" ? TFS_DEMO : TFS_LIVE;
  useEffect(() => { if (!tfs.includes(tf)) set({ chartTf: "M5" }); }, [source]); // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <div className="ml-auto flex items-center gap-1.5 text-xs">
      <span className="text-[11px] text-slate-400">Source:</span>
      <select aria-label="Price source" value={source} onChange={(e) => set({ chartSource: e.target.value })}
        className="input w-auto py-1 text-xs [&>option]:bg-slate-900">
        <option value="demo">Demo data</option>
        {feeds.map((a) => <option key={a.id} value={a.id}>{a.label}{a.connected ? "" : " (offline)"}</option>)}
      </select>
      <div className="flex rounded-lg border border-white/10 bg-black/20 p-0.5">
        {tfs.map((t) => (
          <button key={t} onClick={() => set({ chartTf: t })} className={`rounded-md px-2 py-0.5 font-mono text-[11px] ${t === tf ? "bg-cyan-500/20 text-white" : "text-slate-400"}`}>{t}</button>
        ))}
      </div>
    </div>
  );
}

function LiveChart() {
  const el = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const series = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const lines = useRef<IPriceLine[]>([]);
  const timers = useRef<number[]>([]);
  const key = useStore((s) => candleKey(s.chartSource, s.chartTf, s.instrument));
  const candles = useStore((s) => s.candles[key]);
  const cycle = useStore((s) => latestCycleFor(s.lastCycle, s.instrument));
  const fitted = useRef<string>("");

  useEffect(() => {
    if (!el.current) return;
    const c = createChart(el.current, {
      autoSize: true,
      layout: { background: { color: "transparent" }, textColor: "#94a3b8", fontFamily: "JetBrains Mono", fontSize: 11 },
      grid: { vertLines: { color: "rgba(255,255,255,.035)" }, horzLines: { color: "rgba(255,255,255,.035)" } },
      rightPriceScale: { borderColor: "rgba(255,255,255,.08)" },
      timeScale: { borderColor: "rgba(255,255,255,.08)", timeVisible: true, secondsVisible: false },
      crosshair: { vertLine: { color: "rgba(34,211,238,.4)" }, horzLine: { color: "rgba(34,211,238,.4)" } },
    });
    series.current = c.addCandlestickSeries({
      upColor: "#10b981", downColor: "#f43f5e", wickUpColor: "#10b981", wickDownColor: "#f43f5e", borderVisible: false,
    });
    chart.current = c;
    return () => {
      timers.current.forEach(clearTimeout);
      c.remove();
      chart.current = null;
      series.current = null;
      lines.current = [];
    };
  }, []);

  useEffect(() => {
    if (!series.current || !candles?.length) return;
    const d = digitsFor(key.split("|")[2], candles[candles.length - 1].close);
    series.current.applyOptions({ priceFormat: { type: "price", precision: d, minMove: 1 / 10 ** d } });
    series.current.setData(candles.map((c) => ({ time: c.time as UTCTimestamp, open: c.open, high: c.high, low: c.low, close: c.close })));
    if (fitted.current !== key) {
      chart.current?.timeScale().setVisibleLogicalRange({ from: candles.length - 140, to: candles.length + 8 });
      fitted.current = key;
    }
  }, [candles, key]);

  // levels + live setup ladder; the ladder slides in step by step like the visualizer
  useEffect(() => {
    const s = series.current;
    if (!s) return;
    lines.current.forEach((l) => s.removePriceLine(l));
    lines.current = [];
    timers.current.forEach(clearTimeout);
    timers.current = [];
    if (!cycle) { s.setMarkers([]); return; }
    cycle.levels.slice(-14).forEach((lv) => {
      lines.current.push(s.createPriceLine({ price: lv.price, color: lv.side === "high" ? "rgba(34,211,238,.55)" : "rgba(167,139,250,.55)",
        lineWidth: 1, lineStyle: LineStyle.Dotted, axisLabelVisible: false, title: lv.name }));
    });
    const st = cycle.setup;
    const markers: SeriesMarker<Time>[] = [];
    if (st && candles?.some((c) => c.time === st.confirm_time)) {
      markers.push({ time: st.sweep_time as UTCTimestamp, position: st.direction === "SHORT" ? "aboveBar" : "belowBar", color: "#f472b6", shape: "circle", text: "SWEEP" });
      markers.push({ time: st.confirm_time as UTCTimestamp, position: st.direction === "SHORT" ? "aboveBar" : "belowBar", color: "#fbbf24",
        shape: st.direction === "SHORT" ? "arrowDown" : "arrowUp", text: `${st.direction} ${cycle.outcome === "taken" ? "✓" : cycle.outcome}` });
      const ladder = [
        { price: st.entry_price, color: "#22d3ee", title: "ENTRY", style: LineStyle.Solid },
        { price: st.stop_loss, color: "#f43f5e", title: "SL", style: LineStyle.Dashed },
        { price: st.take_profit_1, color: "#10b981", title: "TP1", style: LineStyle.Dashed },
        { price: st.take_profit_2, color: "#34d399", title: "TP2", style: LineStyle.Dashed },
      ];
      ladder.forEach((l, i) => {
        timers.current.push(window.setTimeout(() => {
          if (!series.current) return;
          lines.current.push(series.current.createPriceLine({ price: l.price, color: l.color, lineWidth: 2, lineStyle: l.style, axisLabelVisible: true, title: l.title }));
        }, 350 * (i + 1)));
      });
    }
    s.setMarkers(markers);
  }, [cycle, candles?.length, key]);

  return <div ref={el} className="h-full w-full" data-testid="live-chart" />;
}

export function ChartView() {
  const cycle = useStore((s) => latestCycleFor(s.lastCycle, s.instrument));
  const candles = useStore((s) => s.candles[candleKey(s.chartSource, s.chartTf, s.instrument)]);
  const source = useStore((s) => s.chartSource);
  const tf = useStore((s) => s.chartTf);
  const label = useStore((s) => s.accounts.find((a) => a.id === s.chartSource)?.label);
  const instrument = useStore((s) => s.instrument);
  const empty = candles && candles.length === 0;
  return (
    <div className="flex h-full flex-col gap-3">
      <Glass className="flex min-h-[360px] flex-[1.15] flex-col p-3" glow="none">
        <div className="mb-2 flex flex-wrap items-center gap-3">
          <InstrumentTabs />
          <SourcePicker />
        </div>
        <div className="mb-1 text-[11px] text-slate-500">
          {tf} · {source === "demo" ? "synthetic replay with planted setups" : `${label ?? source} prices`} · dotted lines are mapped liquidity pools
        </div>
        <div className="relative min-h-0 flex-1">
          <LiveChart />
          {empty && (
            <div className="absolute inset-0 flex items-center justify-center text-sm text-slate-400">
              No {instrument} prices from {source === "demo" ? "Demo data" : label ?? source}. Pick another instrument or price source.
            </div>
          )}
        </div>
      </Glass>
      <SweepVisualizer setup={cycle?.setup} candles={candles} height={270} />
    </div>
  );
}
