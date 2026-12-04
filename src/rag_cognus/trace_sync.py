"""Spec 048: envio diário dos traces do MLflow local ao Databricks (Unity Catalog).

Roda só no processo de `rag-cognus sync-traces` (launchd/cron). A API e o Streamlit nunca
importam este módulo, e importá-lo não mexe no tracking do MLflow: o destino Databricks é
ligado em `DatabricksDestination.prepare()`.

Ciclo (`run_sync`): prepara o destino (autolog desligado, experimento ligado ao UC) → garante a
descrição → propaga tombstones LGPD → lê os traces finais do MLflow local desde
`checkpoint - janela` → copia os que faltam (filtro de segredos, tag `cognus.source_trace_id`)
→ flush do exportador → grava registro e checkpoint → propaga de novo os tombstones (purga que
aconteceu durante o envio).

Fonte, destino e registro são injetáveis (protocolos pequenos); os testes usam falsos.
"""

from __future__ import annotations

import copy as _copy
import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from rag_cognus.privacy_purge import SYNC_DB, USER_TAG, sync_sqlite, write_tombstones

SOURCE_TAG = "cognus.source_trace_id"
NOTE_TAG = "mlflow.note.content"
FINAL_STATES = {"OK", "ERROR"}
REMOVED = "[removido]"
_SECRET_KEY = re.compile(r"token|secret|password|api_key|authorization", re.IGNORECASE)
# Contagem de tokens do LLM não é credencial: manter (o exportador agrega `tokenUsage` no trace
# e quebra se receber "[removido]" no lugar do dict).
_TOKEN_COUNT = re.compile(
    r"mlflow\.(chat|trace)\.tokenUsage"
    r"|(input|output|total|prompt|completion|max|num|cached|reasoning)_tokens?(_details|_count)?",
    re.IGNORECASE,
)


def _is_secret(key: Any) -> bool:
    key = str(key)
    return bool(_SECRET_KEY.search(key)) and not _TOKEN_COUNT.fullmatch(key)


_SAFE_REF = re.compile(r"^[A-Za-z0-9_.:\-]+$")  # ids e pseudônimos usados em filtros
# Chaves de metadado que o exportador recalcula no destino: não copiar.
_EXPORTER_METADATA = {
    "mlflow.trace.sizeStats",
    "mlflow.trace.sizeBytes",
    "mlflow.trace.infoFinalized",
    "mlflow.trace_schema.version",
}

DESCRIPTION = (
    "rag_cognus: RAG sobre a Gold cognus.gold.vw_rag_conhecimento (BM25 + embeddings, "
    "respostas com citações ou abstenção) e coach de fala com mascote; LLM local no Ollama.\n\n"
    "Origem: traces gravados no MLflow local da máquina do app e enviados 1x/dia por "
    "`rag-cognus sync-traces` (o tracking em tempo real nunca sai da máquina).\n\n"
    "LGPD: traces pseudonimizados (tag cognus.user = hash, nunca o id do titular); exclusões "
    "feitas no app são propagadas aqui no ciclo seguinte e o trace apagado não volta.\n\n"
    "Spec: specs/048-sync-traces-databricks.md"
)


# ---------- contratos ----------
@dataclass(frozen=True)
class SourceTrace:
    trace_id: str
    timestamp_ms: int
    owner_tag: str | None
    data: dict  # Trace.to_dict()


@dataclass(frozen=True)
class Tombstone:
    id: int
    owner_tag: str | None
    local_trace_id: str | None


@dataclass
class SyncReport:
    sent: int
    skipped: int
    failed: int
    purged: int
    pending_tombstones: int

    @property
    def exit_code(self) -> int:
        return 1 if self.failed or self.pending_tombstones else 0


class Source(Protocol):
    experiment_id: str

    def read(self, since_ms: int) -> Iterable[SourceTrace]: ...


class Destination(Protocol):
    def prepare(self) -> None: ...
    def ensure_description(self, text: str) -> None: ...
    def find_by_source(self, source_trace_id: str) -> list[str]: ...
    def find_by_owner(self, owner_tag: str) -> list[str]: ...
    def copy(self, data: dict, source_trace_id: str) -> str: ...
    def flush(self) -> None: ...
    def delete_traces(self, remote_ids: list[str]) -> None: ...


def format_report(report: SyncReport) -> str:
    lines = [
        f"enviados {report.sent}",
        f"já enviados {report.skipped}",
        f"apagados no UC {report.purged}",
        f"falhas {report.failed}",
    ]
    if report.pending_tombstones:
        lines.append(f"exclusões LGPD pendentes {report.pending_tombstones}")
    return "\n".join(lines)


# ---------- filtro de segredos (AC-11) ----------
def _redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: REMOVED if _is_secret(k) else _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    return value


def _redact_attrs(attrs: dict) -> dict:
    """Atributos de span são strings JSON: chave sensível → "[removido]"; JSON aninhado também."""
    out = {}
    for key, raw in (attrs or {}).items():
        if _is_secret(key):
            out[key] = json.dumps(REMOVED)
            continue
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            out[key] = raw
            continue
        if isinstance(parsed, dict | list):
            cleaned = _redact_value(parsed)
            out[key] = json.dumps(cleaned) if isinstance(raw, str) else cleaned
        else:
            out[key] = raw
    return out


def redact(data: dict) -> dict:
    """Cópia do `Trace.to_dict()` sem valores de chaves sensíveis (spans, eventos, tags)."""
    data = _copy.deepcopy(data)
    for span in (data.get("data") or {}).get("spans") or []:
        span["attributes"] = _redact_attrs(span.get("attributes") or {})
        for event in span.get("events") or []:
            event["attributes"] = _redact_attrs(event.get("attributes") or {})
    info = data.get("info") or {}
    for field in ("tags", "trace_metadata"):
        if info.get(field):
            info[field] = {k: REMOVED if _is_secret(k) else v for k, v in info[field].items()}
    return data


# ---------- cópia (AC-5) ----------
def _parent_first(spans: list) -> list:
    """Ordena pai → filho (a raiz primeiro), como o tracer precisa para registrar."""
    ids = {s.span_id for s in spans}
    done: set[str] = set()
    ordered: list = []
    pending = list(spans)
    while pending:
        progressed = False
        for span in list(pending):
            if span.parent_id is None or span.parent_id in done or span.parent_id not in ids:
                ordered.append(span)
                done.add(span.span_id)
                pending.remove(span)
                progressed = True
        if not progressed:  # ciclo: não deveria acontecer; mantém a ordem original
            ordered += pending
            break
    return ordered


def copy_trace(data: dict, source_trace_id: str, experiment_id: str | None = None) -> str:
    """Recria o trace no destino ativo do processo e devolve o id novo.

    Mesmo algoritmo de `mlflow.tracing.utils.copy.copy_trace_to_experiment` (3.18), mais:
    previews de pedido/resposta, tag `cognus.source_trace_id` e metadados (exceto os que o
    exportador recalcula). O filtro de segredos é aplicado antes, por quem chama.
    """
    from mlflow.entities.span import LiveSpan, Span
    from mlflow.exceptions import MlflowException
    from mlflow.tracing.trace_manager import InMemoryTraceManager

    manager = InMemoryTraceManager.get_instance()
    spans = _parent_first([Span.from_dict(s) for s in data["data"]["spans"]])
    new_id = root = old_root = None
    for old in spans:
        is_root = old.parent_id is None
        new = LiveSpan.from_immutable_span(
            span=old,
            parent_span_id=old.parent_id,
            trace_id=new_id,
            experiment_id=experiment_id if is_root else None,
        )
        manager.register_span(new)  # registrar antes de fechar, senão não exporta
        if is_root:
            root, old_root, new_id = new, old, new.trace_id
        else:
            new.end(end_time_ns=old.end_time_ns)
    if root is None:
        raise MlflowException("Trace sem span raiz: dados corrompidos.")
    info = data.get("info") or {}
    with manager.get_trace(trace_id=new_id) as trace:
        tags = {k: v for k, v in (info.get("tags") or {}).items() if not k.startswith("mlflow.")}
        tags[SOURCE_TAG] = source_trace_id
        trace.info.tags.update(tags)
        trace.info.trace_metadata.update(
            {
                k: v
                for k, v in (info.get("trace_metadata") or {}).items()
                if k not in _EXPORTER_METADATA
            }
        )
        if info.get("request_preview") is not None:
            trace.info.request_preview = info["request_preview"]
        if info.get("response_preview") is not None:
            trace.info.response_preview = info["response_preview"]
    root.end(end_time_ns=old_root.end_time_ns)  # fechar a raiz dispara a exportação
    return new_id


# ---------- fonte: MLflow local (AC-4) ----------
class LocalSource:
    """Lê do MLflow local (nunca Databricks) os traces finais do experimento do app."""

    def __init__(self, settings, client=None):
        from rag_cognus.config import ensure_local_tracking

        if client is None:
            from mlflow import MlflowClient

            client = MlflowClient(tracking_uri=ensure_local_tracking(settings.tracking_uri))
        self.client = client
        self.experiment_id = settings.experiment_id or self._by_name(settings.experiment)

    def _by_name(self, name: str) -> str:
        exp = self.client.get_experiment_by_name(name)
        if exp is None:
            raise ValueError(f"Experimento local '{name}' não existe no MLflow local.")
        return exp.experiment_id

    def read(self, since_ms: int) -> Iterator[SourceTrace]:
        token = None
        while True:
            page = self.client.search_traces(
                locations=[self.experiment_id],
                filter_string=f"trace.timestamp_ms >= {int(since_ms)}",
                order_by=["timestamp_ms ASC"],
                max_results=500,
                page_token=token,
                include_spans=True,
            )
            for trace in page:
                state = getattr(trace.info.state, "value", trace.info.state)
                if str(state) not in FINAL_STATES:
                    continue
                yield SourceTrace(
                    trace_id=trace.info.trace_id,
                    timestamp_ms=int(trace.info.timestamp_ms),
                    owner_tag=(trace.info.tags or {}).get(USER_TAG),
                    data=trace.to_dict(),
                )
            token = page.token
            if not token:
                break


# ---------- destino: Databricks / Unity Catalog (AC-3, AC-12) ----------
class DatabricksDestination:
    """Escreve no experimento Databricks ligado ao UC. Só `prepare()` mexe no tracking global."""

    def __init__(self, sync, client=None):
        self.sync = sync
        self._client = client

    @property
    def client(self):
        if self._client is None:
            from mlflow import MlflowClient

            self._client = MlflowClient(tracking_uri=self.sync.tracking_uri)
        return self._client

    def prepare(self) -> None:
        import os

        import mlflow
        from mlflow.entities import UnityCatalog

        mlflow.autolog(disable=True)  # nada do processo vira trace novo durante a cópia
        if self.sync.warehouse_id:  # lido pelo MLflow para criar/ler as tabelas no UC
            os.environ.setdefault("MLFLOW_TRACING_SQL_WAREHOUSE_ID", self.sync.warehouse_id)
        mlflow.set_tracking_uri(self.sync.tracking_uri)
        mlflow.set_experiment(
            experiment_id=self.sync.experiment_id,
            trace_location=UnityCatalog(
                catalog_name=self.sync.uc_catalog,
                schema_name=self.sync.uc_schema,
                table_prefix=self.sync.experiment_id,
            ),
        )

    def ensure_description(self, text: str) -> None:
        current = (self.client.get_experiment(self.sync.experiment_id).tags or {}).get(NOTE_TAG)
        if current != text:
            self.client.set_experiment_tag(self.sync.experiment_id, NOTE_TAG, text)

    def _search(self, tag: str, value: str) -> list[str]:
        if not _SAFE_REF.match(value):
            raise ValueError("Referência inválida para busca no destino.")
        found, token = [], None
        while True:
            page = self.client.search_traces(
                locations=[self.sync.experiment_id],
                filter_string=f"tags.`{tag}` = '{value}'",
                max_results=500,
                page_token=token,
                include_spans=False,
            )
            found += [t.info.trace_id for t in page]
            token = page.token
            if not token:
                return found

    def find_by_source(self, source_trace_id: str) -> list[str]:
        return self._search(SOURCE_TAG, source_trace_id)

    def find_by_owner(self, owner_tag: str) -> list[str]:
        return self._search(USER_TAG, owner_tag)

    def copy(self, data: dict, source_trace_id: str) -> str:
        return copy_trace(data, source_trace_id)  # destino = experimento/UC ativo (prepare)

    def flush(self) -> None:
        import mlflow

        mlflow.flush_trace_async_logging()

    def delete_traces(self, remote_ids: list[str]) -> None:
        """Risco 2 da spec: no mlflow 3.18 o `DatabricksTracingRestStore` não sobrescreve
        `_delete_traces`; o DeleteTraces pode não apagar as linhas das tabelas OTel no UC.
        `run_sync` confere depois pela busca por tag e deixa o tombstone pendente se sobrou.

        PLANO B (engenheiro de dados, não implementado): se o primeiro ciclo real mostrar que
        as linhas ficam, trocar o corpo deste método por
        `DELETE FROM cognus.<schema>.`<prefixo>_<tabela_spans>` WHERE trace_id IN (...)` via
        Statement Execution API do `databricks-sdk` no `MLFLOW_TRACING_SQL_WAREHOUSE_ID`
        (nomes de tabela com prefixo numérico precisam de crases, risco 3).
        """
        for start in range(0, len(remote_ids), 100):
            self.client.delete_traces(
                self.sync.experiment_id, trace_ids=list(remote_ids[start : start + 100])
            )


# ---------- registro, tombstones e checkpoint ----------
def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class _SqlSyncStore:
    """SQL comum a Postgres (`ml.*`, `%s`) e SQLite (sem schema, `?`)."""

    _sqlite = False

    def _x(self, sql: str, params: tuple = ()):
        if self._sqlite:
            sql = sql.replace("ml.", "").replace("%s", "?")
        return self._conn.execute(sql, params)

    def close(self) -> None:
        self._conn.close()

    def is_sent(self, local_trace_id: str) -> bool:
        row = self._x(
            "SELECT 1 FROM ml.trace_sync WHERE local_trace_id = %s", (local_trace_id,)
        ).fetchone()
        return row is not None

    def record_sent(self, local_id: str, remote_id: str, owner_tag: str | None, ts: int) -> None:
        self._x(
            "INSERT INTO ml.trace_sync (local_trace_id, remote_trace_id, owner_tag, "
            "timestamp_ms, sent_at) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (local_trace_id) DO UPDATE SET remote_trace_id = "
            "excluded.remote_trace_id",
            (local_id, remote_id, owner_tag, int(ts), _now()),
        )

    def mapped(self, *, owner_tag: str | None = None, local_trace_id: str | None = None):
        """Pares (id local, id remoto) ainda não apagados no destino."""
        column, value = (
            ("owner_tag", owner_tag) if owner_tag else ("local_trace_id", local_trace_id)
        )
        rows = self._x(
            f"SELECT local_trace_id, remote_trace_id FROM ml.trace_sync WHERE {column} = %s "
            "AND deleted_at IS NULL AND remote_trace_id IS NOT NULL ORDER BY local_trace_id",
            (value,),
        ).fetchall()
        return [(a, b) for a, b in rows]

    def mark_deleted(self, local_ids: list[str]) -> None:
        for local_id in local_ids:
            self._x(
                "UPDATE ml.trace_sync SET deleted_at = %s WHERE local_trace_id = %s",
                (_now(), local_id),
            )

    def watermark(self, local: str, remote: str) -> int:
        row = self._x(
            "SELECT watermark_ms FROM ml.trace_sync_state "
            "WHERE experiment_local = %s AND experiment_remote = %s",
            (local, remote),
        ).fetchone()
        return int(row[0]) if row else 0

    def set_watermark(self, local: str, remote: str, ms: int) -> None:
        self._x(
            "INSERT INTO ml.trace_sync_state (experiment_local, experiment_remote, watermark_ms, "
            "updated_at) VALUES (%s, %s, %s, %s) ON CONFLICT (experiment_local, "
            "experiment_remote) DO UPDATE SET watermark_ms = excluded.watermark_ms, "
            "updated_at = excluded.updated_at",
            (local, remote, int(ms), _now()),
        )

    def add_tombstones(self, owner_tags=(), trace_ids=()) -> None:
        write_tombstones(
            lambda sql, params: self._conn.execute(sql, params),
            owner_tags,
            trace_ids,
            sqlite=self._sqlite,
        )

    def blocked(self) -> tuple[set[str], set[str]]:
        """Pseudônimos e ids locais com tombstone (propagado ou não): nunca enviar (AC-10)."""
        rows = self._x("SELECT owner_tag, local_trace_id FROM ml.trace_sync_tombstone").fetchall()
        return {o for o, _ in rows if o}, {t for _, t in rows if t}

    def pending_tombstones(self) -> list[Tombstone]:
        rows = self._x(
            "SELECT id, owner_tag, local_trace_id FROM ml.trace_sync_tombstone "
            "WHERE propagated_at IS NULL ORDER BY id"
        ).fetchall()
        return [Tombstone(int(i), o, t) for i, o, t in rows]

    def mark_propagated(self, tombstone_id: int) -> None:
        self._x(
            "UPDATE ml.trace_sync_tombstone SET propagated_at = %s WHERE id = %s",
            (_now(), tombstone_id),
        )


class SqliteSyncStore(_SqlSyncStore):
    _sqlite = True

    def __init__(self, path: str | Path):
        self._conn = sync_sqlite(Path(path))


class PgSyncStore(_SqlSyncStore):
    """Tabelas `ml.trace_sync*` (migração ml:4 em `db.py`), mesmo banco da fila da spec 043."""

    def __init__(self, url: str):
        from rag_cognus import db

        self._conn = db.connect(url, autocommit=True)
        db.migrate(self._conn, components=("ml",))


def open_store(settings, folder: str | Path | None = None):
    """Postgres do app se houver DATABASE_URL; senão SQLite ao lado do banco do app."""
    if settings.database_url:
        return PgSyncStore(settings.database_url)
    return SqliteSyncStore(Path(folder or ".cache/app") / SYNC_DB)


# ---------- ciclo ----------
def _propagate(store, destination) -> tuple[int, int]:
    """Apaga no destino o que tem tombstone pendente. Só marca propagado se a busca por tag
    confirmar que sumiu (risco 2): sem confirmação, fica pendente para o próximo ciclo."""
    purged = pending = 0
    for tomb in store.pending_tombstones():
        try:
            if tomb.owner_tag:
                mapped = store.mapped(owner_tag=tomb.owner_tag)
                found = destination.find_by_owner(tomb.owner_tag)
            else:
                mapped = store.mapped(local_trace_id=tomb.local_trace_id)
                found = destination.find_by_source(tomb.local_trace_id)
            remote = sorted(set(found) | {r for _, r in mapped})
            if remote:
                destination.delete_traces(remote)
                left = (
                    destination.find_by_owner(tomb.owner_tag)
                    if tomb.owner_tag
                    else destination.find_by_source(tomb.local_trace_id)
                )
                if left:  # o destino aceitou o pedido mas não apagou: plano B (ver delete_traces)
                    pending += 1
                    continue
            store.mark_deleted([local for local, _ in mapped])
            store.mark_propagated(tomb.id)
            purged += len(remote)
        except Exception:  # destino fora do ar: tenta no próximo ciclo; sem conteúdo no erro
            pending += 1
    return purged, pending


def run_sync(
    settings, sync, *, source=None, destination=None, store=None, folder=None
) -> SyncReport:
    """Um ciclo de envio. Erros ao preparar o destino sobem (a CLI decide a saída)."""
    own_store = store is None
    store = store if store is not None else open_store(settings, folder)
    try:
        source = source if source is not None else LocalSource(settings)
        destination = destination if destination is not None else DatabricksDestination(sync)
        destination.prepare()
        destination.ensure_description(DESCRIPTION)
        purged, _ = _propagate(store, destination)  # AC-9: antes de enviar

        local, remote = source.experiment_id, sync.experiment_id
        mark = store.watermark(local, remote)
        owners, ids = store.blocked()
        done: list[tuple[SourceTrace, str]] = []
        sent = skipped = failed = consecutive = attempts = 0
        new_mark, broken = mark, False
        for trace in source.read(max(0, mark - sync.overlap_ms)):
            if trace.trace_id in ids or (trace.owner_tag and trace.owner_tag in owners):
                pass  # AC-10: titular apagado, nunca enviar
            elif store.is_sent(trace.trace_id):
                skipped += 1
            else:
                if attempts >= sync.batch_size:
                    break  # risco 5: o resto fica para o próximo ciclo
                attempts += 1
                try:
                    found = destination.find_by_source(trace.trace_id)
                    if found:  # AC-6: caiu entre o envio e a gravação do registro
                        done.append((trace, found[0]))
                        skipped += 1
                    else:
                        remote_id = destination.copy(redact(trace.data), trace.trace_id)
                        done.append((trace, remote_id))
                        sent += 1
                    consecutive = 0
                except Exception:
                    failed += 1
                    consecutive += 1
                    broken = True
                    if consecutive >= sync.max_consecutive_failures:
                        break  # AC-8: serviço fora do ar, não martelar
                    continue
            if not broken:
                new_mark = max(new_mark, trace.timestamp_ms)

        try:
            destination.flush()  # AC-7: registro e checkpoint só depois do flush
        except Exception:
            failed += sent
            sent = 0
            done, new_mark = [], mark
        for trace, remote_id in done:
            store.record_sent(trace.trace_id, remote_id, trace.owner_tag, trace.timestamp_ms)
        if new_mark > mark:
            store.set_watermark(local, remote, new_mark)

        more, pending = _propagate(store, destination)  # AC-10: purga durante o envio
        return SyncReport(sent, skipped, failed, purged + more, pending)
    finally:
        if own_store:
            store.close()
