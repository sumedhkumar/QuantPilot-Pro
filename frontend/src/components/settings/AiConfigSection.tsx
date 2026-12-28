import { useEffect, useState } from "react";
import { useStore } from "../../store/useStore";
import { Glass } from "../Glass";
import { api, post, put } from "../../lib/api";
import { Msg } from "./common";

interface AiProviderItem {
  id: string;
  label: string;
  desc: string;
  models: string[];
  default_model: string;
  default_base_url: string;
  model: string;
  base_url: string;
  timeout_s: number;
  has_key: boolean;
  key_source: "saved" | "env" | "none";
  allow_empty_key: boolean;
}

interface AiConfigResponse {
  ok?: boolean;
  message?: string;
  mode: "auto" | "none";
  active_provider: string;
  active_label: string;
  active_model: string;
  analyst_mode: string;
  providers: AiProviderItem[];
}

export function AiConfigSection() {
  const [cfg, setCfg] = useState<AiConfigResponse | null>(null);
  const [selectedId, setSelectedId] = useState<string>("openai");
  const [baseUrl, setBaseUrl] = useState<string>("");
  const [apiKey, setApiKey] = useState<string>("");
  const [model, setModel] = useState<string>("");
  const [liveModels, setLiveModels] = useState<string[] | null>(null);
  const [customModel, setCustomModel] = useState<boolean>(false);
  const [timeoutS, setTimeoutS] = useState<number>(30);
  const [testPrompt, setTestPrompt] = useState<string>("hi");
  const [testReply, setTestReply] = useState<string>("");
  const [busy, setBusy] = useState<"" | "connect" | "test" | "save" | "mode">("");
  const [connectMsg, setConnectMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [respMsg, setRespMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const pushToast = useStore((s) => s.pushToast);

  const loadSavedModels = async (pid: string, currentModel: string) => {
    try {
      const r = await post<{ ok: boolean; models: string[] }>("/api/ai-config/connect", { provider: pid });
      if (r.ok && r.models.length > 0) {
        setLiveModels(r.models);
        setModel(r.models.includes(currentModel) ? currentModel : r.models[0]);
      }
    } catch { /* ignore */ }
  };

  const syncForm = (data: AiConfigResponse, pid?: string) => {
    const targetId = pid ?? (data.providers.some((p) => p.id === data.active_provider) ? data.active_provider : "openai");
    const p = data.providers.find((x) => x.id === targetId) ?? data.providers[0];
    if (!p) return;
    setSelectedId(p.id);
    setBaseUrl(p.base_url);
    setApiKey("");
    setModel(p.has_key ? p.model : "");
    setLiveModels(null);
    setCustomModel(false);
    setTimeoutS(p.timeout_s || 30);
    if (p.has_key) void loadSavedModels(p.id, p.model);
  };

  useEffect(() => {
    api<AiConfigResponse>("/api/ai-config")
      .then((data) => {
        setCfg(data);
        syncForm(data);
      })
      .catch(() => undefined);
  }, []);

  const selectProvider = (p: AiProviderItem) => {
    setSelectedId(p.id);
    setBaseUrl(p.base_url);
    setApiKey("");
    setModel(p.has_key ? p.model : "");
    setLiveModels(null);
    setCustomModel(false);
    setTimeoutS(p.timeout_s || 30);
    setConnectMsg(null);
    setRespMsg(null);
    setTestReply("");
    if (p.has_key) void loadSavedModels(p.id, p.model);
  };

  const setMode = async (mode: "auto" | "none") => {
    setBusy("mode");
    try {
      const r = await put<AiConfigResponse>("/api/ai-config", { mode });
      if (r.ok) {
        setCfg(r);
        pushToast({
          level: "success",
          title: mode === "none" ? "Rule-based judge active" : "AI judge enabled",
          message: mode === "none" ? "All trades use the deterministic rule-based judge." : `Using ${r.active_label}${r.active_model && r.active_model !== "rules" ? ` (${r.active_model})` : ""}.`,
        });
      }
    } catch { /* toast */ } finally {
      setBusy("");
    }
  };

  const testConnection = async () => {
    setBusy("connect");
    setConnectMsg(null);
    try {
      const r = await post<{ ok: boolean; models: string[]; message: string }>("/api/ai-config/connect", {
        provider: selectedId,
        base_url: baseUrl.trim(),
        api_key: apiKey.trim() || undefined,
      });
      setConnectMsg({ ok: r.ok, text: r.message });
      if (r.ok && r.models.length > 0) {
        setLiveModels(r.models);
        setCustomModel(false);
        if (!r.models.includes(model)) {
          setModel(r.models[0]);
        }
      }
    } catch { /* toast */ } finally {
      setBusy("");
    }
  };

  const testResponse = async () => {
    setBusy("test");
    setRespMsg(null);
    setTestReply("");
    try {
      const r = await post<{ ok: boolean; message: string; reply?: string }>("/api/ai-config/test", {
        provider: selectedId,
        base_url: baseUrl.trim(),
        api_key: apiKey.trim() || undefined,
        model: model.trim(),
        timeout_s: timeoutS,
        prompt: testPrompt.trim() || "hi",
      });
      setRespMsg({ ok: r.ok, text: r.message });
      if (r.ok && r.reply) setTestReply(r.reply);
    } catch { /* toast */ } finally {
      setBusy("");
    }
  };

  const saveProvider = async (clearKey = false) => {
    setBusy("save");
    setRespMsg(null);
    try {
      const r = await put<AiConfigResponse>("/api/ai-config", {
        mode: "auto",
        provider: selectedId,
        api_key: clearKey ? undefined : (apiKey.trim() || undefined),
        clear_key: clearKey,
        model: model.trim(),
        base_url: baseUrl.trim(),
        timeout_s: timeoutS,
        activate: !clearKey,
      });
      if (r.ok) {
        setCfg(r);
        setApiKey("");
        if (clearKey) {
          setModel("");
          setLiveModels(null);
          setCustomModel(false);
        }
        const p = r.providers.find((x) => x.id === selectedId);
        const text = clearKey ? `Cleared saved key for ${p?.label ?? selectedId}.` : `Saved and activated ${r.active_label} (${r.active_model}).`;
        setRespMsg({ ok: true, text });
        pushToast({ level: "success", title: clearKey ? "API key cleared" : "AI configuration saved", message: text });
      } else if (r.message) {
        setRespMsg({ ok: false, text: r.message });
      }
    } catch { /* toast */ } finally {
      setBusy("");
    }
  };

  if (!cfg) return <div className="skeleton h-80 rounded-2xl" />;

  const selected = cfg.providers.find((p) => p.id === selectedId) ?? cfg.providers[0];
  const hasLiveModels = Boolean(liveModels && liveModels.length > 0);
  const modelOptions = liveModels ?? [];
  const isOffline = cfg.mode === "none" || cfg.analyst_mode === "mock";

  return (
    <div className="space-y-3">
      {/* Active status banner */}
      <Glass className="p-4" glow={isOffline ? undefined : "profit"}>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="label">AI Judge Status</div>
            <div className="mt-1 flex flex-wrap items-center gap-2">
              <span className={`inline-block h-2 w-2 rounded-full ${isOffline ? "bg-slate-400" : "bg-emerald-400"}`} />
              <span className="font-display text-sm font-semibold text-white">
                {cfg.mode === "none"
                  ? "Rule-based judge (AI disabled)"
                  : cfg.analyst_mode === "mock"
                    ? "Rule-based fallback (no AI key configured)"
                    : `${cfg.active_label} · ${cfg.active_model}`}
              </span>
              <span className={`chip text-[10px] ${isOffline ? "border-white/15 text-slate-400" : "border-profit/50 text-emerald-300"}`}>
                {cfg.mode === "none" ? "OFFLINE" : cfg.analyst_mode === "mock" ? "FALLBACK" : "ACTIVE"}
              </span>
            </div>
          </div>
          <div className="inline-flex items-center gap-1 rounded-xl border border-white/10 bg-black/30 p-1" role="group" aria-label="AI judge mode">
            <button
              type="button"
              disabled={busy === "mode"}
              onClick={() => setMode("auto")}
              className={`rounded-lg px-3 py-1 text-[11.5px] font-semibold transition-colors ${
                cfg.mode === "auto" ? "border border-cyan-400/60 bg-cyan-500/20 text-cyan-200 shadow-sm" : "border border-transparent text-slate-400 hover:text-slate-200"
              }`}
            >
              Auto (AI + Fallback)
            </button>
            <button
              type="button"
              disabled={busy === "mode"}
              onClick={() => setMode("none")}
              className={`rounded-lg px-3 py-1 text-[11.5px] font-semibold transition-colors ${
                cfg.mode === "none" ? "border border-cyan-400/60 bg-cyan-500/20 text-cyan-200 shadow-sm" : "border border-transparent text-slate-400 hover:text-slate-200"
              }`}
            >
              Rule-based only
            </button>
          </div>
        </div>
      </Glass>

      {/* Provider cards */}
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4">
        {cfg.providers.map((p) => {
          const isSelected = p.id === selectedId;
          const isActive = cfg.mode === "auto" && cfg.analyst_mode === p.id;
          const badge = isActive
            ? { text: "ACTIVE", cls: "border-profit/50 text-emerald-300" }
            : p.key_source === "saved"
              ? { text: "KEY SAVED", cls: "border-cyan-neon/50 text-cyan-200" }
              : p.key_source === "env"
                ? { text: "FROM .ENV", cls: "border-violet-neon/50 text-violet-200" }
                : { text: "NOT SET", cls: "border-white/15 text-slate-400" };
          return (
            <button
              key={p.id}
              type="button"
              onClick={() => selectProvider(p)}
              className={`rounded-xl border p-2.5 text-left transition-colors ${
                isSelected ? "border-cyan-400/60 bg-cyan-500/10" : "border-white/10 bg-black/20 hover:bg-white/[0.04]"
              }`}
            >
              <div className="flex items-center justify-between gap-1.5">
                <span className="truncate font-display text-xs font-semibold text-white">{p.label}</span>
                <span className={`chip shrink-0 px-1.5 py-0.5 text-[9.5px] ${badge.cls}`}>{badge.text}</span>
              </div>
              <div className="mt-0.5 truncate text-[10.5px] text-slate-400">{p.desc}</div>
            </button>
          );
        })}
      </div>

      {/* Selected provider form */}
      {selected && (
        <Glass className="p-4" title={`${selected.label} configuration`}>
          <p className="mt-1 text-[11.5px] text-slate-400">
            Enter the Base URL and API Key, then click <strong>Test Connection</strong> to load available models.
          </p>

          {/* 1. Base URL, 2. API Key, 3. Test Connection */}
          <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
            <label className="text-[11.5px] text-slate-400">
              <span>1. Base URL</span>
              <input
                type="text"
                className="input mt-1 py-1.5"
                value={baseUrl}
                placeholder={selected.default_base_url}
                onChange={(e) => setBaseUrl(e.target.value)}
              />
            </label>

            <label className="text-[11.5px] text-slate-400">
              <span>2. API Key {selected.allow_empty_key ? "(optional for local)" : ""}</span>
              <div className="mt-1 flex gap-1.5">
                <input
                  type="password"
                  className="input py-1.5"
                  value={apiKey}
                  placeholder={selected.has_key ? `Saved (${selected.key_source}) — leave blank to keep` : "Paste API key…"}
                  onChange={(e) => setApiKey(e.target.value)}
                />
                <button
                  type="button"
                  disabled={!!busy}
                  onClick={testConnection}
                  className="btn-primary shrink-0 px-3 py-1.5 text-xs"
                >
                  {busy === "connect" ? "Testing…" : "3. Test Connection"}
                </button>
                {selected.key_source === "saved" && (
                  <button
                    type="button"
                    disabled={!!busy}
                    onClick={() => saveProvider(true)}
                    className="btn-ghost shrink-0 px-2.5 py-1.5 text-xs text-rose-300"
                  >
                    Clear
                  </button>
                )}
              </div>
            </label>
          </div>

          <Msg m={connectMsg} />

          {/* Model & Timeout */}
          <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
            <label className="text-[11.5px] text-slate-400">
              <span className="flex items-center justify-between gap-2">
                <span>Model</span>
                {liveModels && <span className="text-[10.5px] text-emerald-300">{liveModels.length} live models loaded</span>}
              </span>
              <div className="mt-1 flex gap-1.5">
                {!customModel ? (
                  <select
                    className="input py-1.5 disabled:opacity-40"
                    disabled={!hasLiveModels}
                    value={hasLiveModels && modelOptions.includes(model) ? model : ""}
                    onChange={(e) => {
                      if (e.target.value === "__custom__") {
                        setCustomModel(true);
                      } else {
                        setModel(e.target.value);
                      }
                    }}
                  >
                    {!hasLiveModels ? (
                      <option value="">Test connection to load models…</option>
                    ) : (
                      <>
                        {modelOptions.map((m) => (
                          <option key={m} value={m}>{m}</option>
                        ))}
                        <option value="__custom__">Custom model ID…</option>
                      </>
                    )}
                  </select>
                ) : (
                  <>
                    <input
                      type="text"
                      className="input py-1.5 disabled:opacity-40"
                      disabled={!hasLiveModels}
                      value={model}
                      placeholder={selected.default_model}
                      onChange={(e) => setModel(e.target.value)}
                    />
                    <button type="button" disabled={!hasLiveModels} onClick={() => { setCustomModel(false); setModel(modelOptions[0] ?? ""); }} className="btn-ghost shrink-0 px-2.5 py-1.5 text-xs disabled:opacity-40">
                      List
                    </button>
                  </>
                )}
              </div>
            </label>

            <label className="text-[11.5px] text-slate-400">
              <span>Timeout (seconds)</span>
              <input
                type="number"
                min={1}
                max={300}
                className="input mt-1 py-1.5"
                value={timeoutS}
                onChange={(e) => setTimeoutS(Number(e.target.value) || 30)}
              />
            </label>
          </div>

          {/* Test AI Response */}
          <div className="mt-4 rounded-xl border border-white/10 bg-black/20 p-3">
            <div className="label mb-1.5">Test AI Response</div>
            <div className="flex flex-wrap items-center gap-2">
              <input
                type="text"
                className="input flex-1 py-1.5"
                value={testPrompt}
                placeholder="Type a message (e.g. hi)"
                onChange={(e) => setTestPrompt(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter" && !busy) void testResponse(); }}
              />
              <button type="button" disabled={!!busy || !model.trim()} onClick={testResponse} className="btn-ghost shrink-0 px-3.5 py-1.5 text-xs disabled:opacity-40">
                {busy === "test" ? "Sending…" : "Test Response"}
              </button>
              <button type="button" disabled={!!busy || !model.trim()} onClick={() => saveProvider(false)} className="btn-primary shrink-0 px-4 py-1.5 text-xs disabled:opacity-40">
                {busy === "save" ? "Saving…" : "Save & Activate"}
              </button>
            </div>
            <Msg m={respMsg} />
            {testReply && (
              <div className="mt-2 rounded-lg border border-white/10 bg-black/30 p-2.5 text-[12px] text-slate-200">
                <span className="mr-1.5 text-[10.5px] font-semibold uppercase tracking-wider text-cyan-300">AI Reply:</span>
                {testReply}
              </div>
            )}
          </div>
        </Glass>
      )}
    </div>
  );
}
