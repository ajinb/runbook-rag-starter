"""Re-indexing embeds only what changed."""

from __future__ import annotations

import sqlite3

import pytest
from click.testing import CliRunner

from runbook_rag import cli, naive
from runbook_rag import embed as embed_mod
from runbook_rag.embed import EMBED_DIM
from runbook_rag.store import open_db

needs_extensions = pytest.mark.skipif(
    not hasattr(sqlite3.connect(":memory:"), "enable_load_extension"),
    reason="this Python's sqlite3 cannot load extensions (python.org macOS build)",
)


@pytest.fixture
def counting_embed(monkeypatch):
    calls: list[str] = []

    def fake(text):
        calls.append(text)
        return [1.0] + [0.0] * (EMBED_DIM - 1)

    monkeypatch.setattr(naive, "embed", fake)
    return calls


def _folder(tmp_path):
    folder = tmp_path / "runbooks"
    folder.mkdir()
    (folder / "a.md").write_text("restart the pod")
    (folder / "b.md").write_text("fail over the db")
    return folder


@needs_extensions
def test_second_run_embeds_nothing(tmp_path, counting_embed):
    folder, db = _folder(tmp_path), str(tmp_path / "rb.db")
    stats: dict = {}
    assert naive.index_folder(str(folder), db, stats=stats) == 2
    assert stats == {"embedded": 2, "unchanged": 0, "removed": 0}
    assert naive.index_folder(str(folder), db, stats=stats) == 2
    assert stats == {"embedded": 0, "unchanged": 2, "removed": 0}
    assert len(counting_embed) == 2


@needs_extensions
def test_only_edited_files_are_re_embedded(tmp_path, counting_embed):
    folder, db = _folder(tmp_path), str(tmp_path / "rb.db")
    naive.index_folder(str(folder), db)
    (folder / "b.md").write_text("fail over the db, then verify replication lag")
    stats: dict = {}
    naive.index_folder(str(folder), db, stats=stats)
    assert stats["embedded"] == 1 and counting_embed[-1].startswith("fail over the db, then")
    body = open_db(db).execute("SELECT body FROM docs WHERE path LIKE '%b.md'").fetchone()[0]
    assert "replication lag" in body


@needs_extensions
def test_force_and_model_change_re_embed_everything(tmp_path, counting_embed, monkeypatch):
    folder, db = _folder(tmp_path), str(tmp_path / "rb.db")
    naive.index_folder(str(folder), db)
    stats: dict = {}
    naive.index_folder(str(folder), db, force=True, stats=stats)
    assert stats["embedded"] == 2
    monkeypatch.setattr(embed_mod, "_EMBED_MODEL", "text-embedding-3-large")
    naive.index_folder(str(folder), db, stats=stats)
    assert stats["embedded"] == 2  # vectors from another model are not reused


@needs_extensions
def test_databases_from_before_the_column_are_upgraded(tmp_path, counting_embed):
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE docs (id INTEGER PRIMARY KEY, path TEXT, body TEXT)")
    conn.commit()
    conn.close()
    folder = _folder(tmp_path)
    stats: dict = {}
    naive.index_folder(str(folder), db, stats=stats)  # old rows have no fingerprint
    assert stats["embedded"] == 2


@needs_extensions
def test_cli_reports_the_breakdown(tmp_path, counting_embed):
    folder, db = _folder(tmp_path), str(tmp_path / "rb.db")
    runner = CliRunner()
    runner.invoke(cli.main, ["index", str(folder), "--db", db])
    out = runner.invoke(cli.main, ["index", str(folder), "--db", db]).output
    assert "0 embedded, 2 unchanged, 0 removed" in out
    out = runner.invoke(cli.main, ["index", str(folder), "--db", db, "--force"]).output
    assert "2 embedded" in out


def test_fingerprint_changes_with_body_and_model(monkeypatch):
    a = naive._fingerprint("x")
    assert a == naive._fingerprint("x") and a != naive._fingerprint("y")
    monkeypatch.setattr(embed_mod, "_EMBED_MODEL", "other")
    assert naive._fingerprint("x") != a
