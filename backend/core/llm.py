"""Provider-neutral LLM layer for the AI judge (Analyst) and the daily review.

* DeepSeek (OpenAI-compatible ``/chat/completions``) via httpx.
* Anthropic (Claude) via the official SDK.
* ``build_llm`` returns ``None`` when no key is configured: callers then use the rule-based judge.

Every provider raises the same small set of exceptions so the Analyst's fallback logic does not
depend on which vendor is behind it.
"""
from __future__ import annotations

import logging
from typing import Any, Optional, Protocol

import httpx

log = logging.getLogger("quantpilot.llm")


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


class DeepSeekClient:
    """DeepSeek chat completions (OpenAI-compatible API)."""

    mode = "deepseek"
    label = "DeepSeek"

    def __init__(self, api_key: str, model: str = "deepseek-chat", base_url: str = "https://api.deepseek.com",
                 timeout_s: float = 30.0, transport: Optional[httpx.BaseTransport] = None) -> None:
        self.model = model
        self._http = httpx.Client(base_url=base_url, timeout=timeout_s, transport=transport,
                                  headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})

    def complete(self, system: str, messages: list[dict], *, max_tokens: int = 1024, json_mode: bool = False) -> str:
        body: dict[str, Any] = {"model": self.model, "max_tokens": max_tokens, "temperature": 0.2, "stream": False,
                                "messages": [{"role": "system", "content": system}, *messages]}
        if json_mode:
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
            # never echo the response body: it could contain request details
            raise LLMUnavailable(f"HTTP {r.status_code}", status=r.status_code)
        try:
            choice = r.json()["choices"][0]
        except (ValueError, KeyError, IndexError) as exc:
            raise LLMUnavailable("malformed response") from exc
        if choice.get("finish_reason") == "content_filter":
            raise LLMRefused("content filtered")
        return (choice.get("message") or {}).get("content") or ""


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
