"""The 40-line core: index a folder of Markdown files, answer questions from them.

This is deliberately minimal. See the README for the production knobs this skips.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from anthropic import Anthropic

from runbook_rag import embed as _embed_mod
from runbook_rag.embed import EMBED_DIM, embed
from runbook_rag.store import fingerprint_of, open_db, prune, search, upsert

_ANSWER_MODEL = os.environ.get("RUNBOOK_RAG_ANSWER_MODEL", "claude-sonnet-5-5")
_MAX_TOKENS = 4096  # thinking counts against this on current models


def _top_k() -> int:
    raw = os.environ.get("RUNBOOK_RAG_TOP_K", "3")
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"RUNBOOK_RAG_TOP_K must be an integer, got {raw!r}") from None
    if value < 1:
        raise ValueError(f"RUNBOOK_RAG_TOP_K must be at least 1, got {value}")
    return value


_SYSTEM_PROMPT = """You are an SRE assistant answering questions from a curated set of runbooks.

Rules:
- Answer ONLY from the provided runbook excerpts.
- If the excerpts do not contain the answer, say so plainly. Do not guess.
- Quote the source file path for each claim.
"""


def _fingerprint(body: str) -> str:
    """Identifies the embedding a body would get: the text *and* the model that embeds it,
    so switching RUNBOOK_RAG_EMBED_MODEL re-embeds everything instead of mixing spaces."""
    key = f"{_embed_mod._EMBED_MODEL}\0{EMBED_DIM}\0{body}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def index_folder(
    folder: str, db_path: str, *, force: bool = False, stats: dict[str, int] | None = None
) -> int:
    """Index every Markdown file under `folder`. Returns the number indexed.

    Files whose content (and embedding model) are unchanged since the last run
    are not re-embedded — the embedding call is the only part that costs money.
    `force=True` re-embeds everything. Documents previously indexed from
    `folder` whose files are gone (deleted, renamed, emptied) are removed, so
    they can no longer be cited. Pass a dict as `stats` to get the counts back
    (`embedded`, `unchanged`, `removed`).
    """
    conn = open_db(db_path)
    counts = {"embedded": 0, "unchanged": 0, "removed": 0}
    seen: set[str] = set()
    for md_path in sorted(Path(folder).rglob("*.md")):
        body = md_path.read_text(encoding="utf-8")
        if not body.strip():
            continue
        path = str(md_path)
        seen.add(path)
        fp = _fingerprint(body)
        if not force and fingerprint_of(conn, path) == fp:
            counts["unchanged"] += 1
            continue
        upsert(conn, path, body, embed(body), fingerprint=fp)
        counts["embedded"] += 1
    counts["removed"] = prune(conn, folder, seen)
    if stats is not None:
        stats.update(counts)
    return counts["embedded"] + counts["unchanged"]


def ask(question: str, db_path: str) -> tuple[str, list[str]]:
    """Answer `question` from the indexed runbooks. Returns (answer, sources)."""
    conn = open_db(db_path)
    hits = search(conn, embed(question), top_k=_top_k())
    if not hits:
        return ("No runbooks have been indexed yet. Run `runbook-rag index <folder>` first.", [])

    context = "\n\n---\n\n".join(f"# Source: {p}\n\n{b}" for (p, b, _d) in hits)
    user = f"Question: {question}\n\nRunbook excerpts:\n\n{context}"

    client = Anthropic()
    response = client.messages.create(
        model=_ANSWER_MODEL,
        max_tokens=_MAX_TOKENS,
        system=_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user}],
    )
    sources = [p for (p, _b, _d) in hits]
    if response.stop_reason == "refusal":
        return ("The model declined to answer this question.", sources)
    answer = "".join(block.text for block in response.content if block.type == "text").strip()
    if response.stop_reason == "max_tokens":
        # A runbook answer cut off mid-procedure must not read as complete.
        answer += f"\n\n[answer truncated at max_tokens={_MAX_TOKENS}; it is incomplete]"
    return (answer, sources)
