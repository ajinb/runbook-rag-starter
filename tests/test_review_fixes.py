"""Regression tests for the 2026-11 review: stale runbooks, oversized
documents, embedding width, and truncated or refused answers."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from runbook_rag import embed as embed_mod
from runbook_rag import naive
from runbook_rag.embed import EMBED_DIM, MAX_EMBED_CHARS
from runbook_rag.store import _vec_to_blob, open_db, prune, search, upsert

needs_extensions = pytest.mark.skipif(
    not hasattr(sqlite3.connect(":memory:"), "enable_load_extension"),
    reason="this Python's sqlite3 cannot load extensions (python.org macOS build)",
)


def _vec(*leading: float) -> list[float]:
    return list(leading) + [0.0] * (EMBED_DIM - len(leading))


# --------------------------------------------------------------------------- stale documents


@needs_extensions
def test_reindex_drops_deleted_and_renamed_runbooks(tmp_path, monkeypatch):
    folder = tmp_path / "runbooks"
    folder.mkdir()
    (folder / "old-failover.md").write_text("Fail over by restarting the primary.")
    (folder / "certs.md").write_text("Renew certificates with certbot.")
    monkeypatch.setattr(naive, "embed", lambda text: _vec(1.0))
    db = str(tmp_path / "rb.db")

    assert naive.index_folder(str(folder), db) == 2
    (folder / "old-failover.md").unlink()
    (folder / "certs.md").rename(folder / "cert-renewal.md")
    assert naive.index_folder(str(folder), db) == 1

    paths = {p for (p, _b, _d) in search(open_db(db), _vec(1.0), top_k=10)}
    assert paths == {str(folder / "cert-renewal.md")}


@needs_extensions
def test_prune_leaves_other_folders_alone(tmp_path):
    conn = open_db(str(tmp_path / "rb.db"))
    upsert(conn, "teamA/a.md", "a", _vec(1.0))
    upsert(conn, "teamA/gone.md", "gone", _vec(1.0))
    upsert(conn, "teamB/b.md", "b", _vec(1.0))
    assert prune(conn, "teamA", keep={"teamA/a.md"}) == 1
    remaining = {p for (p,) in conn.execute("SELECT path FROM docs")}
    assert remaining == {"teamA/a.md", "teamB/b.md"}
    assert conn.execute("SELECT count(*) FROM doc_vec").fetchone()[0] == 2


# --------------------------------------------------------------------------- embedding


class _FakeOpenAI:
    def __init__(self, width: int = EMBED_DIM):
        self.calls: list[dict] = []
        self.width = width
        self.embeddings = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(data=[SimpleNamespace(embedding=[0.0] * self.width)])


def test_long_documents_are_clipped_for_the_embedding_call(monkeypatch):
    fake = _FakeOpenAI()
    monkeypatch.setattr(embed_mod, "_client", fake)
    embed_mod.embed("x" * (MAX_EMBED_CHARS * 3))
    assert len(fake.calls[0]["input"]) == MAX_EMBED_CHARS


def test_text_embedding_3_models_are_asked_for_the_store_width(monkeypatch):
    fake = _FakeOpenAI()
    monkeypatch.setattr(embed_mod, "_client", fake)
    monkeypatch.setattr(embed_mod, "_EMBED_MODEL", "text-embedding-3-large")
    embed_mod.embed("hello")
    assert fake.calls[0]["dimensions"] == EMBED_DIM


def test_wrong_width_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(embed_mod, "_client", _FakeOpenAI(width=768))
    monkeypatch.setattr(embed_mod, "_EMBED_MODEL", "some-other-model")
    with pytest.raises(ValueError, match="expects 1536"):
        embed_mod.embed("hello")


def test_vec_to_blob_rejects_the_wrong_width():
    with pytest.raises(ValueError, match="expects"):
        _vec_to_blob([0.0] * 3072)


# --------------------------------------------------------------------------- answers


def _stub_answer(monkeypatch, *, stop_reason: str, text: str = "Step 1. Promote the replica."):
    monkeypatch.setattr(naive, "open_db", lambda path: None)
    monkeypatch.setattr(naive, "embed", lambda q: _vec(1.0))
    monkeypatch.setattr(naive, "search", lambda conn, v, top_k: [("db-failover.md", "body", 0.1)])

    class FakeAnthropic:
        def __init__(self):
            self.messages = SimpleNamespace(
                create=lambda **kw: SimpleNamespace(
                    stop_reason=stop_reason,
                    content=[SimpleNamespace(type="text", text=text)],
                )
            )

    monkeypatch.setattr(naive, "Anthropic", FakeAnthropic)


def test_truncated_answer_is_marked_incomplete(monkeypatch):
    _stub_answer(monkeypatch, stop_reason="max_tokens")
    answer, sources = naive.ask("how do I fail over?", "unused.db")
    assert "incomplete" in answer and sources == ["db-failover.md"]


def test_refusal_is_reported_not_returned_as_empty(monkeypatch):
    _stub_answer(monkeypatch, stop_reason="refusal", text="")
    answer, _ = naive.ask("how do I fail over?", "unused.db")
    assert "declined" in answer


@pytest.mark.parametrize("value", ["three", "0", "-1"])
def test_bad_top_k_is_a_clear_error(monkeypatch, value):
    monkeypatch.setenv("RUNBOOK_RAG_TOP_K", value)
    with pytest.raises(ValueError, match="RUNBOOK_RAG_TOP_K"):
        naive._top_k()
