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

from agent.llm import chat_json

log = logging.getLogger(__name__)

MAX_COMMENTS = 200
MAX_COMMENT_CHARS = 400
MIN_COMMENT_CHARS = 8
EMBED_BATCH = 64
MAX_LABELLED = 10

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


def _score(members: list[dict[str, Any]]) -> dict[str, Any]:
    authors = {m["author"] for m in members}
    likes = sum(int(m.get("likes") or 0) for m in members)
    return {
        "size": len(members),
        "unique_authors": len(authors),
        "likes": likes,
        "score": round(len(authors) * 3.0 + likes * 0.05 + len(members) * 0.5, 2),
    }


GROUP_SYSTEM = (
    "You are a content strategist reading real audience comments{niche}. Group the comments "
    "that are asking for the SAME thing, even when they use completely different words. "
    "Two comments belong together when ONE video would satisfy both — judge by the underlying "
    "need, not the surface wording. Someone with no space and someone with only dumbbells are "
    "asking the same thing: how to train without a full gym. Someone asking what to eat and "
    "someone asking what it costs are asking the same thing: how to eat for this on a budget. "
    "Prefer fewer, broader groups over many narrow ones; a lone comment that plainly belongs "
    "with a group should be in it. Leave praise, jokes and chit-chat out of every group. "
    "Never invent a request the comments do not make. Reply with JSON only."
)

GROUP_HINT = (
    'Reply with {"groups":[{"title":"<the video they are asking for, max 12 words>",'
    '"angle":"<one sentence on what would answer them>","members":[<comment numbers>]}]}. '
    "Use each comment number at most once. Omit comments that belong in no group. "
    "Return at most 10 groups, largest first."
)


def _group_by_chat(comments: list[dict[str, Any]], niche: str) -> list[dict[str, Any]]:
    """Group comments by meaning in a single model call.

    Ollama Cloud serves no embedding model, so the grouping is done by the
    chat model rather than by cosine distance. The division of labour is the
    part that matters: the model decides only which comments mean the same
    thing and what to call the result. Every number the queue reports —
    distinct askers, comment counts, likes, rank — is still counted in code
    from the real comments, and the receipts are quoted verbatim. The model
    never gets to invent evidence.
    """
    suffix = f" for a creator in the {niche} niche" if niche else ""
    listing = "\n".join(f"{i}. {c['text'][:200]}" for i, c in enumerate(comments))

    result = chat_json(
        [
            {"role": "system", "content": GROUP_SYSTEM.format(niche=suffix)},
            {"role": "user", "content": f"{GROUP_HINT}\n\nComments:\n{listing}"},
        ],
        fallback={"groups": []},
    )

    groups: list[dict[str, Any]] = []
    claimed: set[int] = set()
    for entry in (result.get("groups") or []) if isinstance(result, dict) else []:
        if not isinstance(entry, dict):
            continue
        members = []
        for raw in entry.get("members") or []:
            try:
                index = int(raw)
            except (TypeError, ValueError):
                continue
            if 0 <= index < len(comments) and index not in claimed:
                claimed.add(index)
                members.append(comments[index])
        if not members:
            continue
        groups.append({
            "title": str(entry.get("title", ""))[:160] or None,
            "angle": str(entry.get("angle", ""))[:300] or None,
            "members": members,
        })

    # Anything the model left out is still real; it just stands alone.
    for index, comment in enumerate(comments):
        if index not in claimed:
            groups.append({"title": None, "angle": None, "members": [comment]})
    return groups


def run(raw: str, *, niche: str = "", threshold: float | None = None) -> dict[str, Any]:
    """Parse, group, score and rank. Returns the queue, highest demand first."""
    comments = parse(raw)
    groups = _group_by_chat(comments, niche)

    ranked = sorted(
        ((g, _score(g["members"])) for g in groups),
        key=lambda pair: pair[1]["score"],
        reverse=True,
    )

    queue = []
    for group, stats in ranked:
        members = group["members"]
        receipts = sorted(members, key=lambda m: int(m.get("likes") or 0), reverse=True)[:3]
        queue.append({
            "title": group["title"],
            "angle": group["angle"],
            **stats,
            "receipts": [
                {"text": r["text"][:200], "author": r["author"], "likes": int(r.get("likes") or 0)}
                for r in receipts
            ],
        })

    return {
        "comments_read": len(comments),
        "groups_found": len(queue),
        "real_requests": sum(1 for q in queue if q["unique_authors"] >= 2),
        "queue": queue[:20],
    }
