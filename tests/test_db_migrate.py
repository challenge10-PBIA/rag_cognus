"""Spec 041 AC-6, AC-7, AC-15: cópia SQLite → Postgres re-executável, sem apagar nada."""

import hashlib
import json
import sqlite3

import pytest

from rag_cognus.api.store import INTERRUPTED, PostgresStore, SqliteStore
from rag_cognus.auth import PENDING_OWNER
from rag_cognus.db_migrate import migrate_sqlite, read_sqlite


def _digest(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def legacy(tmp_path):
    """SQLite com dados reais de exemplo + um registro antigo e pendências de outro processo."""
    folder = tmp_path / "app"
    store = SqliteStore(folder)
    store.save_profile("Ana", 15, {"cor": "azul"})
    store.set_state("coach", {"dica": 1})
    for n in range(3):
        store.save_session(
            {"session_id": f"s{n}", "created_at": f"2026-11-0{n + 1}T10:00:00+00:00"}
            | {"transcript": ["a", "b", "c"][: n + 1]},
            {"session_id": f"s{n}", "words": n + 1},
            b"RIFF" + bytes([n]),
        )
    store.add_habit("2026-11-02T10:00:00+00:00", "Respirar", "s1", "ex-1")
    store.add_habit("2026-11-03T10:00:00+00:00", "Pausar", None)
    store.create_evaluation("ask-1", "2026-11-02T11:00:00+00:00", "pending", "juiz")
    store._db.close()
    raw = sqlite3.connect(folder / "cognus.db")
    old = {"session_id": "old", "created_at": "2026-10-01T10:00:00+00:00", "transcript": ["x"]}
    old |= {"mode_result": {"kind": "pitch_venda", "verdict": "aprovado"}}
    old |= {"mode_result_status": "pending"}
    raw.execute(
        "INSERT INTO sessions (id, created_at, result_json, record_json) VALUES (?, ?, ?, ?)",
        ("old", old["created_at"], json.dumps(old), json.dumps({"minutes": 3})),
    )
    raw.commit()
    raw.close()
    return folder


def test_read_sqlite_applies_startup_fixes_without_writing(legacy):  # AC-7, AC-15
    db = legacy / "cognus.db"
    before = _digest(db)
    data = read_sqlite(db)
    assert _digest(db) == before
    assert {k: len(v) for k, v in data["tables"].items()} == {
        "users": 0,  # só o dono pendente, que o Postgres já cria (spec 042)
        "profile": 1,
        "sessions": 4,
        "habits": 2,
        "evaluations": 1,
        "app_state": 1,
    }
    old = next(r for r in data["tables"]["sessions"] if r["id"] == "old")
    assert old["record"] == {"minutes": 3, "session_id": "old", "words": 1, "pitch": "aprovado"}
    assert old["result"]["mode_result_status"] == "error"
    assert data["tables"]["evaluations"][0]["status"] == "error"
    assert data["tables"]["evaluations"][0]["error"] == INTERRUPTED


def test_read_sqlite_refuses_missing_file(tmp_path):  # AC-6
    with pytest.raises(FileNotFoundError):
        read_sqlite(tmp_path / "nada.db")
    assert not (tmp_path / "nada.db").exists()  # o modo ro não cria arquivo


@pytest.mark.postgres
def test_migrate_twice_copies_once_and_keeps_sources(legacy, tmp_path, pg_url):  # AC-6, AC-15
    db = legacy / "cognus.db"
    wavs = {p.name: _digest(p) for p in (legacy / "sessions").glob("*.wav")}
    before = _digest(db)
    first = migrate_sqlite(db, pg_url, backup_dir=tmp_path / "backup")
    assert first["ok"], first
    assert first["tables"]["sessions"]["inserted"] == 4
    again = migrate_sqlite(db, pg_url, backup_dir=tmp_path / "backup")
    assert again["ok"], again
    assert {t: v["inserted"] for t, v in again["tables"].items()} == dict.fromkeys(
        again["tables"], 0
    )
    assert _digest(db) == before
    assert {p.name: _digest(p) for p in (legacy / "sessions").glob("*.wav")} == wavs
    assert len(list((tmp_path / "backup").glob("cognus-*.db"))) == 2
    assert first["missing_audio"] == ["old"]
    pg = PostgresStore(legacy, pg_url)
    assert len(pg.sessions()) == 4
    copied = [h.copy() for h in read_sqlite(db)["tables"]["habits"]]
    assert all(h.pop("user_id") == PENDING_OWNER for h in copied)
    assert pg.habits() == copied
    assert pg.add_habit("2026-11-04T10:00:00+00:00", "Novo", None)["id"] == 3
    assert pg.evaluation("ask-1")["error"] == INTERRUPTED
    assert pg.profile() == {"name": "Ana", "daily_goal_minutes": 15, "mascot": {"cor": "azul"}}
    assert pg.state("coach") == {"dica": 1}
    assert pg.state("migrated_from_sqlite_at")
    pg.close()


@pytest.mark.postgres
def test_dry_run_writes_nothing(legacy, tmp_path, pg_url):  # AC-7
    report = migrate_sqlite(legacy / "cognus.db", pg_url, dry_run=True, backup_dir=tmp_path / "b")
    assert report["dry_run"] and report["tables"]["sessions"]["inserted"] == 4
    assert not (tmp_path / "b").exists()
    import psycopg

    with psycopg.connect(pg_url) as conn:
        exists = conn.execute("SELECT to_regclass('app.sessions')").fetchone()[0]
        count = conn.execute("SELECT count(*) FROM app.sessions").fetchone()[0] if exists else 0
    assert count == 0


@pytest.mark.postgres
def test_divergent_row_is_reported_and_update_fixes_it(legacy, tmp_path, pg_url):  # AC-6
    migrate_sqlite(legacy / "cognus.db", pg_url, backup_dir=tmp_path / "b")
    pg = PostgresStore(tmp_path / "pg", pg_url)
    pg.save_profile("Outro nome", 30)
    pg.close()
    report = migrate_sqlite(legacy / "cognus.db", pg_url, backup_dir=tmp_path / "b")
    assert not report["ok"] and report["tables"]["profile"]["mismatched"] == [PENDING_OWNER]
    fixed = migrate_sqlite(legacy / "cognus.db", pg_url, update=True, backup_dir=tmp_path / "b")
    assert fixed["ok"] and fixed["tables"]["profile"]["updated"] == 1


def test_cli_db_commands_require_database_url(monkeypatch, capsys):  # AC-6
    import sys

    from rag_cognus import cli

    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("RAG_RETRIEVER", raising=False)
    for command in ("db-migrate", "embed-gold"):
        monkeypatch.setattr(sys, "argv", ["rag-cognus", command])
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        assert exit_info.value.code == 2
        assert "DATABASE_URL" in capsys.readouterr().err


def _user(store) -> str:
    import uuid

    user_id = str(uuid.uuid4())
    store.create_user(
        {
            "id": user_id,
            "email": f"{user_id}@x.com",
            "name": "Dono",
            "password_hash": "h",
            "created_at": "2026-11-29T00:00:00+00:00",
            "privacy_version": 1,
        }
    )
    return user_id


@pytest.mark.postgres
def test_rerun_after_first_signup_never_takes_data_back(legacy, tmp_path, pg_url):  # 042 + AC-6
    db = legacy / "cognus.db"
    migrate_sqlite(db, pg_url, backup_dir=tmp_path / "b")
    pg = PostgresStore(legacy, pg_url)
    owner = _user(pg)
    pg.claim_pending(owner)
    # Dados do SQLite antigo são do dono pendente; já assumidos, o --update os devolveria.
    with pytest.raises(ValueError, match="--owner"):
        migrate_sqlite(db, pg_url, update=True, backup_dir=tmp_path / "b")
    mine = pg.for_user(owner)
    assert len(mine.sessions()) == 4 and pg.sessions() == []
    report = migrate_sqlite(db, pg_url, owner=owner, backup_dir=tmp_path / "b")
    assert report["ok"], report
    assert all(t["inserted"] == 0 for t in report["tables"].values())
    assert pg.profile()["name"] != "Ana"  # nenhum perfil pendente recriado
    assert report["missing_audio"] == ["old"]  # áudio procurado na pasta do dono
    pg.close()
