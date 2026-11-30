"""sqlite-vec store: one row per indexed document."""

from __future__ import annotations

import sqlite3
import struct
from collections.abc import Iterable, Sequence
from pathlib import Path

import sqlite_vec

from runbook_rag.embed import EMBED_DIM


def _vec_to_blob(v: Iterable[float]) -> bytes:
    values: Sequence[float] = v if isinstance(v, Sequence) else list(v)
    if len(values) != EMBED_DIM:
        raise ValueError(f"vector has {len(values)} dimensions; the store expects {EMBED_DIM}")
    return struct.pack(f"{EMBED_DIM}f", *values)


def open_db(path: str) -> sqlite3.Connection:
    """Open (or create) the database and ensure the schema exists."""
    conn = sqlite3.connect(path)
    if not hasattr(conn, "enable_load_extension"):
        # python.org's macOS installers build sqlite3 without loadable-extension support.
        raise RuntimeError(
            "This Python's sqlite3 cannot load extensions, which sqlite-vec needs. "
            "Use a Python built with extension loading (Homebrew, uv-managed, pyenv, or "
            "most Linux distributions) — see 'Install' in the README."
        )
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.execute("CREATE TABLE IF NOT EXISTS docs (id INTEGER PRIMARY KEY, path TEXT, body TEXT)")
    # Content fingerprint, so re-indexing can skip files that have not changed.
    # Added in place on databases created before the column existed.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(docs)")}
    if "fingerprint" not in columns:
        conn.execute("ALTER TABLE docs ADD COLUMN fingerprint TEXT")
    conn.execute(
        f"CREATE VIRTUAL TABLE IF NOT EXISTS doc_vec USING vec0(id INTEGER PRIMARY KEY, "
        f"embedding FLOAT[{EMBED_DIM}])"
    )
    return conn


def fingerprint_of(conn: sqlite3.Connection, path: str) -> str | None:
    """The stored content fingerprint for `path`, or None if absent or never recorded."""
    row = conn.execute("SELECT fingerprint FROM docs WHERE path = ?", (path,)).fetchone()
    return row[0] if row else None


def upsert(
    conn: sqlite3.Connection,
    path: str,
    body: str,
    vector: list[float],
    fingerprint: str | None = None,
) -> None:
    cur = conn.execute("SELECT id FROM docs WHERE path = ?", (path,))
    row = cur.fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO docs (path, body, fingerprint) VALUES (?, ?, ?)", (path, body, fingerprint)
        )
        doc_id = cur.lastrowid
        conn.execute(
            "INSERT INTO doc_vec (id, embedding) VALUES (?, ?)",
            (doc_id, _vec_to_blob(vector)),
        )
    else:
        doc_id = row[0]
        conn.execute(
            "UPDATE docs SET body = ?, fingerprint = ? WHERE id = ?", (body, fingerprint, doc_id)
        )
        conn.execute(
            "UPDATE doc_vec SET embedding = ? WHERE id = ?",
            (_vec_to_blob(vector), doc_id),
        )
    conn.commit()


def prune(conn: sqlite3.Connection, folder: str, keep: set[str]) -> int:
    """Delete indexed documents under ``folder`` that are not in ``keep``.

    Without this, a runbook that was deleted or renamed stayed in the index and
    kept being retrieved and quoted — an outdated procedure served as current.
    Documents indexed from other folders are left alone. Returns rows removed.
    """
    root = Path(folder)
    stale = [
        (doc_id, path)
        for doc_id, path in conn.execute("SELECT id, path FROM docs").fetchall()
        if path not in keep and Path(path).is_relative_to(root)
    ]
    for doc_id, _path in stale:
        conn.execute("DELETE FROM doc_vec WHERE id = ?", (doc_id,))
        conn.execute("DELETE FROM docs WHERE id = ?", (doc_id,))
    conn.commit()
    return len(stale)


def search(
    conn: sqlite3.Connection, query_vector: list[float], top_k: int = 3
) -> list[tuple[str, str, float]]:
    """Return the top_k nearest documents as (path, body, distance) tuples."""
    # sqlite-vec KNN queries require the result count as a `k = ?` constraint;
    # a bound `LIMIT ?` is not recognised by the vec0 query planner.
    rows = conn.execute(
        """
        SELECT docs.path, docs.body, doc_vec.distance
        FROM doc_vec
        JOIN docs ON docs.id = doc_vec.id
        WHERE doc_vec.embedding MATCH ? AND k = ?
        ORDER BY doc_vec.distance
        """,
        (_vec_to_blob(query_vector), top_k),
    ).fetchall()
    return [(p, b, d) for (p, b, d) in rows]
