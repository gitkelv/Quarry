"""Sprites connector gateway.

How this works, and why there are no API keys in this repository:

    https://api.sprites.dev/v1/gateway/<provider>/<connection_id>/<path>

Requests to that URL carry **no** Authorization header. The Sprites gateway
identifies the calling Sprite from Fly.io's request signature, checks the
connector's deny-by-default access policy, and attaches the stored provider
credential before forwarding. Consequence: these calls only work from inside a
running Sprite. The same call from a laptop or from CI returns 401.

Connection IDs are discovered at startup from ``GET /v1/gateway/list``, which
returns each connected provider together with its ``gateway_base_url``. That
means the provider slug and connection ID never need to be hardcoded, and the
agent keeps working if either changes. Pin ``*_CONNECTION_ID`` in the
environment only if you want to skip discovery.
"""

from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Iterable

import httpx

from app.config import Settings, get_settings

log = logging.getLogger(__name__)

# Substrings used to recognise a provider in the gateway listing.
PROVIDER_ALIASES: dict[str, tuple[str, ...]] = {
    "gemini": ("gemini", "google-gemini", "googlegemini"),
    "ollama": ("ollama", "ollama-cloud", "ollamacloud"),
    "openai": ("openai",),
    "apify": ("apify",),
}

# Whichever of these is connected becomes the agent's brain, in this order.
# Having more than one is fine; the first that resolves wins, so swapping
# provider is a dashboard action rather than a code change.
LLM_PREFERENCE: tuple[str, ...] = ("gemini", "ollama", "openai")

CACHE_TTL_SECONDS = 15 * 60


class ConnectorError(RuntimeError):
    """Raised when a connector is unavailable or the gateway refuses a call."""


@dataclass(frozen=True)
class Connector:
    """A resolved connector: enough to build a gateway URL, nothing secret."""

    key: str
    provider: str
    connection_id: str
    base_url: str
    discovered: bool

    def url(self, path: str) -> str:
        return f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"


def _first_str(obj: dict[str, Any], *names: str) -> str:
    for name in names:
        value = obj.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _walk_entries(payload: Any) -> Iterable[dict[str, Any]]:
    """Yield every dict in an arbitrarily shaped gateway listing response.

    The listing groups providers under keys that have changed during rollout
    (``connected``, ``connections``, ``providers``...), so rather than guess at
    the envelope we walk the whole structure and pick out dicts that look like
    a connector entry.
    """
    if isinstance(payload, dict):
        looks_like_entry = any(
            k in payload for k in ("gateway_base_url", "connection_id", "usage_snippet", "setup_url")
        )
        if looks_like_entry:
            yield payload
        for value in payload.values():
            yield from _walk_entries(value)
    elif isinstance(payload, list):
        for item in payload:
            yield from _walk_entries(item)


def _match_provider(entry: dict[str, Any], aliases: tuple[str, ...]) -> bool:
    haystack = " ".join(
        str(entry.get(field, "")) for field in ("provider", "name", "slug", "id", "gateway_base_url", "title")
    ).lower()
    return any(alias in haystack for alias in aliases)


class ConnectorRegistry:
    """Discovers and caches the Sprite's connectors."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._cache: dict[str, Connector] = {}
        self._fetched_at: float = 0.0
        self._last_error: str | None = None
        self._raw: Any = None

    # -- discovery ----------------------------------------------------------
    def _pinned(self, key: str) -> Connector | None:
        s = self.settings
        connection_id = s.ollama_connection_id if key == "ollama" else s.apify_connection_id
        provider = (s.ollama_provider if key == "ollama" else s.apify_provider) or key
        if not connection_id:
            return None
        return Connector(
            key=key,
            provider=provider,
            connection_id=connection_id,
            base_url=f"{s.gateway}/{provider}/{connection_id}",
            discovered=False,
        )

    def _load_disk_cache(self) -> dict[str, Connector]:
        path = self.settings.connector_cache
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}
        out: dict[str, Connector] = {}
        for key, item in (raw.get("connectors") or {}).items():
            try:
                out[key] = Connector(**item)
            except TypeError:
                continue
        return out

    def _save_disk_cache(self) -> None:
        payload = {
            "saved_at": time.time(),
            "connectors": {k: vars(v) for k, v in self._cache.items()},
        }
        try:
            self.settings.connector_cache.write_text(json.dumps(payload, indent=2))
        except OSError as exc:  # pragma: no cover
            log.warning("could not persist connector cache: %s", exc)

    def refresh(self, *, timeout: float = 15.0) -> dict[str, Connector]:
        """Re-read the gateway listing. Falls back to pins and the disk cache."""
        found: dict[str, Connector] = {}
        try:
            # No Authorization header: the gateway authenticates the Sprite itself.
            response = httpx.get(self.settings.gateway_list_url, timeout=timeout)
            response.raise_for_status()
            self._raw = response.json()
            self._last_error = None
        except Exception as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            log.warning("gateway discovery failed (%s)", self._last_error)
            self._raw = None

        if self._raw is not None:
            entries = list(_walk_entries(self._raw))
            for key, aliases in PROVIDER_ALIASES.items():
                for entry in entries:
                    base = _first_str(entry, "gateway_base_url", "base_url", "url")
                    if not base or not _match_provider(entry, aliases):
                        continue
                    connection_id = _first_str(entry, "connection_id", "id", "connectionId")
                    if not connection_id:
                        connection_id = base.rstrip("/").rsplit("/", 1)[-1]
                    provider = _first_str(entry, "provider", "slug", "name") or key
                    found[key] = Connector(
                        key=key,
                        provider=provider,
                        connection_id=connection_id,
                        base_url=base,
                        discovered=True,
                    )
                    break

        disk = self._load_disk_cache()
        for key in PROVIDER_ALIASES:
            if key in found:
                continue
            pinned = self._pinned(key)
            if pinned is not None:
                found[key] = pinned
            elif key in disk:
                found[key] = disk[key]

        self._cache = found
        self._fetched_at = time.time()
        if found:
            self._save_disk_cache()
        return found

    def llm(self) -> Connector:
        """The first preferred LLM connector that is actually available."""
        for key in LLM_PREFERENCE:
            connector = self.get(key, required=False)
            if connector is not None:
                return connector
        raise ConnectorError(
            "No language-model connector is reachable. Add one of "
            f"{', '.join(LLM_PREFERENCE)} in the Fly dashboard under Connectors, then grant "
            f"this Sprite access. Last discovery error: {self._last_error or 'none'}"
        )

    def get(self, key: str, *, required: bool = True) -> Connector:
        if not self._cache or (time.time() - self._fetched_at) > CACHE_TTL_SECONDS:
            self.refresh()
        connector = self._cache.get(key)
        if connector is None and required:
            raise ConnectorError(
                f"No '{key}' connector is reachable. Add it in the Fly dashboard under "
                f"Connectors, then grant this Sprite access (deny-by-default). "
                f"Last discovery error: {self._last_error or 'none'}"
            )
        return connector  # type: ignore[return-value]

    # -- introspection for /healthz -----------------------------------------
    def status(self) -> dict[str, Any]:
        if not self._cache:
            self.refresh()
        return {
            "gateway": self.settings.gateway,
            "auth_header_sent": False,
            "discovery_error": self._last_error,
            "connectors": {
                key: {
                    "provider": c.provider,
                    "connection_id": c.connection_id,
                    "base_url": c.base_url,
                    "source": "discovered" if c.discovered else "pinned/cached",
                }
                for key, c in self._cache.items()
            },
            "missing": [k for k in PROVIDER_ALIASES if k not in self._cache],
            "llm": next((k for k in LLM_PREFERENCE if k in self._cache), None),
        }


_registry: ConnectorRegistry | None = None


def registry() -> ConnectorRegistry:
    global _registry
    if _registry is None:
        _registry = ConnectorRegistry()
    return _registry


# Shared infrastructure gets busy. These are worth waiting out rather than
# surfacing to whoever is clicking the button.
TRANSIENT = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4


def _retry_after(response: httpx.Response, attempt: int) -> float:
    """Honour the server's own backoff hint, else exponential with jitter."""
    header = response.headers.get("retry-after")
    if header:
        try:
            return min(float(header), 20.0)
        except ValueError:
            pass
    return min(0.8 * (2 ** attempt), 12.0) + random.uniform(0, 0.4)


def gateway_request(
    key: str,
    method: str,
    path: str,
    *,
    json_body: Any | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 120.0,
) -> httpx.Response:
    """Call a provider through the Sprites gateway.

    Deliberately sends no Authorization header. If you add one, the gateway
    still works, but you have reintroduced the secret this design removes.

    Transient upstream failures are retried with backoff: a model answering
    503 because it is briefly busy should not become an error in front of
    someone trying the demo.
    """
    connector = registry().get(key)
    url = connector.url(path)
    response: httpx.Response | None = None

    for attempt in range(MAX_ATTEMPTS):
        try:
            response = httpx.request(
                method.upper(),
                url,
                json=json_body,
                params=params,
                timeout=timeout,
                headers={"Content-Type": "application/json"} if json_body is not None else None,
            )
        except httpx.HTTPError as exc:
            if attempt == MAX_ATTEMPTS - 1:
                raise ConnectorError(f"{key} gateway call failed: {exc}") from exc
            time.sleep(0.8 * (2 ** attempt))
            continue

        if response.status_code not in TRANSIENT or attempt == MAX_ATTEMPTS - 1:
            break
        delay = _retry_after(response, attempt)
        log.info(
            "%s returned %s; retrying in %.1fs (attempt %d/%d)",
            key, response.status_code, delay, attempt + 1, MAX_ATTEMPTS,
        )
        time.sleep(delay)

    assert response is not None

    if response.status_code in TRANSIENT:
        raise ConnectorError(
            f"{key} is busy right now and did not settle after {MAX_ATTEMPTS} attempts "
            f"({response.status_code}). Try again in a moment."
        )
    if response.status_code == 402:
        raise ConnectorError(
            f"{key} refused the call for billing reasons (402). The connector works; the "
            f"provider account needs credit. Response: {response.text[:200]}"
        )
    if response.status_code == 401:
        raise ConnectorError(
            f"{key} gateway returned 401. Gateway calls must originate from a running Sprite, "
            "and the connector's access policy must match this Sprite's name prefix or labels."
        )
    if response.status_code == 403:
        raise ConnectorError(
            f"{key} gateway returned 403: the connector's access policy or endpoint restrictions "
            f"reject {path!r}."
        )
    if response.status_code >= 400:
        raise ConnectorError(f"{key} gateway returned {response.status_code}: {response.text[:400]}")
    return response
