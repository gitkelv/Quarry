"""Quarry: turn an audience's comments into a ranked content queue.

Pipeline
    1. Apify scrapes comments on your channels and your rivals'.
    2. New comments only are embedded through Ollama Cloud (the Sprite's disk
       remembers the rest, so a second run costs almost nothing).
    3. Comments are grouped by meaning, not keyword, so "how do you cut so
       fast" and "whats your editing workflow" land in the same request.
    4. Each group is scored by how many distinct people asked, how much the
       crowd endorsed it, and whether your own audience or a rival's is asking.
    5. Only the top groups are labelled by the model, which keeps the token
       cost flat as the comment archive grows.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from app.config import get_settings
from agent.llm import chat_json
from agent.scrape import normalise_comment, run_actor
from agent.store import fingerprint, store
from agent.vectors import centroid, cosine

log = logging.getLogger(__name__)

EMBED_BATCH = 64

LABEL_SYSTEM = (
    "You are a content strategist reading real audience comments for a creator in the "
    "{niche} niche. For each numbered group of comments, name the single video the "
    "audience is asking for. Be concrete and specific; never invent a request the "
    "comments do not support. Reply with JSON only."
)

LABEL_SCHEMA_HINT = (
    'Reply with {"groups":[{"index":<int>,"title":"<the video, max 12 words>",'
    '"angle":"<one sentence on the angle that answers them>",'
    '"format":"<short|long|series|live>"}]}'
)


def _actor_input(urls: list[str], limit: int) -> dict[str, Any]:
    """Generic actor input. Override per actor if your chosen one differs."""
    return {
        "startUrls": [{"url": u} for u in urls],
        "searchTerms": [],
        "maxItems": limit,
        "maxComments": limit,
        "resultsLimit": limit,
        "includeComments": True,
    }


def scrape_comments(*, limit_per_side: int = 250) -> dict[str, int]:
    """Scrape and store comments from your channels and your rivals'."""
    settings = get_settings()
    s = store()
    added = {"own": 0, "rival": 0}

    for label, urls, fixture in (
        ("own", settings.own_channels, "comments_own"),
        ("rival", settings.rival_channels, "comments_rival"),
    ):
        if not urls:
            log.info("no %s channels configured; skipping", label)
            continue
        raw = run_actor(
            settings.comments_actor,
            _actor_input(urls, limit_per_side),
            fixture=fixture,
            limit=limit_per_side,
        )
        normalised = [
            c for c in (normalise_comment(item, source=label) for item in raw) if c is not None
        ]
        added[label] = s.upsert_comments(normalised, is_own=(label == "own"))
        log.info("%s: %d scraped, %d new", label, len(normalised), added[label])

    s.log_event("scrape_comments", added)
    return added


def embed_new_comments(*, max_batches: int = 12) -> int:
    """Embed only comments that have never been embedded. Returns the count."""
    from agent.llm import embed  # local import keeps module import cheap

    s = store()
    total = 0
    for _ in range(max_batches):
        pending = s.comments_missing_embeddings(limit=EMBED_BATCH)
        if not pending:
            break
        vectors = embed([row["text"] for row in pending])
        s.save_embeddings(list(zip([row["id"] for row in pending], vectors)))
        total += len(pending)
    if total:
        s.log_event("embed_comments", {"embedded": total})
    return total


def _cluster(comments: list[dict[str, Any]], threshold: float) -> dict[str, list[dict[str, Any]]]:
    """Greedy agglomerative grouping, seeded with clusters from earlier runs.

    Seeding with stored centroids is what gives the agent continuity: a request
    that resurfaces next month joins the group it joined before, instead of
    being presented as new.
    """
    s = store()
    groups: dict[str, list[dict[str, Any]]] = {}
    centroids: dict[str, list[float]] = {cid: vec for cid, vec in s.existing_cluster_centroids() if vec}

    # Longer comments carry more signal, so they seed groups first.
    ordered = sorted(comments, key=lambda c: len(c["text"]), reverse=True)

    for comment in ordered:
        vector = comment["vector"]
        if not vector:
            continue
        best_id: str | None = None
        best_score = threshold
        for cluster_id, cvec in centroids.items():
            score = cosine(vector, cvec)
            if score > best_score:
                best_id, best_score = cluster_id, score
        if best_id is None:
            best_id = fingerprint(comment["text"][:120], str(time.time_ns()))
            centroids[best_id] = list(vector)
            groups[best_id] = []
        groups.setdefault(best_id, []).append(comment)
        members = groups[best_id]
        centroids[best_id] = centroid([m["vector"] for m in members])

    return {cid: members for cid, members in groups.items() if members}


def _score(members: list[dict[str, Any]]) -> dict[str, Any]:
    authors = {m.get("author") or "unknown" for m in members}
    likes = sum(int(m.get("likes") or 0) for m in members)
    own = sum(1 for m in members if m.get("is_own"))
    own_share = own / len(members) if members else 0.0
    # Distinct people asking is the honest demand signal; likes are a weak
    # second. Requests from your own audience count for more than a rival's.
    score = (
        len(authors) * 3.0
        + likes * 0.05
        + len(members) * 0.5
        + own_share * 4.0
    )
    return {
        "unique_authors": len(authors),
        "likes": likes,
        "own_share": round(own_share, 3),
        "size": len(members),
        "score": round(score, 3),
    }


def _receipts(members: list[dict[str, Any]], limit: int = 3) -> list[dict[str, Any]]:
    """The short quotes that prove the request is real, not model invention."""
    ranked = sorted(members, key=lambda m: int(m.get("likes") or 0), reverse=True)
    out = []
    for member in ranked[:limit]:
        text = member["text"]
        out.append(
            {
                "text": text[:160] + ("…" if len(text) > 160 else ""),
                "author": member.get("author") or "unknown",
                "likes": int(member.get("likes") or 0),
                "url": member.get("url") or "",
                "source": member.get("source") or "",
            }
        )
    return out


def _label(groups: list[tuple[str, list[dict[str, Any]]]]) -> dict[int, dict[str, Any]]:
    """Label the top groups in one model call."""
    if not groups:
        return {}
    settings = get_settings()
    blocks = []
    for index, (_, members) in enumerate(groups):
        sample = sorted(members, key=lambda m: int(m.get("likes") or 0), reverse=True)[:6]
        lines = "\n".join(f"  - {m['text'][:180]}" for m in sample)
        blocks.append(f"Group {index}:\n{lines}")
    prompt = (
        f"{LABEL_SCHEMA_HINT}\n\nThere are {len(groups)} groups.\n\n" + "\n\n".join(blocks)
    )
    result = chat_json(
        [
            {"role": "system", "content": LABEL_SYSTEM.format(niche=settings.niche)},
            {"role": "user", "content": prompt},
        ],
        fallback={"groups": []},
    )
    labelled: dict[int, dict[str, Any]] = {}
    for item in result.get("groups", []) if isinstance(result, dict) else []:
        try:
            labelled[int(item["index"])] = {
                "title": str(item.get("title", ""))[:160] or None,
                "angle": str(item.get("angle", ""))[:400] or None,
                "format_hint": str(item.get("format", ""))[:32] or None,
            }
        except (KeyError, TypeError, ValueError):
            continue
    return labelled


def rebuild_queue() -> dict[str, Any]:
    """Cluster everything embedded, score, label the top N, and persist."""
    settings = get_settings()
    s = store()
    comments = s.embedded_comments()
    if not comments:
        return {"clusters": 0, "labelled": 0, "note": "no embedded comments yet"}

    groups = _cluster(comments, settings.cluster_threshold)
    scored: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = [
        (cid, members, _score(members)) for cid, members in groups.items()
    ]
    scored.sort(key=lambda row: row[2]["score"], reverse=True)

    eligible = [
        (cid, members) for cid, members, stats in scored if stats["size"] >= settings.min_cluster_size
    ]
    to_label = eligible[: settings.max_labelled_clusters]
    labels = _label(to_label)
    label_by_cluster = {cid: labels.get(i, {}) for i, (cid, _) in enumerate(to_label)}

    assignments: list[tuple[str, str]] = []
    for cid, members, stats in scored:
        assignments.extend((m["id"], cid) for m in members)
        label = label_by_cluster.get(cid, {})
        s.upsert_cluster(
            {
                "id": cid,
                "title": label.get("title"),
                "angle": label.get("angle"),
                "format_hint": label.get("format_hint"),
                "centroid": centroid([m["vector"] for m in members]),
                "receipts": _receipts(members),
                **stats,
            }
        )
    s.assign_clusters(assignments)

    summary = {"clusters": len(scored), "labelled": len(labels), "comments": len(comments)}
    s.set_kv("last_mine_run", {"at": time.time(), **summary})
    s.log_event("rebuild_queue", summary)
    return summary


def run_full_mine(*, limit_per_side: int = 250) -> dict[str, Any]:
    """Scrape, embed, cluster, label. The whole daily job."""
    scraped = scrape_comments(limit_per_side=limit_per_side)
    embedded = embed_new_comments()
    queue = rebuild_queue()
    return {"scraped": scraped, "embedded": embedded, **queue}
