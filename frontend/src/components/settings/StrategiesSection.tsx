import { useEffect, useMemo, useState } from "react";
import { useStore } from "../../store/useStore";
import { Glass } from "../Glass";
import { api, del, patch, put } from "../../lib/api";
import { registerDigits, usd } from "../../lib/format";
import type { DeploymentInfo, InstrumentEntry, StrategyInfo } from "../../lib/types";
import { requestSwitch } from "../SwitchStrategyModal";
import { Modal, Msg, Tip, useDebounced } from "./common";

const CLASS_LABEL: Record<string, string> = { forex: "Forex", metal: "Metals", crypto: "Crypto", index: "Indices", other: "Other" };

/** Searchable multi-select of the account's instruments; ones the strategy can't trade are greyed with the reason. */
export function InstrumentPicker({ account, strategy, value, onChange }: { account: string; strategy: string; value: string[]; onChange: (v: string[]) => void }) {
  const [rows, setRows] = useState<InstrumentEntry[] | null>(null);
  const [q, setQ] = useState("");
  const [showAll, setShowAll] = useState(false);
  useEffect(() => {
    if (!account || !strategy) return;
    setRows(null);
    api<{ ok: boolean; instruments: InstrumentEntry[] }>(`/api/instruments?account=${encodeURIComponent(account)}&strategy=${encodeURIComponent(strategy)}`)
      .then((r) => { setRows(r.instruments ?? []); registerDigits(r.instruments ?? []); })
      .catch(() => setRows([]));
  }, [account, strategy]);
  const filtered = useMemo(() => (rows ?? []).filter((r) => (showAll || r.allowed) &&
    (!q || `${r.canonical} ${r.symbol} ${r.description}`.toLowerCase().includes(q.toLowerCase()))), [rows, q, showAll]);
  const allowedCount = (rows ?? []).filter((r) => r.allowed).length;
  const toggle = (c: string) => onChange(value.includes(c) ? value.filter((x) => x !== c) : [...value, c]);
  return (
    <div>
      <div className="flex items-center gap-2">
        <input className="input py-1.5 text-xs" placeholder="Search pairs and tokens…" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search instruments" />
        <label className="flex items-center gap-1.5 whitespace-nowrap text-[11px] text-slate-400">
          <input type="checkbox" checked={showAll} onChange={(e) => setShowAll(e.target.checked)} /> show unsupported
        </label>
      </div>
      <div className="mt-2 max-h-64 overflow-y-auto rounded-xl border border-white/10 bg-black/20 p-1">
        {rows === null && <div className="space-y-1.5 p-2">{[0, 1, 2].map((i) => <div key={i} className="skeleton h-5 rounded" />)}</div>}
        {rows && !filtered.length && <p className="p-3 text-center text-[12px] text-slate-500">{allowedCount ? "No match." : "This account offers none of the instruments this strategy trades."}</p>}
        {["forex", "metal", "crypto", "index", "other"].map((cls) => {
          const list = filtered.filter((r) => r.asset_class === cls);
          if (!list.length) return null;
          return (
            <div key={cls}>
              <div className="px-2 pb-0.5 pt-1.5 text-[10px] uppercase tracking-widest text-slate-500">{CLASS_LABEL[cls]}</div>
              {list.map((r) => (
                <label key={r.canonical} title={r.allowed ? r.description : r.reason}
                  className={`flex items-center gap-2 rounded-md px-2 py-1 text-[12px] ${r.allowed ? "cursor-pointer hover:bg-white/5" : "opacity-45"}`}>
                  <input type="checkbox" disabled={!r.allowed} checked={value.includes(r.canonical)} onChange={() => toggle(r.canonical)} className="accent-cyan-400" />
                  <span className="w-20 font-semibold text-white">{r.canonical}</span>
                  <span className="truncate text-slate-400">{r.description}</span>
                  {r.symbol !== r.canonical && <span className="ml-auto font-mono text-[10px] text-slate-500">{r.symbol}</span>}
                  {!r.allowed && <span className="ml-auto text-[10px] text-slate-500">{r.reason}</span>}
                </label>
              ))}
            </div>
          );
        })}
      </div>
      <div className="mt-1 text-[11px] text-slate-500">{value.length ? `Selected: ${value.join(", ")}` : "Pick at least one."}</div>
    </div>
  );
}

function ParamSliders({ strat, vals, onChange, beginner }: { strat: StrategyInfo; vals: Record<string, number>; onChange: (v: Record<string, number>) => void; beginner: boolean }) {
  const specs = Object.entries(strat.params).filter(([, sp]) => !beginner || sp.basic);
  if (!specs.length) return <p className="text-[12px] text-slate-500">This strategy has no adjustable settings{beginner ? " in Beginner mode" : ""}.</p>;
  return (
    <div className="grid grid-cols-1 gap-x-6 gap-y-3 md:grid-cols-2">
      {specs.map(([k, sp]) => (
        <label key={k} className="text-[11.5px] text-slate-400">
          <span className="flex items-center justify-between">
            <span className="flex items-center">{sp.label}{sp.help && <Tip text={sp.help} />}</span>
            <span className="num text-cyan-200">{vals[k] ?? sp.default}</span>
          </span>
          <input type="range" min={sp.min} max={sp.max} step={sp.step} value={vals[k] ?? sp.default}
            onChange={(e) => onChange({ ...vals, [k]: Number(e.target.value) })} className="mt-1 w-full accent-cyan-400" />
        </label>
      ))}
    </div>
  );
}

/** Segmented Fixed / Dynamic lot size toggle matching the strategy card header design. */
function LotSizeToggle({
  mode,
  lot,
  disabled,
  onChange,
}: {
  mode: "fixed" | "dynamic";
  lot: number;
  disabled?: boolean;
  onChange: (nextMode: "fixed" | "dynamic", nextLot: number) => void;
}) {
  const [draft, setDraft] = useState(String(lot));
  useEffect(() => { setDraft(String(lot)); }, [lot]);

  const commitLot = () => {
    const parsed = Number(draft);
    if (!Number.isFinite(parsed) || parsed <= 0 || parsed > 1000) {
      setDraft(String(lot));
      useStore.getState().pushToast({ level: "warning", title: "Invalid lot size", message: "Enter a lot size between 0.0001 and 1000." });
      return;
    }
    if (parsed !== lot) onChange("fixed", parsed);
  };

  return (
    <div
      className="inline-flex items-center gap-1 rounded-xl border border-white/10 bg-black/30 p-1"
      role="group"
      aria-label="Lot sizing mode"
    >
      <button
        type="button"
        disabled={disabled}
        aria-pressed={mode === "fixed"}
        onClick={() => onChange("fixed", lot > 0 ? lot : 0.01)}
        className={`rounded-lg px-3 py-1 text-[11.5px] font-semibold transition-colors disabled:opacity-40 ${
          mode === "fixed"
            ? "border border-cyan-400/60 bg-cyan-500/20 text-cyan-200 shadow-sm"
            : "border border-transparent text-slate-400 hover:text-slate-200"
        }`}
      >
        Fixed
      </button>
      {mode === "fixed" && (
        <input
          type="number"
          min={0.0001}
          max={1000}
          step={0.01}
          disabled={disabled}
          value={draft}
          aria-label="Fixed lot size"
          onChange={(e) => setDraft(e.target.value)}
          onBlur={commitLot}
          onKeyDown={(e) => { if (e.key === "Enter") (e.target as HTMLInputElement).blur(); }}
          className="num w-[76px] rounded-lg border border-white/15 bg-black/40 px-2 py-1 text-[11.5px] text-white outline-none focus:border-cyan-400/60 disabled:opacity-40"
        />
      )}
      <button
        type="button"
        disabled={disabled}
        aria-pressed={mode === "dynamic"}
        onClick={() => onChange("dynamic", lot > 0 ? lot : 0.01)}
        className={`rounded-lg px-3 py-1 text-[11.5px] font-semibold transition-colors disabled:opacity-40 ${
          mode === "dynamic"
            ? "border border-cyan-400/60 bg-cyan-500/20 text-cyan-200 shadow-sm"
            : "border border-transparent text-slate-400 hover:text-slate-200"
        }`}
      >
        Dynamic
      </button>
    </div>
  );
}

function OrderCommentInput({
  value,
  defaultValue,
  disabled,
  showLabel = true,
  onCommit,
}: {
  value: string;
  defaultValue: string;
  disabled?: boolean;
  showLabel?: boolean;
  onCommit: (next: string) => void;
}) {
  const [draft, setDraft] = useState(value);
  useEffect(() => { setDraft(value); }, [value]);

  const commit = () => {
    const next = draft.trim() || defaultValue;
    setDraft(next);
    if (next !== value) onCommit(next);
  };

  return (
    <label className="inline-flex items-center gap-1.5 rounded-xl border border-white/10 bg-black/30 px-2.5 py-1 focus-within:border-cyan-400/60">
      {showLabel && <span className="text-[10px] font-semibold uppercase tracking-wider text-slate-400">Comment</span>}
      <input
        type="text"
        maxLength={64}
        disabled={disabled}
        value={draft}
        placeholder={defaultValue}
        aria-label="Order comment"
        title="Order comment (defaults to QP_<Strategy Name>; MT5 truncates to 26 chars)"
        onChange={(e) => setDraft(e.target.value)}
        onBlur={commit}
        onKeyDown={(e) => { if (e.key === "Enter") (e.target as HTMLInputElement).blur(); }}
        className="w-40 bg-transparent py-0.5 text-[11.5px] text-slate-100 placeholder:text-slate-500 outline-none disabled:opacity-40"
      />
    </label>
  );
}

function MagicNumberInput({
  value,
  disabled,
  showLabel = true,
  onCommit,
}: {
  value: number;
  disabled?: boolean;
  showLabel?: boolean;
  onCommit: (next: number) => void;
}) {
  const [draft, setDraft] = useState(String(value));
  useEffect(() => { setDraft(String(value)); }, [value]);

  const commit = () => {
    const parsed = Math.trunc(Number(draft));
    if (!Number.isFinite(parsed) || parsed < 1 || parsed > 2147483647) {
      setDraft(String(value));
      useStore.getState().pushToast({ level: "warning", title: "Invalid magic number", message: "Enter a whole number between 1 and 2147483647." });
      return;
    }
    setDraft(String(parsed));
    if (parsed !== value) onCommit(parsed);
  };

  return (
    <label className="inline-flex items-center gap-1.5 rounded-xl border border-white/10 bg-black/30 px-2.5 py-1 focus-within:border-cyan-400/60">
      {showLabel && <span className="text-[10px] font-semibold uppercase tracking-wider text-slate-400">Magic</span>}
      <input
        type="number"
        min={1}
        max={2147483647}
        step={1}
        disabled={disabled}
        value={draft}
        placeholder="20260101"
        aria-label="Magic number"
        title="MT5 Magic number (identifies which strategy/EA placed the order)"
        onChange={(e) => setDraft(e.target.value)}
        onBlur={commit}
        onKeyDown={(e) => { if (e.key === "Enter") (e.target as HTMLInputElement).blur(); }}
        className="num w-20 bg-transparent py-0.5 text-[11.5px] text-slate-100 placeholder:text-slate-500 outline-none disabled:opacity-40"
      />
    </label>
  );
}

function numericParams(params: Record<string, number | string>, strat?: StrategyInfo): Record<string, number> {
  const out: Record<string, number> = {};
  for (const [k, v] of Object.entries(params)) {
    if (k === "lot_mode" || k === "fixed_lot" || k === "order_comment" || k === "magic_number") continue;
    if (!strat || k in strat.params) out[k] = Number(v);
  }
  return out;
}

/** Activate a strategy: strategy → account → instruments → settings → activate. */
export function DeploymentDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const strategies = useStore((s) => s.strategyInfo);
  const accounts = useStore((s) => s.accounts);
  const deployments = useStore((s) => s.deployments);
  const beginner = useStore((s) => s.beginner);
  const [step, setStep] = useState(0);
  const [strategy, setStrategy] = useState("");
  const [account, setAccount] = useState("");
  const [instruments, setInstruments] = useState<string[]>([]);
  const [vals, setVals] = useState<Record<string, number>>({});
  const [lotMode, setLotMode] = useState<"fixed" | "dynamic">("dynamic");
  const [fixedLot, setFixedLot] = useState<number>(0.01);
  const [orderComment, setOrderComment] = useState<string>("");
  const [magicNumber, setMagicNumber] = useState<number>(20260101);
  const [errors, setErrors] = useState<string[]>([]);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const strat = strategies.find((s) => s.key === strategy);
  const acc = accounts.find((a) => a.id === account);
  useEffect(() => {
    if (!open) return;
    setStep(0); setStrategy(""); setAccount((accounts.find((a) => a.enabled && a.broker === "paper") ?? accounts.find((a) => a.enabled))?.id ?? ""); setInstruments([]); setVals({}); setLotMode("dynamic"); setFixedLot(0.01); setOrderComment(""); setMagicNumber(20260101); setErrors([]); setMsg(null);
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { if (strat) { setVals(strat.values); setOrderComment(`QP_${strat.label}`); } setInstruments([]); }, [strategy]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { setInstruments([]); }, [account]);
  const dv = useDebounced(vals, 300);
  useEffect(() => {
    if (!strat || step < 3) return;
    put<{ ok: boolean; errors: string[] }>("/api/settings", { strategy: strat.key, params: dv, validate_only: true }).then((x) => setErrors(x.errors)).catch(() => undefined);
  }, [dv, step]); // eslint-disable-line react-hooks/exhaustive-deps

  const sameAccountActive = deployments.filter((d) => d.status === "active" && d.account_id === account);
  const activate = (stopOthers: boolean) => {
    if (!strat || !acc) return;
    onClose();
    requestSwitch({
      stop: stopOthers ? sameAccountActive.map((d) => d.id) : [],
      start: { strategy: strat.key, account_id: acc.id, instruments, params: { ...vals, lot_mode: lotMode, fixed_lot: fixedLot, order_comment: orderComment.trim() || `QP_${strat.label}`, magic_number: magicNumber } },
      title: stopOthers ? "Switch strategy" : `Activate ${strat.label}`,
    });
  };
  const steps = ["Strategy", "Account", "Instruments", "Settings"];
  const canNext = [!!strat, !!acc && acc.enabled && !(strat?.demo_only && acc.real_money), instruments.length > 0, errors.length === 0][step];

  return (
    <Modal open={open} onClose={onClose} title="Activate a strategy" width={680}>
      <ol className="mb-3 flex gap-1.5 text-[11px]">
        {steps.map((s, i) => (
          <li key={s} className={`rounded-full border px-2.5 py-0.5 ${i === step ? "border-cyan-400/60 bg-cyan-500/10 text-white" : i < step ? "border-profit/40 text-emerald-300" : "border-white/10 text-slate-500"}`}>
            {i + 1}. {s}
          </li>
        ))}
      </ol>
      {step === 0 && (
        <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
          {strategies.map((x) => (
            <button key={x.key} onClick={() => setStrategy(x.key)}
              className={`rounded-xl border p-3 text-left ${strategy === x.key ? "border-cyan-400/60 bg-cyan-500/10" : "border-white/10 hover:bg-white/[0.04]"}`}>
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-semibold text-white">{x.label}</span>
                <span className="chip whitespace-nowrap border-white/15 text-[10px] text-slate-300">{x.timeframe}</span>
              </div>
              <div className="mt-1 text-[11px] leading-snug text-slate-400">{x.description}</div>
              <div className="mt-1 text-[10.5px] text-slate-500">Trades: {x.instruments.length ? x.instruments.join(", ") : x.asset_classes.map((c) => CLASS_LABEL[c] ?? c).join(", ")}</div>
              {x.demo_only && <div className="mt-1 text-[11px] font-semibold text-amber-200">Demo/paper accounts only.</div>}
            </button>
          ))}
        </div>
      )}
      {step === 1 && (
        <div className="space-y-1.5">
          {accounts.map((a) => {
            const blocked = !a.enabled ? "Disabled" : strat?.demo_only && a.real_money ? "Real-money account: this strategy is demo-only" : "";
            return (
              <button key={a.id} disabled={!!blocked} onClick={() => setAccount(a.id)}
                className={`flex w-full items-center gap-3 rounded-xl border p-3 text-left text-[12.5px] disabled:opacity-40 ${account === a.id ? "border-cyan-400/60 bg-cyan-500/10" : "border-white/10 hover:bg-white/[0.04]"}`}>
                <span className="font-semibold text-white">{a.label}</span>
                <span className="text-slate-500">{a.broker_label}{a.broker === "paper" ? ` · ${a.data_label}` : ""}</span>
                <span className="chip text-[10px] text-slate-300">{a.env_label}</span>
                <span className="ml-auto text-[11px] text-slate-500">{blocked || (a.ready ? "ready" : a.ready_reason)}</span>
              </button>
            );
          })}
          {acc && acc.broker !== "paper" && !acc.armed && (
            <p className="text-[11.5px] text-amber-200">Activating turns auto-trading on for {acc.label} ({acc.env_label} account).</p>
          )}
          {acc && !acc.caps.can_short && <p className="text-[11.5px] text-slate-400">{acc.broker_label} is long-only here: SHORT setups will be vetoed.</p>}
        </div>
      )}
      {step === 2 && strat && acc && <InstrumentPicker account={acc.id} strategy={strat.key} value={instruments} onChange={setInstruments} />}
      {step === 3 && strat && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-white/10 bg-black/20 px-3 py-2">
            <div>
              <div className="text-[12px] font-semibold text-white">Lot size</div>
              <div className="text-[11px] text-slate-400">
                {lotMode === "fixed" ? `Always trade ${fixedLot} lot${fixedLot === 1 ? "" : "s"} (subject to AEGIS max risk).` : "Calculated automatically from AEGIS risk per trade."}
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <LotSizeToggle mode={lotMode} lot={fixedLot} onChange={(m, l) => { setLotMode(m); setFixedLot(l); }} />
              <MagicNumberInput value={magicNumber} onCommit={setMagicNumber} />
              <OrderCommentInput value={orderComment || `QP_${strat.label}`} defaultValue={`QP_${strat.label}`} onCommit={setOrderComment} />
            </div>
          </div>
          <ParamSliders strat={strat} vals={vals} onChange={setVals} beginner={beginner} />
          {errors.length > 0 && <ul className="mt-2 space-y-1 rounded-lg border border-loss/40 bg-loss/10 p-2.5 text-[12px] text-rose-200">{errors.map((e) => <li key={e}>• {e}</li>)}</ul>}
          <p className="mt-3 text-[11.5px] text-slate-400">AEGIS limits (risk per trade, daily drawdown, max open trades) are shared by every strategy on {acc?.label}, so a second strategy never adds risk on top.</p>
        </div>
      )}
      <Msg m={msg} />
      <div className="mt-4 flex flex-wrap justify-end gap-2">
        {step > 0 && <button className="btn-ghost px-4 py-1.5 text-xs" onClick={() => setStep(step - 1)}>Back</button>}
        {step < 3 && <button className="btn-primary px-4 py-1.5 text-xs" disabled={!canNext} onClick={() => setStep(step + 1)}>Next</button>}
        {step === 3 && (
          <>
            {sameAccountActive.length > 0 && (
              <button className="btn-ghost px-4 py-1.5 text-xs" disabled={!canNext} onClick={() => activate(true)}
                title={`Stops ${sameAccountActive.map((d) => d.strategy_label).join(", ")} first`}>Switch (stop the others on this account)</button>
            )}
            <button className="btn-primary px-4 py-1.5 text-xs" disabled={!canNext} onClick={() => activate(false)}>
              {sameAccountActive.length ? "Run alongside" : "Activate"}
            </button>
          </>
        )}
      </div>
    </Modal>
  );
}

function DeploymentCard({ d }: { d: DeploymentInfo }) {
  const strat = useStore((s) => s.strategyInfo.find((x) => x.key === d.strategy));
  const beginner = useStore((s) => s.beginner);
  const openCount = useStore((s) => s.positions.filter((p) => p.deployment_id === d.id).length);
  const lotMode: "fixed" | "dynamic" = d.params.lot_mode === "fixed" ? "fixed" : "dynamic";
  const fixedLot = typeof d.params.fixed_lot === "number" && d.params.fixed_lot > 0 ? d.params.fixed_lot : 0.01;
  const defaultComment = `QP_${d.strategy_label}`;
  const orderComment = typeof d.params.order_comment === "string" && d.params.order_comment.trim() ? d.params.order_comment : defaultComment;
  const magicNumber = typeof d.params.magic_number === "number" && d.params.magic_number > 0 ? d.params.magic_number : 20260101;
  const [open, setOpen] = useState(false);
  const [vals, setVals] = useState<Record<string, number>>(() => numericParams(d.params, strat));
  const [instruments, setInstruments] = useState<string[]>(d.instruments);
  const [errors, setErrors] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [savingLot, setSavingLot] = useState(false);
  const baseParams = numericParams(d.params, strat);
  const pKey = JSON.stringify(baseParams);
  const iKey = d.instruments.join(",");
  useEffect(() => { setVals(numericParams(d.params, strat)); setInstruments(d.instruments); setErrors([]); }, [pKey, iKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const dv = useDebounced(vals, 300);
  useEffect(() => {
    if (!open || JSON.stringify(dv) === pKey) return;
    put<{ ok: boolean; errors: string[] }>("/api/settings", { strategy: d.strategy, params: dv, validate_only: true }).then((x) => setErrors(x.errors)).catch(() => undefined);
  }, [dv]); // eslint-disable-line react-hooks/exhaustive-deps
  const dirty = JSON.stringify(vals) !== pKey || instruments.join(",") !== iKey;
  const saveLot = async (nextMode: "fixed" | "dynamic", nextLot: number) => {
    setSavingLot(true);
    try {
      const r = await patch<{ ok: boolean; message?: string }>(`/api/deployments/${d.id}`, {
        params: { ...d.params, lot_mode: nextMode, fixed_lot: nextLot, order_comment: orderComment, magic_number: magicNumber },
      });
      useStore.getState().pushToast({
        level: r.ok ? "success" : "warning",
        title: r.ok ? `${d.strategy_label}: lot size updated` : "Not saved",
        message: r.ok
          ? (nextMode === "fixed" ? `Fixed ${nextLot} lot${nextLot === 1 ? "" : "s"} from the next ${d.timeframe} close.` : `Dynamic (AEGIS risk %) from the next ${d.timeframe} close.`)
          : (r.message ?? "Could not update lot size."),
      });
    } catch { /* toast */ } finally { setSavingLot(false); }
  };
  const saveComment = async (nextComment: string) => {
    setSavingLot(true);
    try {
      const r = await patch<{ ok: boolean; message?: string }>(`/api/deployments/${d.id}`, {
        params: { ...d.params, lot_mode: lotMode, fixed_lot: fixedLot, order_comment: nextComment, magic_number: magicNumber },
      });
      useStore.getState().pushToast({
        level: r.ok ? "success" : "warning",
        title: r.ok ? `${d.strategy_label}: comment updated` : "Not saved",
        message: r.ok ? `Order comment set to "${nextComment}".` : (r.message ?? "Could not update comment."),
      });
    } catch { /* toast */ } finally { setSavingLot(false); }
  };
  const saveMagic = async (nextMagic: number) => {
    setSavingLot(true);
    try {
      const r = await patch<{ ok: boolean; message?: string }>(`/api/deployments/${d.id}`, {
        params: { ...d.params, lot_mode: lotMode, fixed_lot: fixedLot, order_comment: orderComment, magic_number: nextMagic },
      });
      useStore.getState().pushToast({
        level: r.ok ? "success" : "warning",
        title: r.ok ? `${d.strategy_label}: magic number updated` : "Not saved",
        message: r.ok ? `MT5 magic number set to ${nextMagic}.` : (r.message ?? "Could not update magic number."),
      });
    } catch { /* toast */ } finally { setSavingLot(false); }
  };
  const save = async () => {
    setSaving(true);
    try {
      const r = await patch<{ ok: boolean; message?: string }>(`/api/deployments/${d.id}`, {
        params: { ...vals, lot_mode: lotMode, fixed_lot: fixedLot, order_comment: orderComment, magic_number: magicNumber },
        instruments,
      });
      useStore.getState().pushToast({ level: r.ok ? "success" : "warning", title: r.ok ? `${d.strategy_label}: saved` : "Not saved",
        message: r.message ?? `Used from the next ${d.timeframe} close.` });
      if (!r.ok && r.message) setErrors([r.message]);
    } catch { /* toast */ } finally { setSaving(false); }
  };
  const remove = async () => {
    if (!window.confirm(`Delete ${d.strategy_label} on ${d.account_label}? Its open trades keep running to SL/TP.`)) return;
    const r = await del<{ ok: boolean; message?: string }>(`/api/deployments/${d.id}`);
    if (!r.ok) useStore.getState().pushToast({ level: "warning", title: "Not deleted", message: r.message ?? "" });
  };
  const tone = d.state === "running" ? "border-profit/50 text-emerald-300" : d.state === "paused" ? "border-warn/50 text-amber-200" : "border-white/15 text-slate-400";
  return (
    <Glass className="p-4" glow={d.state === "running" ? (d.demo_only ? "violet" : "profit") : undefined}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-display text-sm font-semibold text-white">{d.strategy_label}</span>
        <span className={`chip text-[10px] ${tone}`} title={d.state_reason}>{d.state.toUpperCase()}</span>
        <span className="chip border-white/15 text-[10px] text-slate-300">{d.timeframe}</span>
        <span className="text-[11.5px] text-slate-400">on {d.account_label}</span>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <LotSizeToggle mode={lotMode} lot={fixedLot} disabled={savingLot} onChange={saveLot} />
          <MagicNumberInput value={magicNumber} disabled={savingLot} onCommit={saveMagic} />
          <OrderCommentInput value={orderComment} defaultValue={defaultComment} disabled={savingLot} onCommit={saveComment} />
          <span className={`num ml-1 text-sm ${d.today_pnl >= 0 ? "text-profit" : "text-loss"}`} title="Today's P/L (closed + open)">{d.today_pnl >= 0 ? "+" : ""}{usd(d.today_pnl)}</span>
        </div>
      </div>
      <div className="mt-1.5 text-[11.5px] text-slate-400">
        {d.instruments.join(", ")} · {openCount} open trade{openCount === 1 ? "" : "s"}
        {d.state === "paused" && d.state_reason && <span className="text-amber-200"> · {d.state_reason}</span>}
      </div>
      <div className="mt-3 flex flex-wrap gap-1.5">
        {d.status === "active"
          ? <button className="btn-ghost px-3 py-1 text-[11px]" onClick={() => requestSwitch({ stop: [d.id] })}>Stop</button>
          : <button className="btn-primary px-3 py-1 text-[11px]" onClick={() => requestSwitch({ stop: [], startId: d.id })}>Start</button>}
        <button className="btn-ghost px-3 py-1 text-[11px]" onClick={() => setOpen(!open)}>{open ? "Hide settings" : "Settings & instruments"}</button>
        {d.status !== "active" && <button className="btn-ghost px-3 py-1 text-[11px] text-rose-300" onClick={remove}>Delete</button>}
      </div>
      {open && strat && (
        <div className="mt-3 space-y-3 border-t border-white/[0.06] pt-3">
          <div>
            <div className="label mb-1">Order &amp; Execution</div>
            <div className="grid grid-cols-1 gap-3 rounded-xl border border-white/10 bg-black/20 p-3 md:grid-cols-3">
              <div>
                <div className="mb-1 text-[11px] text-slate-400">Lot size</div>
                <LotSizeToggle mode={lotMode} lot={fixedLot} disabled={savingLot} onChange={saveLot} />
              </div>
              <div>
                <div className="mb-1 text-[11px] text-slate-400">Magic number</div>
                <MagicNumberInput value={magicNumber} showLabel={false} disabled={savingLot} onCommit={saveMagic} />
              </div>
              <div>
                <div className="mb-1 text-[11px] text-slate-400">Order comment</div>
                <OrderCommentInput value={orderComment} defaultValue={defaultComment} showLabel={false} disabled={savingLot} onCommit={saveComment} />
              </div>
            </div>
          </div>
          <div>
            <div className="label mb-1">Instruments</div>
            <InstrumentPicker account={d.account_id} strategy={d.strategy} value={instruments} onChange={setInstruments} />
          </div>
          <div>
            <div className="label mb-1">Settings</div>
            <ParamSliders strat={strat} vals={vals} onChange={setVals} beginner={beginner} />
          </div>
          {errors.length > 0 && <ul className="space-y-1 rounded-lg border border-loss/40 bg-loss/10 p-2.5 text-[12px] text-rose-200">{errors.map((e) => <li key={e}>• {e}</li>)}</ul>}
          <div className="flex justify-end gap-2">
            {dirty && <button className="btn-ghost px-3 py-1.5 text-xs" onClick={() => { setVals(numericParams(d.params, strat)); setInstruments(d.instruments); setErrors([]); }}>Revert</button>}
            <button className="btn-primary px-4 py-1.5 text-xs" disabled={!dirty || saving || errors.length > 0 || !instruments.length} onClick={save}>{saving ? "Saving…" : "Save"}</button>
          </div>
        </div>
      )}
    </Glass>
  );
}

export function StrategiesSection() {
  const deployments = useStore((s) => s.deployments);
  const [open, setOpen] = useState(false);
  const sorted = [...deployments].sort((a, b) => Number(b.status === "active") - Number(a.status === "active"));
  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-3">
        <p className="text-[12.5px] text-slate-400">Strategies run side by side, each on its own account and instruments. Stopping or switching always asks what to do with its open trades.</p>
        <button className="btn-primary whitespace-nowrap px-4 py-1.5 text-xs" onClick={() => setOpen(true)}>＋ Activate strategy</button>
      </div>
      {sorted.map((d) => <DeploymentCard key={d.id} d={d} />)}
      {!deployments.length && <Glass className="p-8 text-center text-sm text-slate-400">No strategy yet. Press “Activate strategy” to start one.</Glass>}
      <DeploymentDialog open={open} onClose={() => setOpen(false)} />
    </div>
  );
}
