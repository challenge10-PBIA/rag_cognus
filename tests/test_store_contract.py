"""Spec 041 AC-2..AC-5: SqliteStore e PostgresStore devolvem o mesmo para o mesmo roteiro."""

import dataclasses

import pytest

from rag_cognus.api.store import INTERRUPTED, PostgresStore, SqliteStore, Store, open_store
from rag_cognus.config import Settings


def scenario(store) -> list:
    """Roteiro com todos os métodos públicos; devolve o que cada chamada retornou."""
    out = [store.profile(), store.state("coach", {"padrao": True})]
    out.append(store.save_profile("Ana", 15, {"cor": "azul", "acessorio": "oculos"}))
    out.append(store.save_profile("Ana B", 20))  # None mantém o mascote
    store.set_state("coach", {"b": 2, "a": 1})
    store.set_state("vazio", None)
    out += [store.state("coach"), store.state("vazio", "padrao"), store.state("nada", 7)]
    for n, created in enumerate(["2026-11-01T10:00:00+00:00", "2026-11-02T09:00:00+00:00"]):
        result = {
            "session_id": f"s{n}",
            "created_at": created,
            "transcript": ["olá", "mundo"],
            "z": 1,
            "a": {"y": 2, "b": 1.5},
        }
        store.save_session(result, {"session_id": f"s{n}", "words": 2, "zz": n}, b"RIFF" + bytes(n))
    store.update_session("s0", {"mode_result_status": "done", "a": {"novo": True}})
    store.update_session("nao-existe", {"x": 1})
    store.update_record("s1", {"pitch": "aprovado"})
    out += [store.session("s0"), store.session("nao-existe"), store.sessions(), store.records()]
    out.append(store.audio_path("s1").read_bytes())
    out.append(store.audio_path("../s1") is not None)
    out.append(store.audio_path("nao-existe"))
    out.append(store.add_habit("2026-11-02T10:00:00+00:00", "Respirar", "s1", "ex-1"))
    out.append(store.add_habit("2026-11-03T10:00:00+00:00", "Pausar", None))
    out.append(store.habits())
    store.create_evaluation("ask-1", "2026-11-02T11:00:00+00:00", "pending", "juiz")
    out.append(store.evaluation("ask-1"))
    store.finish_evaluation(
        "ask-1",
        "2026-11-02T11:01:00+00:00",
        "done",
        metrics={"fidelidade": 0.9, "a": 1},
        judges=[{"name": "fidelidade", "score": 0.9}],
        mlflow_logged=True,
    )
    store.create_evaluation("ask-2", "2026-11-02T12:00:00+00:00", "pending", None)
    out += [store.evaluation("ask-1"), store.evaluation("ask-2"), store.evaluation("nada")]
    return out


def test_sqlite_store_is_the_default_store(tmp_path):  # AC-2
    assert Store is SqliteStore
    assert isinstance(open_store(Settings(), tmp_path), SqliteStore)


def test_open_store_picks_postgres_by_database_url(tmp_path, monkeypatch):  # AC-3
    seen = {}

    class FakePg:
        def __init__(self, folder, url):
            seen.update(folder=folder, url=url)

    monkeypatch.setattr("rag_cognus.api.store.PostgresStore", FakePg)
    settings = dataclasses.replace(
        Settings(), database_url="postgresql://cognus:x@127.0.0.1:5432/cognus"
    )
    assert isinstance(open_store(settings, tmp_path), FakePg)
    assert seen == {"folder": tmp_path, "url": "postgresql://cognus:x@127.0.0.1:5432/cognus"}


def test_sqlite_scenario_runs(tmp_path):  # AC-4 (lado SQLite, sempre)
    out = scenario(SqliteStore(tmp_path))
    assert out[2]["mascot"] == {"cor": "azul", "acessorio": "oculos"}
    assert out[3]["mascot"] == {"cor": "azul", "acessorio": "oculos"}
    assert [s["session_id"] for s in out[9]] == ["s1", "s0"]


@pytest.mark.postgres
def test_postgres_matches_sqlite(tmp_path, pg_url):  # AC-4
    expected = scenario(SqliteStore(tmp_path / "sqlite"))
    got = scenario(PostgresStore(tmp_path / "pg", pg_url))
    assert got == expected
    # Ordem das chaves preservada (o app mobile pode iterar objetos na ordem do JSON).
    assert list(got[7]) == list(expected[7])
    assert list(got[7]["a"]) == list(expected[7]["a"])


@pytest.mark.postgres
def test_postgres_reopen_interrupts_pending(tmp_path, pg_url):  # AC-5
    store = PostgresStore(tmp_path, pg_url)
    store.create_evaluation("ask-9", "2026-11-02T11:00:00+00:00", "pending", "juiz")
    store.save_session(
        {"session_id": "p1", "created_at": "2026-11-02T11:00:00+00:00", "transcript": []}
        | {"mode_result_status": "pending"},
        {"session_id": "p1", "words": 0},
        b"",
    )
    store.close()
    again = PostgresStore(tmp_path, pg_url)
    assert again.evaluation("ask-9")["status"] == "error"
    assert again.evaluation("ask-9")["error"] == INTERRUPTED
    session = again.session("p1")
    assert session["mode_result_status"] == "error"
    assert session["mode_result_error"] == INTERRUPTED
    again.close()


@pytest.mark.postgres
def test_postgres_habit_ids_continue_after_reopen(tmp_path, pg_url):  # AC-4
    store = PostgresStore(tmp_path, pg_url)
    first = store.add_habit("2026-11-02T10:00:00+00:00", "a", None)
    store.close()
    again = PostgresStore(tmp_path, pg_url)
    assert again.add_habit("2026-11-02T10:00:00+00:00", "b", None)["id"] == first["id"] + 1
    again.close()


@pytest.mark.postgres
def test_concurrent_claim_moves_audio_only_with_the_rows(tmp_path, pg_url):  # spec 042 AC-7
    import threading
    import time
    import uuid

    import psycopg

    from rag_cognus.auth import PENDING_OWNER

    store = PostgresStore(tmp_path, pg_url)
    for n in range(2):
        store.save_session(
            {"session_id": f"s{n}", "created_at": f"2026-11-0{n + 1}T10:00:00+00:00"},
            {"session_id": f"s{n}", "words": 0},
            b"RIFF",
        )
    users = []
    for _ in range(2):
        user_id = str(uuid.uuid4())
        store.create_user(
            {
                "id": user_id,
                "email": f"{user_id}@x.com",
                "name": "x",
                "password_hash": "h",
                "created_at": "2026-11-29T00:00:00+00:00",
                "privacy_version": 1,
            }
        )
        users.append(user_id)
    first, second = users
    # O primeiro cadastro está no meio do claim (linhas trocadas, sem commit) quando o segundo
    # começa: o segundo não pode levar os áudios de sessões que não ficaram com ele.
    other = psycopg.connect(pg_url)
    other.execute("UPDATE app.sessions SET user_id = %s WHERE user_id = %s", (first, PENDING_OWNER))
    thread = threading.Thread(target=store.claim_pending, args=(second,))
    thread.start()
    time.sleep(0.5)
    other.commit()
    other.close()
    thread.join()
    store._move_pending_audio(first, ["s0", "s1"])
    assert store.for_user(second).sessions() == []
    assert store.for_user(first).audio_path("s0") is not None
    store.close()
