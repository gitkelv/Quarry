"""The agent's language model, reached through a Sprites connector.

Which provider answers is decided at runtime by whichever LLM connector the
Sprite can see (see ``LLM_PREFERENCE`` in ``connectors.py``). That indirection
exists because provider availability is a billing and dashboard question, not
a code question: Ollama Cloud, for instance, answers 402 without credits and
serves no embedding model at all, so being able to swap to Gemini by adding a
connector — and changing nothing here — is the difference between a working
agent and a dead one.

Every call still leaves the Sprite with no Authorization header. The gateway
attaches the credential.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Sequence

from app.config import get_settings
from agent.connectors import ConnectorError, gateway_request, registry
from agent import offline

log = logging.getLogger(__name__)

_JSON_BLOCK = re.compile(r"\{.*\}|\[.*\]", re.DOTALL)
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

# Pinned model names rot — Google retired gemini-2.5-flash for new keys
# mid-project — but the -latest aliases turned out to be the overloaded
# ones, answering 503 for minutes at a time. So: a named primary that was
# measured answering in about a second, and siblings to fall back to when
# it is busy. Capacity is per-model, so moving sideways usually works
# where retrying the same model does not.
GEMINI_MODELS = (
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3-flash-preview",
)

DEFAULT_MODELS = {
    "gemini": GEMINI_MODELS[0],
    "ollama": "gpt-oss:120b",
    "openai": "gpt-4.1-mini",
}

BUSY_HINTS = ("is busy right now", "503", "502", "429", "high demand")


class LLMError(RuntimeError):
    pass


def _strip_reasoning(text: str) -> str:
    """Thinking models wrap their scratchpad in <think>; it is not the answer."""
    return _THINK_BLOCK.sub("", text).strip()


def _model_for(provider: str) -> str:
    configured = get_settings().chat_model.strip()
    if configured and configured.lower() not in {"auto", "default"}:
        # An explicit model only applies to the provider it belongs to.
        if provider == "gemini" and configured.startswith("gemini"):
            return configured
        if provider == "ollama" and not configured.startswith("gemini"):
            return configured
        if provider == "openai" and configured.startswith("gpt"):
            return configured
    return DEFAULT_MODELS.get(provider, configured or "gpt-oss:120b")


def _split_system(messages: Sequence[dict[str, str]]) -> tuple[str, list[dict[str, str]]]:
    system = "\n\n".join(m["content"] for m in messages if m.get("role") == "system")
    rest = [m for m in messages if m.get("role") != "system"]
    return system, rest


# --- provider calls --------------------------------------------------------
def _chat_gemini(
    messages: Sequence[dict[str, str]], model: str, temperature: float, json_mode: bool, timeout: float
) -> str:
    system, rest = _split_system(messages)
    payload: dict[str, Any] = {
        "contents": [
            {
                "role": "model" if m.get("role") == "assistant" else "user",
                "parts": [{"text": m.get("content", "")}],
            }
            for m in rest
        ],
        "generationConfig": {"temperature": temperature},
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    if json_mode:
        payload["generationConfig"]["responseMimeType"] = "application/json"

    response = gateway_request(
        "gemini", "POST", f"/v1beta/models/{model}:generateContent", json_body=payload, timeout=timeout
    )
    data = response.json()
    candidates = data.get("candidates") or []
    if not candidates:
        blocked = (data.get("promptFeedback") or {}).get("blockReason")
        raise LLMError(f"Gemini returned no answer{f' ({blocked})' if blocked else ''}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts)
    if not text.strip():
        raise LLMError("Gemini returned an empty answer")
    return _strip_reasoning(text)


def _chat_openai_compatible(
    key: str, messages: Sequence[dict[str, str]], model: str, temperature: float,
    json_mode: bool, timeout: float,
) -> str:
    payload: dict[str, Any] = {
        "model": model,
        "messages": list(messages),
        "temperature": temperature,
        "stream": False,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    data = gateway_request(
        key, "POST", "/v1/chat/completions", json_body=payload, timeout=timeout
    ).json()
    choices = data.get("choices") or []
    if not choices:
        raise LLMError(f"no completion returned: {str(data)[:300]}")
    return _strip_reasoning((choices[0].get("message") or {}).get("content", ""))


def _chat_ollama(
    messages: Sequence[dict[str, str]], model: str, temperature: float, json_mode: bool, timeout: float
) -> str:
    payload: dict[str, Any] = {
        "model": model,
        "messages": list(messages),
        "stream": False,
        "options": {"temperature": temperature},
    }
    if json_mode:
        payload["format"] = "json"
    try:
        data = gateway_request("ollama", "POST", "/api/chat", json_body=payload, timeout=timeout).json()
        content = (data.get("message") or {}).get("content", "")
        if content:
            return _strip_reasoning(content)
    except ConnectorError as exc:
        log.info("ollama /api/chat unavailable (%s); trying the OpenAI-compatible route", exc)
    return _chat_openai_compatible("ollama", messages, model, temperature, json_mode, timeout)


# --- public API ------------------------------------------------------------
def chat(
    messages: Sequence[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.2,
    json_mode: bool = False,
    timeout: float = 180.0,
) -> str:
    """Return the assistant's text, from whichever provider is connected."""
    if get_settings().mock_llm:
        return offline.chat(messages)

    provider = registry().llm().key
    chosen = model or _model_for(provider)

    if provider == "gemini":
        # Try the chosen model, then its siblings: a model that is saturated
        # stays saturated for a while, and the next one usually is not.
        candidates = [chosen] + [m for m in GEMINI_MODELS if m != chosen] if model is None else [chosen]
        last: Exception | None = None
        for candidate in candidates:
            try:
                return _chat_gemini(messages, candidate, temperature, json_mode, timeout)
            except ConnectorError as exc:
                text = str(exc)
                if not any(hint in text for hint in BUSY_HINTS):
                    raise
                log.info("gemini model %s unavailable; trying the next one", candidate)
                last = exc
        raise ConnectorError(
            "Every Gemini model tried is busy right now. This is Google's capacity, "
            f"not your setup. Try again in a minute. Last error: {last}"
        )
    if provider == "ollama":
        return _chat_ollama(messages, chosen, temperature, json_mode, timeout)
    return _chat_openai_compatible(provider, messages, chosen, temperature, json_mode, timeout)


def chat_json(
    messages: Sequence[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.0,
    fallback: Any = None,
) -> Any:
    """Chat and parse the reply as JSON, tolerating prose around the payload."""
    raw = chat(messages, model=model, temperature=temperature, json_mode=True)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        match = _JSON_BLOCK.search(raw)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                pass
    log.warning("model did not return parseable JSON: %s", raw[:300])
    if fallback is not None:
        return fallback
    raise LLMError("model did not return parseable JSON")


def embed(texts: Sequence[str], *, model: str | None = None, timeout: float = 180.0) -> list[list[float]]:
    """Embed a batch of texts, where the connected provider offers embeddings.

    Ollama Cloud does not, which is why the comment grouping is done by the
    chat model instead. Kept for providers that do, and for the offline mode.
    """
    settings = get_settings()
    inputs = [t if t.strip() else " " for t in texts]
    if not inputs:
        return []
    if settings.mock_llm:
        return [offline.embed_one(t) for t in inputs]

    provider = registry().llm().key
    if provider == "gemini":
        model = model or "text-embedding-004"
        out: list[list[float]] = []
        for text in inputs:
            data = gateway_request(
                "gemini",
                "POST",
                f"/v1beta/models/{model}:embedContent",
                json_body={"content": {"parts": [{"text": text}]}},
                timeout=timeout,
            ).json()
            values = (data.get("embedding") or {}).get("values")
            if not values:
                raise LLMError("Gemini returned no embedding")
            out.append([float(v) for v in values])
        return out

    model = model or settings.embed_model
    data = gateway_request(
        provider, "POST", "/api/embed", json_body={"model": model, "input": inputs}, timeout=timeout
    ).json()
    vectors = data.get("embeddings")
    if not isinstance(vectors, list) or len(vectors) != len(inputs):
        raise LLMError(f"{provider} returned no usable embeddings")
    return [[float(x) for x in v] for v in vectors]
