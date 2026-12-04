"""Spec 043 (LGPD): apagar sem deixar cópia — MLflow (AC-4) e base legada (AC-5).

`purge_user` primeiro grava o que precisa sumir do MLflow numa fila durável (só ids, nenhum
conteúdo), apaga as linhas `ml.*` do usuário e então tenta esvaziar a fila. Se o MLflow estiver
fora do ar, a exclusão no banco acontece do mesmo jeito e `retry_purge_queue` (chamada ao subir a
API) termina o serviço depois. Tudo é idempotente: item que já sumiu conta como feito.

No MLflow, um trace apagado deixa o `traces.json` nos artefatos; por isso os artefatos do trace
são apagados antes. Runs são apagadas de vez (`mlflow gc`), não só marcadas como `deleted`.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ONLINE_DATASET = "cognus-online-asks"
USER_TAG = "cognus.user"
KINDS = ("user_traces", "legacy_traces", "trace", "record", "run")
TOMBSTONE = "LEGACY_PURGED.json"
LEGACY_KEY = "legacy_owner"


def user_tag(user_id: str) -> str:
    """Pseudônimo do usuário nos traces (nunca o id cru): `tags.cognus.user`."""
    return hashlib.sha256(f"cognus-user:{user_id}".encode()).hexdigest()[:32]


def trace_user_tags(user_id: str) -> dict[str, str]:
    """Tags para `mlflow.update_current_trace(tags=...)` em todo pedido autenticado."""
    return {USER_TAG: user_tag(user_id)}


# ---------- tombstones do sync de traces (spec 048 AC-9/AC-10) ----------
# Ficam aqui (e não em `trace_sync`) porque a API grava tombstones ao purgar e nunca importa o
# módulo do sync. Só pseudônimo (`cognus.user`) ou id local do trace: nenhum conteúdo.
SYNC_DB = "trace_sync.db"  # sem DATABASE_URL: SQLite ao lado do banco do app
SYNC_SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS trace_sync (
    local_trace_id text PRIMARY KEY,
    remote_trace_id text,
    owner_tag text,
    timestamp_ms bigint NOT NULL,
    sent_at text NOT NULL DEFAULT CURRENT_TIMESTAMP,
    deleted_at text
);
CREATE INDEX IF NOT EXISTS trace_sync_owner ON trace_sync (owner_tag);
CREATE TABLE IF NOT EXISTS trace_sync_tombstone (
    id integer PRIMARY KEY AUTOINCREMENT,
    owner_tag text,
    local_trace_id text,
    created_at text NOT NULL DEFAULT CURRENT_TIMESTAMP,
    propagated_at text,
    CHECK ((owner_tag IS NULL) <> (local_trace_id IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS trace_sync_tombstone_owner
    ON trace_sync_tombstone (owner_tag) WHERE owner_tag IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS trace_sync_tombstone_trace
    ON trace_sync_tombstone (local_trace_id) WHERE local_trace_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS trace_sync_state (
    experiment_local text NOT NULL,
    experiment_remote text NOT NULL,
    watermark_ms bigint NOT NULL DEFAULT 0,
    updated_at text NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (experiment_local, experiment_remote)
);
"""
# Mesmo SQL nos dois bancos (placeholder trocado no SQLite). Purga repetida reabre o tombstone.
_TOMBSTONE_SQL = {
    "owner_tag": "INSERT INTO ml.trace_sync_tombstone (owner_tag) VALUES (%s) "
    "ON CONFLICT (owner_tag) WHERE owner_tag IS NOT NULL DO UPDATE SET propagated_at = NULL",
    "local_trace_id": "INSERT INTO ml.trace_sync_tombstone (local_trace_id) VALUES (%s) "
    "ON CONFLICT (local_trace_id) WHERE local_trace_id IS NOT NULL "
    "DO UPDATE SET propagated_at = NULL",
}


def sync_sqlite(path: Path) -> sqlite3.Connection:
    """Banco SQLite do sync (registro, tombstones, checkpoint), com o esquema criado."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)  # autocommit: cada escrita é durável
    conn.executescript(SYNC_SQLITE_DDL)
    return conn


def write_tombstones(execute, owner_tags=(), trace_ids=(), *, sqlite: bool = False) -> None:
    """Grava tombstones com `execute(sql, params)` (psycopg ou sqlite3). Idempotente."""
    for column, refs in (("owner_tag", owner_tags), ("local_trace_id", trace_ids)):
        sql = _TOMBSTONE_SQL[column]
        if sqlite:
            sql = sql.replace("ml.", "").replace("%s", "?")
        for ref in dict.fromkeys(refs):
            execute(sql, (ref,))


def _tombstone_refs(items) -> tuple[list[str], list[str]]:
    owners = [ref for kind, ref, _ in items if kind == "user_traces"]
    traces = [ref for kind, ref, _ in items if kind == "trace"]
    return owners, traces


# ---------- fila durável ----------
class _PgQueue:
    """`ml.purge_queue` (spec 043): kind + ref (id do trace/run, case_id ou pseudônimo)."""

    def __init__(self, url: str):
        from rag_cognus import db

        self._conn = db.connect(url, autocommit=True)
        db.migrate(self._conn, components=("ml",))

    def close(self) -> None:
        self._conn.close()

    def add(self, items: list[tuple[str, str, str | None]], conn=None) -> None:
        conn = conn or self._conn
        for kind, ref, dataset in items:
            conn.execute(
                "INSERT INTO ml.purge_queue (kind, ref, dataset) VALUES (%s, %s, %s) "
                "ON CONFLICT (kind, ref) DO NOTHING",
                (kind, ref, dataset),
            )
        write_tombstones(conn.execute, *_tombstone_refs(items))  # spec 048, mesma transação

    def items(self) -> list[tuple[int, str, str, str | None]]:
        return self._conn.execute(
            "SELECT id, kind, ref, dataset FROM ml.purge_queue ORDER BY id"
        ).fetchall()

    def done(self, item_id: int) -> None:
        self._conn.execute("DELETE FROM ml.purge_queue WHERE id = %s", (item_id,))

    def failed(self, item_id: int, error: str) -> None:
        self._conn.execute(
            "UPDATE ml.purge_queue SET attempts = attempts + 1, last_error = %s WHERE id = %s",
            (error[:300], item_id),
        )


class _FileQueue:
    """Sem DATABASE_URL (SQLite): a fila vai num JSON ao lado do banco, só com ids."""

    def __init__(self, path: Path):
        self.path = path

    def close(self) -> None:
        pass

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, rows: list[dict]) -> None:
        if not rows:
            self.path.unlink(missing_ok=True)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows), encoding="utf-8")
        tmp.replace(self.path)

    def add(self, items, conn=None) -> None:
        owners, traces = _tombstone_refs(items)
        if owners or traces:  # spec 048: antes da fila, para o sync nunca reenviar
            db = sync_sqlite(self.path.parent / SYNC_DB)
            try:
                write_tombstones(db.execute, owners, traces, sqlite=True)
            finally:
                db.close()
        rows = self._load()
        seen = {(r["kind"], r["ref"]) for r in rows}
        next_id = max((r["id"] for r in rows), default=0) + 1
        for kind, ref, dataset in items:
            if (kind, ref) not in seen:
                rows.append({"id": next_id, "kind": kind, "ref": ref, "dataset": dataset})
                seen.add((kind, ref))
                next_id += 1
        self._save(rows)

    def items(self):
        return [(r["id"], r["kind"], r["ref"], r.get("dataset")) for r in self._load()]

    def done(self, item_id: int) -> None:
        self._save([r for r in self._load() if r["id"] != item_id])

    def failed(self, item_id: int, error: str) -> None:
        rows = self._load()
        for r in rows:
            if r["id"] == item_id:
                r["attempts"] = r.get("attempts", 0) + 1
        self._save(rows)


def _queue(settings, folder: Path | None):
    if settings.database_url:
        return _PgQueue(settings.database_url)
    return _FileQueue(Path(folder or ".cache/app") / "purge_queue.json")


# ---------- MLflow ----------
class MlflowPurger:
    """Operações de apagar no MLflow; os testes trocam por um falso (ex. MLflow fora do ar)."""

    def __init__(self, settings):
        from mlflow import MlflowClient

        from rag_cognus.config import ensure_local_tracking

        self.settings = settings
        self.uri = ensure_local_tracking(settings.tracking_uri)
        self.client = MlflowClient(tracking_uri=self.uri)

    def _use_tracking(self) -> None:
        import mlflow

        if mlflow.get_tracking_uri() != self.uri:
            mlflow.set_tracking_uri(self.uri)

    def _experiments(self) -> list[str]:
        from mlflow.entities import ViewType

        return [
            e.experiment_id
            for e in self.client.search_experiments(view_type=ViewType.ALL, max_results=50000)
        ]

    def _search(self, filter_string: str | None) -> list:
        found, token = [], None
        for exp in self._experiments():
            while True:
                page = self.client.search_traces(
                    locations=[exp],
                    filter_string=filter_string,
                    max_results=500,
                    page_token=token,
                    include_spans=False,
                )
                found += page
                token = page.token
                if not token:
                    break
        return found

    def user_traces(self, tag: str) -> list[str]:
        return [t.info.trace_id for t in self._search(f"tags.`{USER_TAG}` = '{tag}'")]

    def legacy_traces(self, before_ms: int) -> list[str]:
        """Traces de antes do 1º cadastro, exceto os de avaliação em lote (rodam num run)."""
        return [
            t.info.trace_id
            for t in self._search(f"trace.timestamp_ms < {int(before_ms)}")
            if "mlflow.sourceRun" not in (t.info.request_metadata or {})
        ]

    def delete_trace(self, trace_id: str) -> int:
        from mlflow.exceptions import MlflowException
        from mlflow.store.artifact.artifact_repository_registry import get_artifact_repository

        try:
            trace = self.client.get_trace(trace_id)
        except MlflowException as exc:
            if "RESOURCE_DOES_NOT_EXIST" in str(exc) or "not found" in str(exc).lower():
                return 0  # já apagado
            raise
        location = (trace.info.tags or {}).get("mlflow.artifactLocation")
        if location:
            self._use_tracking()  # mlflow-artifacts:/ resolve pelo servidor
            if location.startswith("/") or location.startswith("file:"):
                path = Path(location.removeprefix("file://").removeprefix("file:"))
                shutil.rmtree(path.parent if path.name == "artifacts" else path, True)
            else:
                get_artifact_repository(location).delete_artifacts()
        experiment = trace.info.experiment_id
        return int(self.client.delete_traces(experiment, trace_ids=[trace_id]) or 0)

    def delete_record(self, dataset_name: str, case_id: str) -> int:
        from mlflow.exceptions import MlflowException
        from mlflow.genai import datasets

        self._use_tracking()
        try:
            dataset = datasets.get_dataset(name=dataset_name)
        except MlflowException:
            return 0  # dataset nem existe
        df = dataset.to_df()
        if df.empty:
            return 0
        ids = [
            rid
            for rid, tags in zip(df["dataset_record_id"], df["tags"], strict=True)
            if (tags or {}).get("case_id") == case_id
        ]
        return int(dataset.delete_records(ids) or 0) if ids else 0

    def delete_run(self, run_id: str) -> int:
        from mlflow.exceptions import MlflowException

        try:
            run = self.client.get_run(run_id)
        except MlflowException:
            return 0
        if run.info.lifecycle_stage != "deleted":
            self.client.delete_run(run_id)
        backend = _backend_store(self.settings)
        env = dict(os.environ, MLFLOW_TRACKING_URI=self.uri)
        proc = subprocess.run(
            [sys.executable, "-m", "mlflow", "gc", "--backend-store-uri", backend]
            + ["--run-ids", run_id],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"mlflow gc falhou ({proc.returncode})")
        return 1


def _backend_store(settings) -> str:
    """Backend do MLflow para o `gc`: mesmo servidor do DATABASE_URL, banco `mlflow`."""
    from urllib.parse import urlparse, urlunparse

    explicit = os.getenv("MLFLOW_GC_BACKEND_STORE_URI", "").strip()
    if explicit:
        return explicit
    if settings.database_url:
        parsed = urlparse(settings.database_url)
        return urlunparse(parsed._replace(scheme="postgresql+psycopg", path="/mlflow"))
    configured = os.getenv("MLFLOW_BACKEND_STORE_URI", "").strip()
    return configured or "sqlite:///" + str(Path(".cache/mlflow/mlflow.db").resolve())


# ---------- API pública ----------
def purge_user(
    settings,
    user_id: str,
    *,
    legacy_before: str | None = None,
    folder: str | Path | None = None,
    purger=None,
) -> dict:
    """Apaga do `ml.*` e do MLflow tudo o que é do usuário (spec 043 AC-4). Idempotente.

    `legacy_before` (ISO 8601): para o dono da base antiga, também os traces de antes do 1º
    cadastro (a era de um usuário só), menos os de avaliação em lote. Devolve as contagens e
    `mlflow_pending` (itens que ficaram na fila porque o MLflow falhou).
    """
    tag = user_tag(user_id)
    items: list[tuple[str, str, str | None]] = [("user_traces", tag, None)]
    if legacy_before:
        cutoff = int(datetime.fromisoformat(legacy_before).timestamp() * 1000)
        items.append(("legacy_traces", str(cutoff), None))
    asks = 0
    queue = _queue(settings, Path(folder) if folder else None)
    try:
        if settings.database_url:
            asks = _purge_ml_rows(queue, user_id, items)
        else:
            queue.add(items)
        counts = _drain(queue, settings, purger)
    finally:
        queue.close()
    return {
        "mlflow_traces": counts["traces"],
        "mlflow_records": counts["records"],
        "mlflow_runs": counts["runs"],
        "asks": asks,
        "mlflow_pending": counts["pending"],
    }


def _purge_ml_rows(queue: _PgQueue, user_id: str, items: list) -> int:
    """Na mesma transação: enfileira o que é do MLflow e apaga as linhas `ml.*` do usuário."""
    conn = queue._conn
    with conn.transaction():
        asks = conn.execute(
            "SELECT ask_id, trace_id, run_id FROM ml.ask_log WHERE user_id = %s", (user_id,)
        ).fetchall()
        cases = conn.execute(
            "SELECT case_id, dataset FROM ml.eval_cases WHERE user_id = %s", (user_id,)
        ).fetchall()
        for _, trace_id, run_id in asks:
            if trace_id:
                items.append(("trace", trace_id, None))
            if run_id:
                items.append(("run", run_id, None))
        for case_id, dataset in cases:
            items.append(("record", case_id, dataset or ONLINE_DATASET))
        queue.add(items, conn)
        case_ids = [c[0] for c in cases]
        conn.execute("DELETE FROM ml.eval_results WHERE case_id = ANY(%s)", (case_ids,))
        conn.execute("DELETE FROM ml.eval_cases WHERE user_id = %s", (user_id,))
        conn.execute("DELETE FROM ml.ask_log WHERE user_id = %s", (user_id,))
    return len(asks)


def retry_purge_queue(settings, *, folder: str | Path | None = None, purger=None) -> dict:
    """Refaz a fila de purga (chamar ao subir a API). Nunca levanta: devolve as contagens."""
    try:
        queue = _queue(settings, Path(folder) if folder else None)
    except Exception as exc:  # banco fora do ar: tenta de novo no próximo start
        return {"traces": 0, "records": 0, "runs": 0, "pending": -1, "error": type(exc).__name__}
    try:
        return _drain(queue, settings, purger)
    finally:
        queue.close()


def _drain(queue, settings, purger) -> dict:
    counts = {"traces": 0, "records": 0, "runs": 0, "pending": 0}
    try:
        purger = purger or MlflowPurger(settings)
    except Exception:
        counts["pending"] = len(queue.items())
        return counts
    # Buscas primeiro (viram itens `trace`), depois os itens concretos.
    for kind in KINDS:
        for item_id, item_kind, ref, dataset in queue.items():
            if item_kind != kind:
                continue
            try:
                if kind == "user_traces":
                    queue.add([("trace", t, None) for t in purger.user_traces(ref)])
                elif kind == "legacy_traces":
                    queue.add([("trace", t, None) for t in purger.legacy_traces(int(ref))])
                elif kind == "trace":
                    counts["traces"] += purger.delete_trace(ref)
                elif kind == "record":
                    counts["records"] += purger.delete_record(dataset or ONLINE_DATASET, ref)
                elif kind == "run":
                    counts["runs"] += purger.delete_run(ref)
                queue.done(item_id)
            except Exception as exc:  # fica na fila; sem conteúdo no erro
                queue.failed(item_id, type(exc).__name__)
    counts["pending"] = len(queue.items())
    return counts


# ---------- base legada (AC-5) ----------
def legacy_files(folder: str | Path, *, live_sqlite: bool) -> list[Path]:
    """Cópias da base de antes do login. Com SQLite em uso, o `cognus.db` é o banco vivo."""
    folder = Path(folder)
    files = []
    if not live_sqlite:
        files += [folder / n for n in ("cognus.db", "cognus.db-wal", "cognus.db-shm")]
    files.append(folder / "cognus.pre-042.db")  # backup do SqliteStore (spec 042)
    backup = folder / "backup"
    if backup.is_dir():
        files += sorted(p for p in backup.iterdir())
    sessions = folder / "sessions"
    if sessions.is_dir():
        files += sorted(p for p in sessions.glob("*.wav") if p.is_file())  # só a raiz
    return [p for p in files if p.exists()]


def purge_legacy(folder: str | Path, *, live_sqlite: bool, store=None) -> dict:
    """Apaga o SQLite legado, os backups e os WAVs da raiz; deixa uma lápide sem conteúdo.

    `live_sqlite=True` quando o app roda no SqliteStore: aí `cognus.db` tem os outros usuários
    e só a parte do titular sai (pelo Store); o arquivo fica. Com `store`, grava também
    `legacy_purged_at` no estado do dono pendente (o db-migrate recusa depois).
    """
    folder = Path(folder)
    removed = 0
    for path in legacy_files(folder, live_sqlite=live_sqlite):
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
        removed += 1
    backup = folder / "backup"
    if backup.is_dir() and not any(backup.iterdir()):
        backup.rmdir()
    at = datetime.now(UTC).isoformat(timespec="seconds")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / TOMBSTONE).write_text(
        json.dumps({"legacy_purged_at": at, "files": removed}), encoding="utf-8"
    )
    if store is not None:
        store.set_state("legacy_purged_at", at)  # Store padrão = dono pendente
    return {"files": removed}


def legacy_purged(folder: str | Path) -> str | None:
    path = Path(folder) / TOMBSTONE
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8")).get("legacy_purged_at") or "?"
