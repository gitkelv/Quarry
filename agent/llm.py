"""Ollama Cloud, reached through the Sprites connector gateway.

Two entry points: ``chat`` for reasoning and ``embed`` for vectors. Both try
Ollama's native routes first and fall back to the OpenAI-compatible ones, so a
change in which surface the connector exposes does not break the agent.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Sequence

from app.config import get_settings
from agent.connectors import ConnectorError, gateway_request
from agent import offline

log = logging.getLogger(__name__)

_JSON_BLOCK = re.compile(r"\{.*\}|\[.*\]", re.DOTALL)
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class LLMError(RuntimeError):
    pass


def _strip_reasoning(text: str) -> str:
    return _THINK_BLOCK.sub("", text).strip()


def chat(
    messages: Sequence[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.2,
    json_mode: bool = False,
    timeout: float = 180.0,
) -> str:
    """Return the assistant's text for a chat completion."""
    settings = get_settings()
    if settings.mock_llm:
        return offline.chat(messages)
    model = model or settings.chat_model
    payload: dict[str, Any] = {
        "model": model,
        "messages": list(messages),
        "stream": False,
        "options": {"temperature": temperature},
    }
    if json_mode:
        payload["format"] = "json"

    try:
        response = gateway_request("ollama", "POST", "/api/chat", json_body=payload, timeout=timeout)
        data = response.json()
        content = (data.get("message") or {}).get("content", "")
        if content:
            return _strip_reasoning(content)
    except ConnectorError as exc:
        log.info("native /api/chat unavailable (%s); trying OpenAI-compatible route", exc)

    oai_payload: dict[str, Any] = {
        "model": model,
        "messages": list(messages),
        "temperature": temperature,
        "stream": False,
    }
    if json_mode:
        oai_payload["response_format"] = {"type": "json_object"}
    response = gateway_request(
        "ollama", "POST", "/v1/chat/completions", json_body=oai_payload, timeout=timeout
    )
    data = response.json()
    choices = data.get("choices") or []
    if not choices:
        raise LLMError(f"no completion returned: {str(data)[:300]}")
    return _strip_reasoning((choices[0].get("message") or {}).get("content", ""))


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
    """Embed a batch of texts. Returns one vector per input, in order."""
    settings = get_settings()
    inputs = [t if t.strip() else " " for t in texts]
    if not inputs:
        return []
    if settings.mock_llm:
        return [offline.embed_one(t) for t in inputs]
    model = model or settings.embed_model

    try:
        response = gateway_request(
            "ollama", "POST", "/api/embed", json_body={"model": model, "input": inputs}, timeout=timeout
        )
        vectors = response.json().get("embeddings")
        if isinstance(vectors, list) and len(vectors) == len(inputs):
            return [[float(x) for x in v] for v in vectors]
    except ConnectorError as exc:
        log.info("/api/embed unavailable (%s); trying /v1/embeddings", exc)

    response = gateway_request(
        "ollama", "POST", "/v1/embeddings", json_body={"model": model, "input": inputs}, timeout=timeout
    )
    data = response.json().get("data") or []
    if len(data) != len(inputs):
        raise LLMError(f"embedding count mismatch: asked {len(inputs)}, got {len(data)}")
    ordered = sorted(data, key=lambda d: d.get("index", 0))
    return [[float(x) for x in item["embedding"]] for item in ordered]
