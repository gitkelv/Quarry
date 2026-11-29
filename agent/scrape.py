"""Apify, reached through the Sprites connector gateway.

Runs an actor and returns its dataset items. Prefers the synchronous
run-and-fetch endpoint; falls back to start-then-poll for actors that outlive
the sync window. ``MOCK_SCRAPE=1`` serves fixtures instead, so a demo never
depends on a live scrape finishing on time.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from app.config import get_settings
from agent.connectors import ConnectorError, gateway_request

log = logging.getLogger(__name__)

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures"


class ScrapeError(RuntimeError):
    pass


def _fixture(name: str) -> list[dict[str, Any]]:
    path = FIXTURE_DIR / f"{name}.json"
    if not path.exists():
        raise ScrapeError(f"MOCK_SCRAPE is on but {path} is missing")
    return json.loads(path.read_text())


def run_actor(
    actor_id: str,
    payload: dict[str, Any],
    *,
    fixture: str | None = None,
    limit: int = 500,
    timeout: int | None = None,
) -> list[dict[str, Any]]:
    """Run an Apify actor and return dataset items."""
    settings = get_settings()
    if settings.mock_scrape:
        log.info("MOCK_SCRAPE=1: serving fixture %r instead of running %s", fixture, actor_id)
        return _fixture(fixture or "comments")[:limit]

    timeout = timeout or settings.apify_run_timeout
    actor_path = actor_id.replace("/", "~")

    try:
        response = gateway_request(
            "apify",
            "POST",
            f"/v2/acts/{actor_path}/run-sync-get-dataset-items",
            json_body=payload,
            params={"timeout": timeout, "limit": limit, "format": "json"},
            timeout=timeout + 30,
        )
        items = response.json()
        if isinstance(items, list):
            return items[:limit]
        if isinstance(items, dict) and isinstance(items.get("items"), list):
            return items["items"][:limit]
    except ConnectorError as exc:
        log.warning("sync actor run failed (%s); falling back to async run", exc)

    return _run_actor_async(actor_path, payload, limit=limit, timeout=timeout)


def _run_actor_async(
    actor_path: str, payload: dict[str, Any], *, limit: int, timeout: int
) -> list[dict[str, Any]]:
    started = gateway_request(
        "apify", "POST", f"/v2/acts/{actor_path}/runs", json_body=payload, timeout=60
    ).json()
    run = started.get("data") or started
    run_id = run.get("id")
    dataset_id = run.get("defaultDatasetId")
    if not run_id:
        raise ScrapeError(f"actor start returned no run id: {str(started)[:300]}")

    deadline = time.time() + timeout
    status = run.get("status", "RUNNING")
    while time.time() < deadline and status in {"READY", "RUNNING"}:
        time.sleep(5)
        current = gateway_request("apify", "GET", f"/v2/actor-runs/{run_id}", timeout=30).json()
        run = current.get("data") or current
        status = run.get("status", status)
        dataset_id = run.get("defaultDatasetId") or dataset_id

    if status != "SUCCEEDED":
        raise ScrapeError(f"actor run {run_id} ended as {status}")
    if not dataset_id:
        raise ScrapeError(f"actor run {run_id} exposed no dataset")

    items = gateway_request(
        "apify",
        "GET",
        f"/v2/datasets/{dataset_id}/items",
        params={"limit": limit, "format": "json", "clean": "true"},
        timeout=90,
    ).json()
    return items if isinstance(items, list) else items.get("items", [])


# --- normalisation ---------------------------------------------------------
# Apify actors differ per platform. These readers accept the common field names
# so swapping APIFY_COMMENTS_ACTOR does not require touching the pipeline.

_TEXT_KEYS = ("text", "comment", "commentText", "content", "body", "message", "snippet", "full_text")
_AUTHOR_KEYS = ("author", "authorName", "username", "userName", "ownerUsername", "user", "handle")
_LIKE_KEYS = ("likes", "likeCount", "likesCount", "voteCount", "favoriteCount", "score")
_URL_KEYS = ("url", "commentUrl", "postUrl", "link", "twitterUrl")
_DATE_KEYS = ("date", "createdAt", "publishedAt", "timestamp", "time", "publishedTimeText")
_TITLE_KEYS = ("title", "caption", "description", "headline", "name")


def _pick(item: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = item.get(key)
        if isinstance(value, dict):
            value = value.get("name") or value.get("username") or value.get("text")
        if value not in (None, "", []):
            return value
    return None


def normalise_comment(item: dict[str, Any], *, source: str) -> dict[str, Any] | None:
    text = _pick(item, _TEXT_KEYS)
    if not isinstance(text, str) or len(text.strip()) < 8:
        return None
    likes = _pick(item, _LIKE_KEYS)
    try:
        likes = int(likes) if likes is not None else 0
    except (TypeError, ValueError):
        likes = 0
    return {
        "text": " ".join(text.split())[:1000],
        "author": str(_pick(item, _AUTHOR_KEYS) or "unknown")[:120],
        "likes": likes,
        "url": str(_pick(item, _URL_KEYS) or "")[:500],
        "published_at": str(_pick(item, _DATE_KEYS) or "")[:64],
        "source": source,
    }


def normalise_post(item: dict[str, Any], *, source: str) -> dict[str, Any] | None:
    hook = _pick(item, _TITLE_KEYS) or _pick(item, _TEXT_KEYS)
    if not isinstance(hook, str) or len(hook.strip()) < 8:
        return None
    likes = _pick(item, _LIKE_KEYS)
    try:
        likes = int(likes) if likes is not None else 0
    except (TypeError, ValueError):
        likes = 0
    views = item.get("viewCount") or item.get("views") or item.get("playCount")
    try:
        views = int(views) if views is not None else 0
    except (TypeError, ValueError):
        views = 0
    return {
        "hook": " ".join(hook.split())[:400],
        "author": str(_pick(item, _AUTHOR_KEYS) or "unknown")[:120],
        "likes": likes,
        "views": views,
        "url": str(_pick(item, _URL_KEYS) or "")[:500],
        "published_at": str(_pick(item, _DATE_KEYS) or "")[:64],
        "source": source,
    }
