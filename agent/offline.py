"""Offline stand-ins for the model, used when MOCK_LLM=1.

Two reasons this exists rather than being test-only scaffolding:

* The pipeline (clustering, scoring, dedup, ranking) can be exercised on a
  laptop, where gateway calls correctly return 401 because the caller is not a
  Sprite.
* A live demo does not die if Ollama Cloud is slow at the wrong moment. The
  output is visibly labelled as offline, so it is never passed off as real
  model work.

The embeddings are a deterministic bag-of-words hash projection. Crude, but it
puts "how do you cut this fast" and "whats your editing workflow" near each
other, which is enough to prove the clustering is wired correctly.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Sequence

DIM = 256
_WORD = re.compile(r"[a-z0-9']+")
_STOP = {
    "the", "a", "an", "is", "are", "do", "does", "you", "your", "my", "i", "it", "this",
    "that", "to", "of", "and", "for", "in", "on", "at", "with", "how", "what", "me",
    "so", "but", "not", "be", "was", "would", "please", "when", "they", "we",
}


def embed_one(text: str, dim: int = DIM) -> list[float]:
    vector = [0.0] * dim
    tokens = [t for t in _WORD.findall(text.lower()) if t not in _STOP and len(t) > 2]
    if not tokens:
        tokens = ["_empty_"]
    for token in tokens:
        # Hash each token and a light stem so plurals land together.
        for form in {token, token.rstrip("s")}:
            h = int(hashlib.blake2b(form.encode(), digest_size=8).hexdigest(), 16)
            vector[h % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


def _top_terms(texts: Sequence[str], limit: int = 4) -> list[str]:
    counts: dict[str, int] = {}
    for text in texts:
        for token in _WORD.findall(text.lower()):
            if token in _STOP or len(token) < 4:
                continue
            counts[token] = counts.get(token, 0) + 1
    return [word for word, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:limit]]


def chat(messages: Sequence[dict[str, str]]) -> str:
    """Return JSON shaped like the real prompts expect, derived from the input."""
    prompt = messages[-1]["content"] if messages else ""

    if '"groups"' in prompt:
        groups = []
        for block in re.split(r"\nGroup (\d+):\n", prompt)[1:]:
            if block.strip().isdigit():
                index = int(block)
                groups.append({"index": index, "_pending": True})
            elif groups and groups[-1].get("_pending"):
                lines = [l.strip(" -") for l in block.strip().splitlines() if l.strip()]
                terms = _top_terms(lines)
                groups[-1] = {
                    "index": groups[-1]["index"],
                    "title": ("[offline] " + " ".join(terms[:3]).title()) if terms else "[offline] Unnamed request",
                    "angle": f"[offline label] {len(lines)} comments converge on: {', '.join(terms) or 'unclear'}.",
                    "format": "short",
                }
        return json.dumps({"groups": [g for g in groups if not g.get("_pending")]})

    if '"patterns"' in prompt:
        hooks = [
            re.sub(r"^-\s*\([^)]*\)\s*", "", line.strip())
            for line in prompt.splitlines()
            if line.strip().startswith("- (")
        ]
        return json.dumps(
            {
                "patterns": [
                    {
                        "name": "[offline] Number First",
                        "shape": "I [did thing] in [number] [units] and here is [the proof]",
                        "why": "A concrete number promises a bounded payoff.",
                        "example": "I cut a 90 second edit down to 9 minutes of work",
                        "evidence": sum(1 for h in hooks if re.search(r"\d", h)),
                    },
                    {
                        "name": "[offline] Flat Contradiction",
                        "shape": "Stop [common advice]. [What to do instead]",
                        "why": "Contradicting a held belief forces a reread.",
                        "example": "Stop tightening your cuts. Loosen the one before them",
                        "evidence": sum(1 for h in hooks if re.match(r"(stop|nobody|everyone)", h.lower())),
                    },
                    {
                        "name": "[offline] Diagnosis",
                        "shape": "The reason [your problem] is not [assumed cause]",
                        "why": "Names a pain, then withholds the cause.",
                        "example": "The reason your edits feel slow is not your pacing",
                        "evidence": sum(1 for h in hooks if "reason" in h.lower() or " why " in h.lower()),
                    },
                ]
            }
        )

    if '"rewrites"' in prompt:
        draft = prompt.rsplit("Creator's draft:", 1)[-1].strip()[:200]
        names = re.findall(r"\d\.\s(\[offline\][^—]+|[^—\n]+?)\s— shape", prompt)
        rewrites = []
        for i, name in enumerate(names[:3]):
            rewrites.append(
                {
                    "pattern": name.strip(),
                    "hook": f"[offline rewrite {i + 1}] {draft}",
                    "score": 72 - i * 6,
                    "why": "Offline stand-in: the shape is applied by the model when Ollama is reachable.",
                }
            )
        return json.dumps(
            {
                "baseline": {"score": 41, "critique": "[offline] Draft states a topic but makes no promise."},
                "rewrites": rewrites,
            }
        )

    return json.dumps({"note": "offline stub", "echo": prompt[:120]})
