"""Hook Lab: learn the shapes that are working, then apply them to your draft.

The point is not "make this caption better". It is to extract the *structural*
pattern behind hooks that performed in your niche in the last week — a
contradiction, a number dropped early, an open mid-action — and then rewrite
your own draft into those shapes, scored against a fixed rubric so two runs
are comparable.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from app.config import get_settings
from agent.llm import chat_json
from agent.scrape import normalise_post, run_actor
from agent.store import store

log = logging.getLogger(__name__)

PATTERN_SYSTEM = (
    "You analyse why short-form hooks perform. You are given real hooks that did well in "
    "the {niche} niche. Identify the recurring STRUCTURAL patterns — the shape of the "
    "sentence and the order information arrives in — not the topics. Ignore subject matter "
    "entirely. Reply with JSON only."
)

PATTERN_SCHEMA_HINT = (
    'Reply with {"patterns":[{"name":"<3-5 words>","shape":"<the template, using '
    '[placeholders]>","why":"<one sentence on the psychological reason it works>",'
    '"example":"<a NEW invented hook in this shape, not copied from the input>",'
    '"evidence":<how many input hooks use this shape>}]}. Return 3 to 5 patterns, '
    "ordered by evidence descending."
)

REWRITE_SYSTEM = (
    "You rewrite a creator's draft hook into specified structural patterns. Keep the "
    "creator's subject and their voice. Do not add claims the draft does not make. Do not "
    "use emoji unless the draft does. Reply with JSON only."
)

REWRITE_SCHEMA_HINT = (
    'Reply with {"baseline":{"score":<0-100>,"critique":"<one sentence>"},'
    '"rewrites":[{"pattern":"<pattern name>","hook":"<the rewritten hook>",'
    '"score":<0-100>,"why":"<one sentence on what the shape buys you>"}]}. '
    "Score on this rubric only: clarity 25, specificity 25, tension 25, "
    "scroll-stopping first four words 25."
)


def _actor_input(urls: list[str], niche: str, limit: int) -> dict[str, Any]:
    return {
        "startUrls": [{"url": u} for u in urls],
        "searchTerms": [niche],
        "searchQueries": [niche],
        "maxItems": limit,
        "resultsLimit": limit,
        "sort": "Top",
    }


def scrape_top_posts(*, limit: int = 120) -> int:
    """Pull recent high performers in the niche into the local archive."""
    settings = get_settings()
    urls = settings.rival_channels or settings.own_channels
    raw = run_actor(
        settings.topposts_actor,
        _actor_input(urls, settings.niche, limit),
        fixture="top_posts",
        limit=limit,
    )
    posts = [p for p in (normalise_post(item, source="niche") for item in raw) if p is not None]
    added = store().upsert_posts(posts)
    store().log_event("scrape_top_posts", {"seen": len(posts), "new": added})
    log.info("top posts: %d seen, %d new", len(posts), added)
    return added


def refresh_patterns(*, sample: int = 60) -> list[dict[str, Any]]:
    """Re-derive the winning hook shapes from the archive."""
    settings = get_settings()
    s = store()
    posts = s.top_posts(limit=sample)
    if not posts:
        return []

    listing = "\n".join(
        f"- ({p['likes']} likes) {p['hook'][:200]}" for p in posts
    )
    result = chat_json(
        [
            {"role": "system", "content": PATTERN_SYSTEM.format(niche=settings.niche)},
            {"role": "user", "content": f"{PATTERN_SCHEMA_HINT}\n\nHooks:\n{listing}"},
        ],
        fallback={"patterns": []},
    )
    patterns = result.get("patterns", []) if isinstance(result, dict) else []
    cleaned = [
        {
            "name": str(p.get("name", ""))[:80],
            "shape": str(p.get("shape", ""))[:300],
            "why": str(p.get("why", ""))[:300],
            "example": str(p.get("example", ""))[:300],
            "evidence": int(p.get("evidence") or 0),
        }
        for p in patterns
        if isinstance(p, dict) and p.get("name")
    ]
    if cleaned:
        s.replace_patterns(cleaned)
        s.set_kv("last_patterns_run", {"at": time.time(), "count": len(cleaned)})
        s.log_event("refresh_patterns", {"count": len(cleaned)})
    return cleaned


def rewrite(draft: str, *, max_patterns: int = 3) -> dict[str, Any]:
    """Rewrite a draft into the current winning shapes, with scores."""
    settings = get_settings()
    s = store()
    patterns = s.patterns()[:max_patterns]
    if not patterns:
        raise ValueError(
            "No hook patterns learned yet. POST /hooklab/refresh first "
            "(it scrapes top posts and derives the shapes)."
        )

    described = "\n".join(
        f"{i + 1}. {p['name']} — shape: {p['shape']} — why: {p['why']}"
        for i, p in enumerate(patterns)
    )
    result = chat_json(
        [
            {"role": "system", "content": REWRITE_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"{REWRITE_SCHEMA_HINT}\n\nNiche: {settings.niche}\n\n"
                    f"Patterns to use (one rewrite each):\n{described}\n\n"
                    f"Creator's draft:\n{draft.strip()[:1200]}"
                ),
            },
        ],
        fallback={"baseline": {"score": 0, "critique": "model unavailable"}, "rewrites": []},
    )

    rewrites = []
    for item in (result.get("rewrites") or []) if isinstance(result, dict) else []:
        if not isinstance(item, dict) or not item.get("hook"):
            continue
        try:
            score = max(0, min(100, int(item.get("score") or 0)))
        except (TypeError, ValueError):
            score = 0
        rewrites.append(
            {
                "pattern": str(item.get("pattern", ""))[:80],
                "hook": str(item["hook"])[:400],
                "score": score,
                "why": str(item.get("why", ""))[:300],
            }
        )
    rewrites.sort(key=lambda r: r["score"], reverse=True)

    baseline = result.get("baseline") if isinstance(result, dict) else None
    if not isinstance(baseline, dict):
        baseline = {"score": 0, "critique": ""}
    try:
        baseline["score"] = max(0, min(100, int(baseline.get("score") or 0)))
    except (TypeError, ValueError):
        baseline["score"] = 0

    s.log_event("hook_rewrite", {"draft": draft[:120], "best": rewrites[0]["score"] if rewrites else 0})
    return {
        "draft": draft.strip(),
        "baseline": baseline,
        "patterns_used": [p["name"] for p in patterns],
        "rewrites": rewrites,
    }


def run_full_refresh(*, limit: int = 120) -> dict[str, Any]:
    added = scrape_top_posts(limit=limit)
    patterns = refresh_patterns()
    return {"new_posts": added, "patterns": patterns}
