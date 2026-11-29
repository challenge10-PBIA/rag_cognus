"""Spec 041 AC-11/AC-15: cópia do histórico do MLflow (SQLite → Postgres), só cópia."""

import hashlib
import sqlite3

import mlflow
import pytest
from mlflow import MlflowClient

from rag_cognus.mlflow_history import copy_history


def _digest(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _source(path, experiment):
    uri = f"sqlite:///{path}"
    client = MlflowClient(tracking_uri=uri)
    exp = client.create_experiment(experiment)
    run = client.create_run(exp, run_name="r1")
    client.log_metric(run.info.run_id, "recall", 0.5)
    client.log_metric(run.info.run_id, "recall", 0.7, step=1)
    client.log_param(run.info.run_id, "top_k", "5")
    client.set_terminated(run.info.run_id)
    previous = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(uri)
    mlflow.set_experiment(experiment)

    @mlflow.trace(name="t")
    def traced(x):
        return "ok"

    traced(1)
    mlflow.flush_trace_async_logging()
    mlflow.set_tracking_uri(previous)


def test_dry_run_only_counts(tmp_path):
    db = tmp_path / "a" / "mlflow.db"
    db.parent.mkdir()
    _source(db, "exp-a")
    before = _digest(db)
    report = copy_history(
        [db, tmp_path / "nada.db"], "postgresql+psycopg://x@127.0.0.1/y", dry_run=True
    )
    assert report["sources"][0]["skipped"] and report["sources"][1]["inventory"]["runs"] == 1
    assert _digest(db) == before


@pytest.mark.postgres
def test_copy_is_complete_idempotent_and_copy_only(tmp_path, pg_url):
    import psycopg

    with psycopg.connect(pg_url, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS mlflow_copy_test")
        conn.execute("CREATE DATABASE mlflow_copy_test")
    target = pg_url.rsplit("/", 1)[0].replace("postgresql://", "postgresql+psycopg://")
    target += "/mlflow_copy_test"
    a, b = tmp_path / "atual" / "mlflow.db", tmp_path / "raiz" / "mlflow.db"
    for path, name in ((a, "rag-cognus"), (b, "antigo")):
        path.parent.mkdir()
        _source(path, name)
    # Bancos antigos guardam prévias maiores que o VARCHAR(1000) (o SQLite não impõe limite).
    with sqlite3.connect(a) as raw:
        raw.execute("UPDATE trace_info SET response_preview = ?", ("x" * 2000,))
    digests = (_digest(a), _digest(b))
    first = copy_history([a, b], target)
    assert first["ok"], first["check"]
    assert (_digest(a), _digest(b)) == digests
    names = {e.name for e in MlflowClient(tracking_uri=target).search_experiments()}
    assert {"rag-cognus", "legado-raiz/antigo", "legado-raiz/Default"} <= names
    assert first["sources"][0]["tables"]["metrics"] == {"source": 2, "inserted": 2}
    assert first["sources"][0]["truncated"]["trace_info.response_preview"] == 1
    again = copy_history([a, b], target)
    assert again["ok"]
    assert all(t["inserted"] == 0 for s in again["sources"] for t in s["tables"].values())
    assert (_digest(a), _digest(b)) == digests
    exp = MlflowClient(tracking_uri=target).get_experiment_by_name("rag-cognus")
    runs = MlflowClient(tracking_uri=target).search_runs([exp.experiment_id])
    assert runs[0].data.metrics["recall"] == 0.7
