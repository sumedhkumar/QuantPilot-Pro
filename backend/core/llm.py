"""Provider-neutral LLM layer for the AI judge (Analyst) and the daily review.

* OpenAI-compatible ``/chat/completions`` via httpx (OpenAI/ChatGPT, Google Gemini,
  NVIDIA NIM, DeepSeek, and custom/local endpoints like Ollama).
* Anthropic (Claude) via the official SDK.
* ``build_llm`` / ``build_llm_from_ai_config`` return ``None`` when no key is
  configured: callers then use the rule-based judge.

Every provider raises the same small set of exceptions so the Analyst's fallback logic does not
depend on which vendor is behind it.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional, Protocol

import httpx

log = logging.getLogger("quantpilot.llm")

AI_PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "openai",
        "label": "OpenAI / ChatGPT",
        "desc": "Connect ChatGPT / OpenAI API models",
        "models": ["gpt-4o-mini", "gpt-4o", "o4-mini"],
        "default_model": "gpt-4o-mini",
        "default_base_url": "https://api.openai.com/v1",
        "env_key": "OPENAI_API_KEY",
        "env_model": "OPENAI_MODEL",
        "env_base_url": "OPENAI_BASE_URL",
        "allow_empty_key": False,
    },
    {
        "id": "anthropic",
        "label": "Anthropic / Claude",
        "desc": "Claude Sonnet & Haiku via Anthropic API",
        "models": ["claude-sonnet-4-5", "claude-3-5-haiku-latest"],
        "default_model": "claude-sonnet-4-5",
        "default_base_url": "https://api.anthropic.com",
        "env_key": "ANTHROPIC_API_KEY",
        "env_model": "ANTHROPIC_MODEL",
        "env_base_url": "",
        "allow_empty_key": False,
    },
    {
        "id": "gemini",
        "label": "Google Gemini",
        "desc": "Gemini / Google AI Studio (OpenAI-compatible)",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
        "default_model": "gemini-2.5-flash",
        "default_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "env_key": "GEMINI_API_KEY",
        "env_model": "GEMINI_MODEL",
        "env_base_url": "GEMINI_BASE_URL",
        "allow_empty_key": False,
    },
    {
        "id": "nvidia",
        "label": "NVIDIA NIM",
        "desc": "Llama, DeepSeek & Nemotron via NVIDIA API",
        "models": ["meta/llama-3.3-70b-instruct", "deepseek-ai/deepseek-r1", "nvidia/llama-3.1-nemotron-70b-instruct"],
        "default_model": "meta/llama-3.3-70b-instruct",
        "default_base_url": "https://integrate.api.nvidia.com/v1",
        "env_key": "NVIDIA_API_KEY",
        "env_model": "NVIDIA_MODEL",
        "env_base_url": "NVIDIA_BASE_URL",
        "allow_empty_key": False,
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "desc": "DeepSeek Chat & Reasoner",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "default_model": "deepseek-chat",
        "default_base_url": "https://api.deepseek.com",
        "env_key": "DEEPSEEK_API_KEY",
        "env_model": "DEEPSEEK_MODEL",
        "env_base_url": "DEEPSEEK_BASE_URL",
        "allow_empty_key": False,
    },
    {
        "id": "grok",
        "label": "Grok (xAI)",
        "desc": "xAI Grok models via https://api.x.ai/v1",
        "models": ["grok-3-mini", "grok-3"],
        "default_model": "grok-3-mini",
        "default_base_url": "https://api.x.ai/v1",
        "env_key": "XAI_API_KEY",
        "env_model": "XAI_MODEL",
        "env_base_url": "XAI_BASE_URL",
        "allow_empty_key": False,
    },
    {
        "id": "ollama",
        "label": "Ollama (Local)",
        "desc": "Run local models via Ollama (no API key needed)",
        "models": ["llama3.2", "qwen2.5:14b", "deepseek-r1:8b"],
        "default_model": "llama3.2",
        "default_base_url": "http://localhost:11434/v1",
        "env_key": "OLLAMA_API_KEY",
        "env_model": "OLLAMA_MODEL",
        "env_base_url": "OLLAMA_BASE_URL",
        "allow_empty_key": True,
    },
    {
        "id": "custom",
        "label": "Custom / Local",
        "desc": "LM Studio, OpenRouter, Groq, or any OpenAI-compatible URL",
        "models": ["llama3.2", "qwen2.5:14b"],
        "default_model": "llama3.2",
        "default_base_url": "http://localhost:1234/v1",
        "env_key": "CUSTOM_AI_API_KEY",
        "env_model": "CUSTOM_AI_MODEL",
        "env_base_url": "CUSTOM_AI_BASE_URL",
        "allow_empty_key": True,
    },
]

PROVIDER_MAP: dict[str, dict[str, Any]] = {p["id"]: p for p in AI_PROVIDERS}


class LLMError(Exception):
    """Base class for provider errors."""


class LLMRateLimit(LLMError):
    pass


class LLMTimeout(LLMError):
    pass


class LLMUnavailable(LLMError):
    """Network failure, auth failure or a 5xx/4xx status."""

    def __init__(self, message: str, status: Any = "network") -> None:
        super().__init__(message)
        self.status = status


class LLMRefused(LLMError):
    pass


class LLMClient(Protocol):
    mode: str  # "deepseek" | "claude"
    label: str  # human-readable provider name
    model: str

    def complete(self, system: str, messages: list[dict], *, max_tokens: int = 1024, json_mode: bool = False) -> str:
        """Return the assistant's text for a list of {role, content: str} messages."""
        ...


def _extract_error_detail(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    msg = ""
    if isinstance(err, dict) and err.get("message"):
        msg = str(err["message"])
    elif isinstance(err, str) and err.strip():
        msg = err
    elif body.get("message"):
        msg = str(body["message"])
    msg = msg.strip()[:140]
    return f": {msg}" if msg else ""


class OpenAICompatibleClient:
    """Chat completions via any OpenAI-compatible ``/chat/completions`` endpoint."""

    def __init__(self, api_key: str, model: str, base_url: str, *, mode: str = "openai", label: str = "OpenAI",
                 timeout_s: float = 30.0, transport: Optional[httpx.BaseTransport] = None) -> None:
        self.mode = mode
        self.label = label
        self.model = model
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport, headers=headers)

    def complete(self, system: str, messages: list[dict], *, max_tokens: int = 1024, json_mode: bool = False) -> str:
        body: dict[str, Any] = {"model": self.model, "max_tokens": max_tokens, "temperature": 0.2, "stream": False,
                                "messages": [{"role": "system", "content": system}, *messages]}
        if json_mode and self.mode not in ("nvidia", "custom", "ollama"):
            body["response_format"] = {"type": "json_object"}
        try:
            r = self._http.post("/chat/completions", json=body)
        except httpx.TimeoutException as exc:
            raise LLMTimeout(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailable(type(exc).__name__) from exc
        if r.status_code == 429:
            raise LLMRateLimit("rate limited")
        if r.status_code >= 400:
            raise LLMUnavailable(f"HTTP {r.status_code}{_extract_error_detail(r)}", status=r.status_code)
        try:
            choice = r.json()["choices"][0]
        except (ValueError, KeyError, IndexError) as exc:
            raise LLMUnavailable("malformed response") from exc
        if choice.get("finish_reason") == "content_filter":
            raise LLMRefused("content filtered")
        return (choice.get("message") or {}).get("content") or ""


class DeepSeekClient(OpenAICompatibleClient):
    """DeepSeek chat completions (OpenAI-compatible API)."""

    def __init__(self, api_key: str, model: str = "deepseek-chat", base_url: str = "https://api.deepseek.com",
                 timeout_s: float = 30.0, transport: Optional[httpx.BaseTransport] = None) -> None:
        super().__init__(api_key, model, base_url, mode="deepseek", label="DeepSeek",
                         timeout_s=timeout_s, transport=transport)


class AnthropicClient:
    """Claude via the Anthropic SDK."""

    mode = "claude"
    label = "Claude"

    def __init__(self, api_key: str, model: str, timeout_s: float = 30.0) -> None:
        import anthropic

        self._anthropic = anthropic
        self.model = model
        self._client = anthropic.Anthropic(api_key=api_key, timeout=timeout_s, max_retries=1)

    def complete(self, system: str, messages: list[dict], *, max_tokens: int = 1024, json_mode: bool = False) -> str:
        a = self._anthropic
        try:
            resp = self._client.messages.create(model=self.model, max_tokens=max_tokens, system=system, messages=messages,
                                                output_config={"effort": "low"})
        except a.RateLimitError as exc:
            raise LLMRateLimit(str(exc)) from exc
        except a.APITimeoutError as exc:
            raise LLMTimeout(str(exc)) from exc
        except a.APIConnectionError as exc:
            raise LLMUnavailable("connection") from exc
        except a.APIStatusError as exc:
            raise LLMUnavailable(f"HTTP {exc.status_code}", status=exc.status_code) from exc
        if resp.stop_reason == "refusal":
            raise LLMRefused("model declined")
        return "".join(b.text for b in resp.content if b.type == "text")


def _env_for(pid: str, settings: Any) -> tuple[str, str, str]:
    meta = PROVIDER_MAP[pid]
    if pid == "deepseek":
        key = getattr(settings, "deepseek_api_key", "") or os.getenv("DEEPSEEK_API_KEY", "").strip()
        model = getattr(settings, "deepseek_model", "") or os.getenv("DEEPSEEK_MODEL", "").strip() or meta["default_model"]
        base_url = getattr(settings, "deepseek_base_url", "") or os.getenv("DEEPSEEK_BASE_URL", "").strip() or meta["default_base_url"]
        return key, model, base_url.rstrip("/")
    if pid == "anthropic":
        key = getattr(settings, "anthropic_api_key", "") or os.getenv("ANTHROPIC_API_KEY", "").strip()
        model = getattr(settings, "anthropic_model", "") or os.getenv("ANTHROPIC_MODEL", "").strip() or meta["default_model"]
        return key, model, meta["default_base_url"]
    key = os.getenv(meta["env_key"], "").strip() if meta["env_key"] else ""
    model = (os.getenv(meta["env_model"], "").strip() if meta["env_model"] else "") or meta["default_model"]
    base_url = (os.getenv(meta["env_base_url"], "").strip() if meta["env_base_url"] else "") or meta["default_base_url"]
    return key, model, base_url.rstrip("/")


def build_client_for_provider(pid: str, api_key: str, model: str, base_url: str, timeout_s: float = 30.0) -> Optional[LLMClient]:
    meta = PROVIDER_MAP.get(pid)
    if not meta:
        return None
    if not api_key and not meta["allow_empty_key"]:
        return None
    if pid == "anthropic":
        return AnthropicClient(api_key, model or meta["default_model"], timeout_s)
    if pid == "deepseek":
        return DeepSeekClient(api_key, model or meta["default_model"], base_url or meta["default_base_url"], timeout_s)
    return OpenAICompatibleClient(api_key, model or meta["default_model"], base_url or meta["default_base_url"],
                                  mode=pid, label=meta["label"], timeout_s=timeout_s)


def list_models_for_provider(pid: str, api_key: str, base_url: str, *, timeout_s: float = 15.0,
                             transport: Optional[httpx.BaseTransport] = None) -> tuple[list[str], Optional[str]]:
    """Fetch available model IDs from the provider's API. Returns (models, error_message)."""
    meta = PROVIDER_MAP.get(pid)
    if not meta:
        return [], f"Unknown AI provider {pid!r}."
    if not api_key and not meta["allow_empty_key"]:
        return [], f"Enter an API key for {meta['label']} to test connection."
    url_base = (base_url or meta["default_base_url"]).rstrip("/")
    try:
        if pid == "anthropic":
            headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
            with httpx.Client(base_url=url_base, timeout=timeout_s, transport=transport, headers=headers) as http:
                r = http.get("/v1/models")
        else:
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            with httpx.Client(base_url=url_base, timeout=timeout_s, transport=transport, headers=headers) as http:
                r = http.get("/models")
    except httpx.TimeoutException:
        return [], f"{meta['label']} timed out while connecting."
    except httpx.HTTPError as exc:
        return [], f"{meta['label']} connection error ({type(exc).__name__})."
    if r.status_code >= 400:
        return [], f"{meta['label']} returned HTTP {r.status_code}{_extract_error_detail(r)}"
    try:
        data = r.json().get("data") or []
    except ValueError:
        return [], f"{meta['label']} returned invalid JSON."
    ids = sorted({str(item["id"]).strip() for item in data if isinstance(item, dict) and item.get("id")})
    if not ids:
        return [], f"No models returned by {meta['label']}."
    return ids, None


def build_llm_from_ai_config(ai_cfg: Optional[dict], settings: Any) -> Optional[LLMClient]:
    """Resolve the active LLMClient from saved UI config (with .env fallback)."""
    cfg = ai_cfg or {}
    mode = str(cfg.get("mode") or getattr(settings, "ai_provider", "auto") or "auto").strip().lower()
    if mode == "none":
        return None
    providers_cfg = cfg.get("providers") or {}
    active = str(cfg.get("active_provider") or "").strip().lower()
    order = [active] if active in PROVIDER_MAP else []
    if mode in PROVIDER_MAP and mode not in order:
        order.insert(0, mode)
    for p in AI_PROVIDERS:
        if p["id"] not in order:
            order.append(p["id"])
    default_timeout = float(getattr(settings, "analyst_timeout_s", 30.0))
    for pid in order:
        meta = PROVIDER_MAP[pid]
        saved = providers_cfg.get(pid) or {}
        env_key, env_model, env_base = _env_for(pid, settings)
        key = str(saved.get("api_key") or "").strip() or env_key
        model = str(saved.get("model") or "").strip() or env_model
        base_url = str(saved.get("base_url") or "").strip().rstrip("/") or env_base
        timeout_s = float(saved.get("timeout_s") or default_timeout)
        if not key and not (pid == active and meta["allow_empty_key"]):
            continue
        client = build_client_for_provider(pid, key, model, base_url, timeout_s)
        if client is not None:
            return client
    return None


def build_llm(settings: Any) -> Optional[LLMClient]:
    """Pick the AI judge from settings. ``None`` means the rule-based judge is used."""
    provider = (getattr(settings, "ai_provider", "auto") or "auto").lower()
    timeout = float(getattr(settings, "analyst_timeout_s", 30.0))
    ds_key = getattr(settings, "deepseek_api_key", "")
    an_key = getattr(settings, "anthropic_api_key", "")
    if provider == "none":
        return None
    if provider in ("auto", "deepseek") and ds_key:
        return DeepSeekClient(ds_key, settings.deepseek_model, settings.deepseek_base_url, timeout)
    if provider in ("auto", "anthropic") and an_key:
        return AnthropicClient(an_key, settings.anthropic_model, timeout)
    if provider not in ("auto", "none"):
        log.warning("AI_PROVIDER=%s but no matching API key is set: using the rule-based judge.", provider)
    return None
