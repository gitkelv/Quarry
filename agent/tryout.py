"""The public try-it pipeline.

A visitor pastes raw comments and gets back the same ranked queue the owner's
agent produces. Three deliberate differences from `mine.py`:

* **Nothing is scraped.** The input is whatever was pasted, so no Apify actor
  runs and no platform rate limits are touched.
* **Nothing is stored.** This never opens the owner's database. The whole run
  lives in memory and is discarded, so one visitor can't see another's paste
  and nobody can pollute the owner's queue.
* **Everything is capped.** Input size, cluster count and the single labelling
  call are all bounded, which makes the cost of one try predictable.

What it does share with `mine.py` is the part worth showing: grouping by
meaning rather than keyword, scoring by distinct askers, and attaching the
comments that prove each request.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.config import get_settings
from agent.llm import chat_json, embed
from agent.vectors import centroid, cosine

log = logging.getLogger(__name__)

MAX_COMMENTS = 200
MAX_COMMENT_CHARS = 400
MIN_COMMENT_CHARS = 8
EMBED_BATCH = 64
MAX_LABELLED = 8
# Real sentence embeddings cluster cleanly around 0.70. The MOCK_LLM stand-in
# is lexical, not semantic, so overlapping vocabulary scores far lower and the
# threshold has to drop with it or nothing ever groups.
DEFAULT_THRESHOLD = 0.70
MOCK_THRESHOLD = 0.22

# "@name: text", "text — 42 likes", "- text", "12. text" all appear when people
# copy a comment section. Strip the furniture, keep what was actually said.
_AUTHOR_PREFIX = re.compile(r"^\s*[-*•\d.)\]]*\s*(@[\w.\-]{2,30})\s*[:：\-–]\s*")
_LIST_PREFIX = re.compile(r"^\s*[-*•]\s*|^\s*\d{1,3}[.)]\s+")
_TRAILING_META = re.compile(
    r"\s*[—–-]?\s*\d[\d,.]*\s*(likes?|replies?|upvotes?|hearts?)\s*$", re.IGNORECASE
)
_LIKES = re.compile(r"(\d[\d,.]*)\s*(?:likes?|upvotes?|hearts?)", re.IGNORECASE)


class TryError(ValueError):
    """Input the visitor can fix by editing their paste."""


def parse(raw: str) -> list[dict[str, Any]]:
    """Turn a pasted blob into comments, tolerating how people actually paste."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue

        author = ""
        match = _AUTHOR_PREFIX.match(line)
        if match:
            author = match.group(1)
            line = line[match.end():]
        line = _LIST_PREFIX.sub("", line)

        likes = 0
        like_match = _LIKES.search(line)
        if like_match:
            try:
                likes = int(like_match.group(1).replace(",", "").replace(".", ""))
            except ValueError:
                likes = 0
        line = _TRAILING_META.sub("", line).strip().strip('"“”')

        if len(line) < MIN_COMMENT_CHARS:
            continue
        line = " ".join(line.split())[:MAX_COMMENT_CHARS]

        key = line.lower()
        if key in seen:
            continue
        seen.add(key)

        out.append({
            "text": line,
            "author": author or f"commenter {len(out) + 1}",
            "likes": likes,
        })
        if len(out) >= MAX_COMMENTS:
            break

    if len(out) < 4:
        raise TryError(
            "Paste at least four comments, one per line. Most comment sections "
            "copy straight across; a plain list of lines works too."
        )
    return out


def _cluster(items: list[dict[str, Any]], threshold: float) -> list[list[dict[str, Any]]]:
    """Greedy grouping by meaning. Longest comments seed, as they carry most signal."""
    groups: list[list[dict[str, Any]]] = []
    centroids: list[list[float]] = []

    for item in sorted(items, key=lambda c: len(c["text"]), reverse=True):
        vector = item["vector"]
        best, best_score = -1, threshold
        for index, c in enumerate(centroids):
            score = cosine(vector, c)
            if score > best_score:
                best, best_score = index, score
        if best < 0:
            groups.append([item])
            centroids.append(list(vector))
        else:
            groups[best].append(item)
            centroids[best] = centroid([m["vector"] for m in groups[best]])
    return groups


def _score(members: list[dict[str, Any]]) -> dict[str, Any]:
    authors = {m["author"] for m in members}
    likes = sum(int(m.get("likes") or 0) for m in members)
    return {
        "size": len(members),
        "unique_authors": len(authors),
        "likes": likes,
        "score": round(len(authors) * 3.0 + likes * 0.05 + len(members) * 0.5, 2),
    }


LABEL_SYSTEM = (
    "You are a content strategist reading real audience comments{niche}. For each numbered "
    "group, name the single video the audience is asking for. Be concrete and specific, and "
    "never invent a request the comments do not support. Reply with JSON only."
)
LABEL_HINT = (
    'Reply with {"groups":[{"index":<int>,"title":"<the video, max 12 words>",'
    '"angle":"<one sentence on what would answer them>"}]}'
)


def _label(groups: list[list[dict[str, Any]]], niche: str) -> dict[int, dict[str, str]]:
    if not groups:
        return {}
    blocks = []
    for index, members in enumerate(groups):
        sample = sorted(members, key=lambda m: int(m.get("likes") or 0), reverse=True)[:6]
        lines = "\n".join(f"  - {m['text'][:180]}" for m in sample)
        blocks.append(f"Group {index}:\n{lines}")

    suffix = f" for a creator in the {niche} niche" if niche else ""
    result = chat_json(
        [
            {"role": "system", "content": LABEL_SYSTEM.format(niche=suffix)},
            {"role": "user", "content": f"{LABEL_HINT}\n\n" + "\n\n".join(blocks)},
        ],
        fallback={"groups": []},
    )

    labelled: dict[int, dict[str, str]] = {}
    for entry in (result.get("groups") or []) if isinstance(result, dict) else []:
        try:
            labelled[int(entry["index"])] = {
                "title": str(entry.get("title", ""))[:160],
                "angle": str(entry.get("angle", ""))[:300],
            }
        except (KeyError, TypeError, ValueError):
            continue
    return labelled


def run(raw: str, *, niche: str = "", threshold: float | None = None) -> dict[str, Any]:
    """Parse, embed, group, score and label. Returns the ranked queue."""
    if threshold is None:
        threshold = MOCK_THRESHOLD if get_settings().mock_llm else DEFAULT_THRESHOLD
    comments = parse(raw)

    vectors: list[list[float]] = []
    for start in range(0, len(comments), EMBED_BATCH):
        vectors.extend(embed([c["text"] for c in comments[start:start + EMBED_BATCH]]))
    for comment, vector in zip(comments, vectors):
        comment["vector"] = vector

    groups = _cluster(comments, threshold)
    ranked = sorted(
        ((members, _score(members)) for members in groups),
        key=lambda pair: pair[1]["score"],
        reverse=True,
    )

    # Label only groups where more than one person asked: a single comment is
    # not yet a request, and labelling it would invent demand that isn't there.
    worth_labelling = [members for members, stats in ranked if stats["unique_authors"] >= 2]
    labels = _label(worth_labelling[:MAX_LABELLED], niche)
    label_for = {id(members): labels.get(i, {}) for i, members in enumerate(worth_labelling[:MAX_LABELLED])}

    queue = []
    for members, stats in ranked:
        label = label_for.get(id(members), {})
        receipts = sorted(members, key=lambda m: int(m.get("likes") or 0), reverse=True)[:3]
        queue.append({
            "title": label.get("title") or None,
            "angle": label.get("angle") or None,
            **stats,
            "receipts": [
                {"text": r["text"][:200], "author": r["author"], "likes": int(r.get("likes") or 0)}
                for r in receipts
            ],
        })

    grouped = sum(1 for q in queue if q["unique_authors"] >= 2)
    return {
        "comments_read": len(comments),
        "groups_found": len(queue),
        "real_requests": grouped,
        "queue": queue[:20],
    }
