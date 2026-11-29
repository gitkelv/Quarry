"""Durable state on the Sprite's filesystem.

The Sprite keeps its disk across sleep, wake and cold boot, so SQLite here is
the agent's long-term memory: every comment it has already seen, every vector
it has already paid to compute, and every content request it has already
surfaced. That is what makes Quarry stop repeating itself month to
month without needing a separate vector database.
"""

from __future__ import annotations

import array
import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator, Sequence

from app.config import get_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS comments (
    id            TEXT PRIMARY KEY,
    text          TEXT NOT NULL,
    author        TEXT,
    likes         INTEGER DEFAULT 0,
    url           TEXT,
    published_at  TEXT,
    source        TEXT,
    is_own        INTEGER DEFAULT 0,
    embedding     BLOB,
    cluster_id    TEXT,
    first_seen    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comments_cluster ON comments(cluster_id);

CREATE TABLE IF NOT EXISTS clusters (
    id            TEXT PRIMARY KEY,
    title         TEXT,
    angle         TEXT,
    format_hint   TEXT,
    size          INTEGER DEFAULT 0,
    unique_authors INTEGER DEFAULT 0,
    likes         INTEGER DEFAULT 0,
    own_share     REAL DEFAULT 0,
    score         REAL DEFAULT 0,
    centroid      BLOB,
    receipts      TEXT,
    status        TEXT DEFAULT 'open',
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_clusters_score ON clusters(score DESC);

CREATE TABLE IF NOT EXISTS posts (
    id            TEXT PRIMARY KEY,
    hook          TEXT NOT NULL,
    author        TEXT,
    likes         INTEGER DEFAULT 0,
    views         INTEGER DEFAULT 0,
    url           TEXT,
    published_at  TEXT,
    source        TEXT,
    first_seen    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS patterns (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    shape         TEXT,
    why           TEXT,
    example       TEXT,
    evidence      INTEGER DEFAULT 0,
    created_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL,
    detail        TEXT,
    created_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    key           TEXT PRIMARY KEY,
    value         TEXT,
    updated_at    REAL NOT NULL
);
"""


def pack(vector: Sequence[float]) -> bytes:
    return array.array("f", vector).tobytes()


def unpack(blob: bytes | None) -> list[float]:
    if not blob:
        return []
    out = array.array("f")
    out.frombytes(blob)
    return list(out)


def fingerprint(*parts: str) -> str:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return digest[:32]


class Store:
    def __init__(self, path: str | None = None) -> None:
        settings = get_settings()
        settings.ensure_dirs()
        self.path = path or str(settings.db_path)
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # -- comments -----------------------------------------------------------
    def upsert_comments(self, comments: Sequence[dict[str, Any]], *, is_own: bool) -> int:
        """Insert comments we have not seen before. Returns the number added."""
        now = time.time()
        rows = [
            (
                fingerprint(c["text"], c.get("author", ""), c.get("source", "")),
                c["text"],
                c.get("author"),
                int(c.get("likes") or 0),
                c.get("url"),
                c.get("published_at"),
                c.get("source"),
                1 if is_own else 0,
                now,
            )
            for c in comments
        ]
        with self.connect() as conn:
            before = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
            conn.executemany(
                """INSERT OR IGNORE INTO comments
                   (id, text, author, likes, url, published_at, source, is_own, first_seen)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                rows,
            )
            after = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
        return after - before

    def comments_missing_embeddings(self, limit: int = 400) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT id, text FROM comments WHERE embedding IS NULL LIMIT ?", (limit,)
            ).fetchall()

    def save_embeddings(self, pairs: Sequence[tuple[str, Sequence[float]]]) -> None:
        with self.connect() as conn:
            conn.executemany(
                "UPDATE comments SET embedding = ? WHERE id = ?",
                [(pack(vec), cid) for cid, vec in pairs],
            )

    def embedded_comments(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT id, text, author, likes, url, source, is_own, embedding
                   FROM comments WHERE embedding IS NOT NULL"""
            ).fetchall()
        return [{**dict(r), "vector": unpack(r["embedding"])} for r in rows]

    def assign_clusters(self, assignments: Sequence[tuple[str, str]]) -> None:
        with self.connect() as conn:
            conn.executemany(
                "UPDATE comments SET cluster_id = ? WHERE id = ?",
                [(cluster_id, comment_id) for comment_id, cluster_id in assignments],
            )

    # -- clusters -----------------------------------------------------------
    def upsert_cluster(self, cluster: dict[str, Any]) -> None:
        now = time.time()
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT status, title FROM clusters WHERE id = ?", (cluster["id"],)
            ).fetchone()
            # Never clobber a title the owner has already acted on.
            status = existing["status"] if existing else "open"
            conn.execute(
                """INSERT INTO clusters
                   (id,title,angle,format_hint,size,unique_authors,likes,own_share,score,
                    centroid,receipts,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     title=COALESCE(excluded.title, clusters.title),
                     angle=COALESCE(excluded.angle, clusters.angle),
                     format_hint=COALESCE(excluded.format_hint, clusters.format_hint),
                     size=excluded.size,
                     unique_authors=excluded.unique_authors,
                     likes=excluded.likes,
                     own_share=excluded.own_share,
                     score=excluded.score,
                     centroid=excluded.centroid,
                     receipts=excluded.receipts,
                     updated_at=excluded.updated_at""",
                (
                    cluster["id"],
                    cluster.get("title"),
                    cluster.get("angle"),
                    cluster.get("format_hint"),
                    cluster.get("size", 0),
                    cluster.get("unique_authors", 0),
                    cluster.get("likes", 0),
                    cluster.get("own_share", 0.0),
                    cluster.get("score", 0.0),
                    pack(cluster["centroid"]) if cluster.get("centroid") else None,
                    json.dumps(cluster.get("receipts", [])),
                    status,
                    now,
                    now,
                ),
            )

    def queue(self, *, limit: int = 25, include_done: bool = False) -> list[dict[str, Any]]:
        sql = """SELECT id,title,angle,format_hint,size,unique_authors,likes,own_share,score,
                        receipts,status,updated_at
                 FROM clusters WHERE size >= ?"""
        params: list[Any] = [get_settings().min_cluster_size]
        if not include_done:
            sql += " AND status != 'done'"
        sql += " ORDER BY score DESC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["receipts"] = json.loads(item["receipts"] or "[]")
            except json.JSONDecodeError:
                item["receipts"] = []
            out.append(item)
        return out

    def set_cluster_status(self, cluster_id: str, status: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE clusters SET status = ?, updated_at = ? WHERE id = ?",
                (status, time.time(), cluster_id),
            )
        return cur.rowcount > 0

    def existing_cluster_centroids(self) -> list[tuple[str, list[float]]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, centroid FROM clusters WHERE centroid IS NOT NULL"
            ).fetchall()
        return [(r["id"], unpack(r["centroid"])) for r in rows]

    def cluster_comments(self, cluster_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT text, author, likes, url, source, is_own FROM comments
                   WHERE cluster_id = ? ORDER BY likes DESC LIMIT ?""",
                (cluster_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- posts and patterns -------------------------------------------------
    def upsert_posts(self, posts: Sequence[dict[str, Any]]) -> int:
        now = time.time()
        rows = [
            (
                fingerprint(p["hook"], p.get("author", "")),
                p["hook"],
                p.get("author"),
                int(p.get("likes") or 0),
                int(p.get("views") or 0),
                p.get("url"),
                p.get("published_at"),
                p.get("source"),
                now,
            )
            for p in posts
        ]
        with self.connect() as conn:
            before = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
            conn.executemany(
                """INSERT OR IGNORE INTO posts
                   (id,hook,author,likes,views,url,published_at,source,first_seen)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                rows,
            )
            after = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        return after - before

    def top_posts(self, limit: int = 60) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT hook, author, likes, views, url FROM posts
                   ORDER BY (likes + views / 50.0) DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def replace_patterns(self, patterns: Sequence[dict[str, Any]]) -> None:
        now = time.time()
        with self.connect() as conn:
            conn.execute("DELETE FROM patterns")
            conn.executemany(
                """INSERT INTO patterns (id,name,shape,why,example,evidence,created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                [
                    (
                        fingerprint(p.get("name", ""), str(index)),
                        p.get("name", f"pattern {index + 1}"),
                        p.get("shape"),
                        p.get("why"),
                        p.get("example"),
                        int(p.get("evidence") or 0),
                        now,
                    )
                    for index, p in enumerate(patterns)
                ],
            )

    def patterns(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT name, shape, why, example, evidence FROM patterns ORDER BY evidence DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    # -- misc ---------------------------------------------------------------
    def log_event(self, kind: str, detail: Any = None) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO events (kind, detail, created_at) VALUES (?,?,?)",
                (kind, json.dumps(detail) if detail is not None else None, time.time()),
            )

    def recent_events(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT kind, detail, created_at FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            if item.get("detail"):
                try:
                    item["detail"] = json.loads(item["detail"])
                except json.JSONDecodeError:
                    pass
            out.append(item)
        return out

    def set_kv(self, key: str, value: Any) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO kv (key,value,updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (key, json.dumps(value), time.time()),
            )

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (json.JSONDecodeError, TypeError):
            return default

    def counts(self) -> dict[str, int]:
        with self.connect() as conn:
            return {
                "comments": conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0],
                "embedded": conn.execute(
                    "SELECT COUNT(*) FROM comments WHERE embedding IS NOT NULL"
                ).fetchone()[0],
                "clusters": conn.execute("SELECT COUNT(*) FROM clusters").fetchone()[0],
                "posts": conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0],
                "patterns": conn.execute("SELECT COUNT(*) FROM patterns").fetchone()[0],
            }


_store: Store | None = None


def store() -> Store:
    global _store
    if _store is None:
        _store = Store()
    return _store
