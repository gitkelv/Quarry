"""Small vector helpers. Deliberately dependency-free.

Clustering a few thousand short comments does not justify shipping numpy or
scikit-learn into the Sprite, and a lighter image means a faster cold boot.
"""

from __future__ import annotations

import math
from typing import Sequence


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / math.sqrt(na * nb)


def centroid(vectors: Sequence[Sequence[float]]) -> list[float]:
    if not vectors:
        return []
    dim = len(vectors[0])
    out = [0.0] * dim
    for vector in vectors:
        for i in range(min(dim, len(vector))):
            out[i] += vector[i]
    count = float(len(vectors))
    return [value / count for value in out]
