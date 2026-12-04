"""Spec 043 AC-4/AC-5: apagar do MLflow e da base legada sem deixar cópia (BD Vector Cognus)."""

import dataclasses
import json
import uuid
from pathlib import Path

import mlflow
import pytest
from mlflow import MlflowClient

from rag_cognus.api.store import PostgresStore, SqliteStore
from rag_cognus.config import Settings
from rag_cognus.privacy_purge import (
    TOMBSTONE,
    MlflowPurger,
    legacy_purged,
    purge_legacy,
    purge_user,
    retry_purge_queue,
    trace_user_tags,
    user_tag,
)


@pytest.fixture
def tracking(tmp_path):
    """MLflow próprio do teste (sqlite + artefatos em disco), para contar o que sobra."""
    uri = f"sqlite:///{tmp_path / 'mlflow.db'}"
    previous = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(uri)
    client = MlflowClient(tracking_uri=uri)
    exp = client.create_experiment("online", artifact_location=str(tmp_path / "artifacts"))
    mlflow.set_experiment(experiment_id=exp)
    yield uri, exp
    mlflow.set_tracking_uri(previous)


def _trace(tags=None, text="pergunta pessoal") -> str:
    @mlflow.trace(name="ask")
    def ask(query):
        if tags:
            mlflow.update_current_trace(tags=tags)
        return query

    ask(text)
    mlflow.flush_trace_async_logging()
    return mlflow.get_last_active_trace_id()


def _artifacts(uri, trace_id) -> Path:
    """Pasta do traces.json. Em produção o MLflow grava; no pytest, depois de trocar de tracking
    URI, ele pode não gravar: o teste cria o arquivo para cobrir a remoção dos artefatos."""
    info = MlflowClient(tracking_uri=uri).get_trace(trace_id).info
    folder = Path(info.tags["mlflow.artifactLocation"].removeprefix("file://"))
    if not (folder / "traces.json").exists():
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "traces.json").write_text('{"request": "pergunta pessoal"}')
    return folder


def _left(uri, exp) -> set[str]:
    return {t.info.trace_id for t in MlflowClient(tracking_uri=uri).search_traces(locations=[exp])}


class DownPurger:
    """MLflow fora do ar: toda chamada falha."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise ConnectionError("MLflow fora do ar")

        return fail


def test_user_tag_is_pseudonymous():  # AC-4
    user = str(uuid.uuid4())
    assert user_tag(user) == user_tag(user) and user not in user_tag(user)
    assert trace_user_tags(user) == {"cognus.user": user_tag(user)}
    assert user_tag(user) != user_tag(str(uuid.uuid4()))


def test_purge_user_deletes_tagged_traces_and_their_artifacts(tracking, tmp_path):  # AC-4
    uri, exp = tracking
    me, other = str(uuid.uuid4()), str(uuid.uuid4())
    mine = [_trace(trace_user_tags(me)) for _ in range(2)]
    theirs = _trace(trace_user_tags(other))
    folders = [_artifacts(uri, t) for t in mine]
    assert all(f.exists() for f in folders)
    settings = dataclasses.replace(Settings(), tracking_uri=uri)
    result = purge_user(settings, me, folder=tmp_path / "app")
    assert result["mlflow_traces"] == 2 and result["mlflow_pending"] == 0
    assert _left(uri, exp) == {theirs}
    assert not any(f.exists() for f in folders)  # o traces.json também some
    assert _artifacts(uri, theirs).exists()
    again = purge_user(settings, me, folder=tmp_path / "app")
    assert again["mlflow_traces"] == 0 and again["mlflow_pending"] == 0  # idempotente


def test_mlflow_down_keeps_ids_only_queue_and_retry_finishes(tracking, tmp_path):  # AC-4
    uri, exp = tracking
    me = str(uuid.uuid4())
    trace = _trace(trace_user_tags(me), text="conteúdo que não pode ir para a fila")
    settings = dataclasses.replace(Settings(), tracking_uri=uri)
    folder = tmp_path / "app"
    down = purge_user(settings, me, folder=folder, purger=DownPurger())
    assert down["mlflow_pending"] == 1 and down["mlflow_traces"] == 0
    raw = (folder / "purge_queue.json").read_text()
    assert "conteúdo" not in raw and me not in raw  # só o pseudônimo
    assert retry_purge_queue(settings, folder=folder, purger=DownPurger())["pending"] == 1
    done = retry_purge_queue(settings, folder=folder)
    assert done == {"traces": 1, "records": 0, "runs": 0, "pending": 0}
    assert trace not in _left(uri, exp)
    assert not (folder / "purge_queue.json").exists()
    assert retry_purge_queue(settings, folder=folder)["pending"] == 0


def test_legacy_traces_before_first_signup_except_batch_eval(tracking, tmp_path):  # AC-5
    uri, exp = tracking
    old = _trace()  # era de um usuário só: sem tag
    with mlflow.start_run():
        batch = _trace(text="pergunta do dataset golden")  # avaliação em lote: fica
    cutoff = MlflowClient(tracking_uri=uri).get_trace(batch).info.timestamp_ms + 1
    from datetime import UTC, datetime

    before = datetime.fromtimestamp(cutoff / 1000, UTC).isoformat()
    later = _trace(trace_user_tags(str(uuid.uuid4())))
    settings = dataclasses.replace(Settings(), tracking_uri=uri)
    result = purge_user(settings, str(uuid.uuid4()), legacy_before=before, folder=tmp_path / "app")
    assert result["mlflow_traces"] == 1
    assert _left(uri, exp) == {batch, later} and old not in _left(uri, exp)


def _legacy_folder(tmp_path) -> Path:
    folder = tmp_path / "app"
    store = SqliteStore(folder)
    store.save_profile("Dono", 10)
    store.save_session(
        {"session_id": "s1", "created_at": "2026-11-01T10:00:00+00:00"},
        {"session_id": "s1", "words": 0},
        b"RIFF",
    )
    store._db.close()
    (folder / "backup").mkdir()
    (folder / "backup" / "cognus-20261129-120000.db").write_bytes(b"copia")
    (folder / "sessions" / "orfa.wav").write_bytes(b"RIFF")
    (folder / "cognus.pre-042.db").write_bytes(b"copia")  # backup do SqliteStore (spec 042)
    return folder


def _user(store) -> str:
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


def test_claim_marks_the_legacy_owner_sqlite(tmp_path):  # AC-5
    store = SqliteStore(_legacy_folder(tmp_path))
    owner, other = _user(store), _user(store)
    assert not store.is_legacy_owner(owner)
    store.claim_pending(owner)
    assert store.is_legacy_owner(owner) and not store.is_legacy_owner(other)
    claim = store.legacy_claim()
    assert claim["user_id"] == owner and claim["claimed_at"]
    # Apagar os dados do dono não apaga a marca (ela fica com o dono pendente).
    store.for_user(owner).set_state("coach", {"x": 1})
    assert store.for_user(owner).state("legacy_owner") is None


def test_purge_legacy_with_postgres_removes_every_copy(tmp_path):  # AC-5
    folder = _legacy_folder(tmp_path)
    (folder / "cognus.db-wal").write_bytes(b"")
    user_dir = folder / "sessions" / str(uuid.uuid4())
    user_dir.mkdir()
    (user_dir / "s9.wav").write_bytes(b"RIFF")
    result = purge_legacy(folder, live_sqlite=False)
    assert result["files"] == 6  # db, -wal, pre-042, 1 backup, s1.wav, orfa.wav
    assert not (folder / "cognus.db").exists() and not (folder / "backup").exists()
    assert not list((folder / "sessions").glob("*.wav"))
    assert (user_dir / "s9.wav").exists()  # pasta de outro usuário fica
    tomb = json.loads((folder / TOMBSTONE).read_text())
    assert set(tomb) == {"legacy_purged_at", "files"} and legacy_purged(folder)
    assert purge_legacy(folder, live_sqlite=False)["files"] == 0  # idempotente


def test_purge_legacy_keeps_the_live_sqlite(tmp_path):  # AC-5
    folder = _legacy_folder(tmp_path)
    result = purge_legacy(folder, live_sqlite=True)
    assert (folder / "cognus.db").exists() and not (folder / "cognus.pre-042.db").exists()
    assert result["files"] == 4  # pre-042, 1 backup, s1.wav, orfa.wav


def test_db_migrate_refuses_after_purge(tmp_path):  # AC-5
    from rag_cognus.db_migrate import migrate_sqlite

    folder = _legacy_folder(tmp_path)
    purge_legacy(folder, live_sqlite=True)
    with pytest.raises(ValueError, match="LGPD"):
        migrate_sqlite(folder / "cognus.db", "postgresql://x@127.0.0.1:1/nada")


def test_real_purger_is_the_default(tracking):
    uri, _ = tracking
    assert isinstance(MlflowPurger(dataclasses.replace(Settings(), tracking_uri=uri)), object)


# ---------- Postgres real (TEST_DATABASE_URL) ----------
@pytest.mark.postgres
def test_purge_user_postgres_rows_records_and_queue(tracking, tmp_path, pg_url):  # AC-4
    from rag_cognus.ml_store import MlStore, record_online_ask

    uri, exp = tracking
    settings = dataclasses.replace(
        Settings(), tracking_uri=uri, database_url=pg_url, online_experiment="online"
    )
    PostgresStore(tmp_path / "app", pg_url).close()  # schema app (dono pendente)
    me, other = str(uuid.uuid4()), str(uuid.uuid4())
    out = {"response": "r", "abstained": False, "retrieved_chunk_ids": ["a"]}
    scored = {"metrics": {"x": 1.0}, "judges": []}
    for user, ask in ((me, "a1"), (me, "a2"), (other, "b1")):
        trace = _trace(trace_user_tags(user), text=f"pergunta {ask}")
        record_online_ask(
            settings,
            ask,
            created_at="2026-11-29T10:00:00+00:00",
            query=f"pergunta {ask}",
            niche=None,
            output=out,
            scored=scored,
            trace_id=trace,
            user_id=user,
        )
    ml = MlStore(pg_url)
    ml.save_results("fp", "cognus-online-asks", "r1", {"ask-a1": {"x": 1.0}, "ask-b1": {"x": 0}})
    # MLflow fora do ar: o banco é limpo mesmo assim; a fila só tem ids.
    down = purge_user(settings, me, purger=DownPurger())
    assert down["asks"] == 2 and down["mlflow_pending"] >= 3
    assert ml.ask("a1") is None and ml.ask("b1") is not None
    assert ml.results("fp", "cognus-online-asks") == {"ask-b1": {"x": 0}}
    assert [c["case_id"] for c in ml.cases("cognus-online-asks")] == ["ask-b1"]
    import psycopg

    with psycopg.connect(pg_url) as conn:
        cols = [
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'ml' AND table_name = 'purge_queue'"
            )
        ]
        refs = [r[0] for r in conn.execute("SELECT ref FROM ml.purge_queue")]
    assert set(cols) == {"id", "kind", "ref", "dataset", "created_at", "attempts", "last_error"}
    assert not any("pergunta" in r or r == me for r in refs)
    done = retry_purge_queue(settings)
    assert done["pending"] == 0 and done["traces"] == 2 and done["records"] == 2
    from mlflow.genai.datasets import get_dataset

    tags = [t["case_id"] for t in get_dataset(name="cognus-online-asks").to_df()["tags"]]
    assert tags == ["ask-b1"]
    assert len(_left(uri, exp)) == 1
    assert purge_user(settings, me)["asks"] == 0  # idempotente
    ml.close()


@pytest.mark.postgres
def test_claim_marks_the_legacy_owner_postgres(tmp_path, pg_url):  # AC-5
    store = PostgresStore(tmp_path, pg_url)
    owner = _user(store)
    assert not store.is_legacy_owner(owner)
    assert store.claim_pending(owner)  # nada pendente: ninguém vira dono da base antiga
    assert store.legacy_claim() is None
    store.save_session(
        {"session_id": "s1", "created_at": "2026-11-01T10:00:00+00:00"},
        {"session_id": "s1", "words": 0},
        b"RIFF",
    )
    store.claim_pending(owner)
    assert store.is_legacy_owner(owner) and store.legacy_claim()["user_id"] == owner
    store.close()


# ---------- Spec 048 AC-9/AC-10: tombstones para o sync de traces ----------
def _tombstones(folder: Path) -> list[tuple]:
    import sqlite3

    with sqlite3.connect(folder / "trace_sync.db") as conn:
        return conn.execute(
            "SELECT owner_tag, local_trace_id, propagated_at FROM trace_sync_tombstone ORDER BY id"
        ).fetchall()


def test_purge_user_grava_tombstone_so_com_pseudonimo(tmp_path):  # spec 048 AC-9
    folder = tmp_path / "app"
    me = str(uuid.uuid4())
    purge_user(Settings(), me, folder=folder, purger=DownPurger())
    assert _tombstones(folder) == [(user_tag(me), None, None)]
    raw = (folder / "trace_sync.db").read_bytes()
    assert me.encode() not in raw
    purge_user(Settings(), me, folder=folder, purger=DownPurger())
    assert len(_tombstones(folder)) == 1  # idempotente


class ListingPurger:
    """MLflow que acha 2 traces do titular e apaga sem erro."""

    def user_traces(self, tag):
        return ["tr-a", "tr-b"]

    def delete_trace(self, trace_id):
        return 1


def test_traces_achados_na_purga_viram_tombstones(tmp_path):  # spec 048 AC-10
    folder = tmp_path / "app"
    me = str(uuid.uuid4())
    result = purge_user(Settings(), me, folder=folder, purger=ListingPurger())
    assert result["mlflow_traces"] == 2
    rows = _tombstones(folder)
    assert (user_tag(me), None, None) in rows
    assert {r[1] for r in rows if r[1]} == {"tr-a", "tr-b"}


@pytest.mark.postgres
def test_purge_user_postgres_grava_tombstone(tmp_path, pg_url):  # spec 048 AC-9
    settings = dataclasses.replace(Settings(), database_url=pg_url)
    PostgresStore(tmp_path / "app", pg_url).close()
    me = str(uuid.uuid4())
    purge_user(settings, me, purger=ListingPurger())
    import psycopg

    with psycopg.connect(pg_url) as conn:
        rows = conn.execute(
            "SELECT owner_tag, local_trace_id FROM ml.trace_sync_tombstone ORDER BY id"
        ).fetchall()
    assert rows[0] == (user_tag(me), None)
    assert {r[1] for r in rows[1:]} == {"tr-a", "tr-b"}
