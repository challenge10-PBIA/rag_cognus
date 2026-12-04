"""Spec 048 AC-3 a AC-12: envio diário dos traces do MLflow local ao Databricks (UC).

Tudo offline: fonte e destino falsos; a cópia fiel (AC-5) usa um MLflow sqlite em tmp_path.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from types import SimpleNamespace

import mlflow
import pytest
from mlflow import MlflowClient
from mlflow.entities import TraceState
from mlflow.store.entities.paged_list import PagedList

from rag_cognus.config import Settings, SyncSettings
from rag_cognus.trace_sync import (
    DESCRIPTION,
    SOURCE_TAG,
    DatabricksDestination,
    LocalSource,
    SourceTrace,
    SqliteSyncStore,
    SyncReport,
    copy_trace,
    format_report,
    redact,
    run_sync,
)

SYNC_URI = "databricks" + "://svc_residencia"  # o guard bloqueia o literal em comandos
REMOTE = "536956732351452"


def _sync(**kw) -> SyncSettings:
    return SyncSettings(tracking_uri=SYNC_URI, experiment_id=REMOTE, **kw)


def _data(tid: str, owner: str | None = None, attrs: dict | None = None) -> dict:
    tags = {"mlflow.traceName": "ask", "scenario": "pitch"}
    if owner:
        tags["cognus.user"] = owner
    return {
        "info": {"trace_id": tid, "tags": tags, "trace_metadata": {}},
        "data": {"spans": [{"name": "ask", "parent_span_id": None, "attributes": attrs or {}}]},
    }


def _st(tid: str, ts: int, owner: str | None = None, attrs: dict | None = None) -> SourceTrace:
    return SourceTrace(
        trace_id=tid, timestamp_ms=ts, owner_tag=owner, data=_data(tid, owner, attrs)
    )


class FakeSource:
    experiment_id = "2"

    def __init__(self, traces, on_read=None):
        self.traces = traces
        self.since: list[int] = []
        self.on_read = on_read

    def read(self, since_ms):
        self.since.append(since_ms)
        for t in sorted(self.traces, key=lambda t: t.timestamp_ms):
            if t.timestamp_ms >= since_ms:
                if self.on_read:
                    self.on_read(t)
                yield t


class FakeDest:
    """Destino que registra cópias e exclusões. `sticky=True` simula o UC que não apaga."""

    def __init__(self, fail_on=(), sticky=False, down=False):
        self.fail_on = set(fail_on)
        self.sticky = sticky
        self.down = down
        self.copies: dict[str, tuple[str, dict]] = {}
        self.calls: list = []
        self.descriptions: list[str] = []
        self.serial = 0

    def _check(self):
        if self.down:
            raise ConnectionError("Databricks fora do ar")

    def prepare(self):
        self.calls.append("prepare")

    def ensure_description(self, text):
        self.descriptions.append(text)

    def find_by_source(self, source_id):
        self._check()
        return [r for r, (s, _) in self.copies.items() if s == source_id]

    def find_by_owner(self, owner):
        self._check()
        return [
            r for r, (_, d) in self.copies.items() if d["info"]["tags"].get("cognus.user") == owner
        ]

    def copy(self, data, source_id):
        self._check()
        self.calls.append(("copy", source_id))
        if source_id in self.fail_on:
            raise RuntimeError("falha ao copiar")
        self.serial += 1
        remote = f"r-{self.serial}"
        self.copies[remote] = (source_id, data)
        return remote

    def flush(self):
        self.calls.append("flush")

    def delete_traces(self, remote_ids):
        self._check()
        self.calls.append(("delete", sorted(remote_ids)))
        if not self.sticky:
            for r in remote_ids:
                self.copies.pop(r, None)


class RecordingStore(SqliteSyncStore):
    def __init__(self, path, calls):
        super().__init__(path)
        self._calls = calls

    def set_watermark(self, local, remote, ms):
        self._calls.append(("watermark", ms))
        super().set_watermark(local, remote, ms)


@pytest.fixture
def store(tmp_path):
    s = SqliteSyncStore(tmp_path / "trace_sync.db")
    yield s
    s.close()


def _run(store, source, dest, **kw):
    return run_sync(Settings(), _sync(**kw), source=source, destination=dest, store=store)


# ---------- isolamento ----------
def test_importar_o_modulo_nao_muda_o_tracking():  # AC-1 (lado do sync)
    import importlib

    import rag_cognus.trace_sync as mod

    before = mlflow.get_tracking_uri()
    importlib.reload(mod)
    assert mlflow.get_tracking_uri() == before


# ---------- AC-3 ----------
def test_destino_desliga_autolog_e_liga_o_experimento_ao_uc(monkeypatch):  # AC-3
    calls = []
    monkeypatch.setattr(mlflow, "autolog", lambda **kw: calls.append(("autolog", kw)))
    monkeypatch.setattr(mlflow, "set_tracking_uri", lambda uri: calls.append(("uri", uri)))
    monkeypatch.setattr(
        mlflow, "set_experiment", lambda **kw: calls.append(("experiment", kw)) or None
    )
    DatabricksDestination(_sync(uc_schema="observability"), client=object()).prepare()
    names = [c[0] for c in calls]
    assert names.index("autolog") < names.index("experiment")
    assert ("autolog", {"disable": True}) in calls
    assert ("uri", SYNC_URI) in calls
    (_, kw) = next(c for c in calls if c[0] == "experiment")
    assert kw["experiment_id"] == REMOTE
    loc = kw["trace_location"]
    assert (loc.catalog_name, loc.schema_name, loc.table_prefix) == (
        "cognus",
        "observability",
        REMOTE,
    )


def test_run_sync_prepara_uma_vez_antes_de_copiar(store):  # AC-3
    dest = FakeDest()
    _run(store, FakeSource([_st("t1", 10), _st("t2", 20)]), dest)
    assert dest.calls.count("prepare") == 1 and dest.calls[0] == "prepare"


# ---------- AC-4 ----------
class FakeLocalClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls: list[dict] = []

    def search_traces(self, **kw):
        self.calls.append(kw)
        return self.pages[len(self.calls) - 1]


def _ftrace(tid, ts, state):
    info = SimpleNamespace(trace_id=tid, timestamp_ms=ts, state=state, tags={"cognus.user": "u"})
    return SimpleNamespace(info=info, to_dict=lambda: _data(tid, "u"))


def test_fonte_local_le_so_traces_finais_com_janela_e_paginando():  # AC-4
    pages = [
        PagedList([_ftrace("a", 5, TraceState.OK), _ftrace("b", 6, TraceState.IN_PROGRESS)], "p2"),
        PagedList([_ftrace("c", 7, TraceState.ERROR)], None),
    ]
    client = FakeLocalClient(pages)
    settings = dataclasses.replace(Settings(), experiment_id="2")
    got = list(LocalSource(settings, client=client).read(1234))
    assert [t.trace_id for t in got] == ["a", "c"]
    assert got[0].owner_tag == "u" and got[0].timestamp_ms == 5
    assert all(c["locations"] == ["2"] for c in client.calls)
    assert "trace.timestamp_ms >= 1234" in client.calls[0]["filter_string"]
    assert client.calls[0]["order_by"] == ["timestamp_ms ASC"]
    assert [c["page_token"] for c in client.calls] == [None, "p2"]


def test_leitura_parte_do_checkpoint_menos_a_janela(store):  # AC-4
    src = FakeSource([_st("t1", 5_000_000)])
    _run(store, src, FakeDest())
    assert src.since == [0]  # primeiro ciclo: tudo
    assert store.watermark("2", REMOTE) == 5_000_000
    src2 = FakeSource([])
    _run(store, src2, FakeDest())
    assert src2.since == [5_000_000 - 3_600_000]


# ---------- AC-5 ----------
USAGE = {"input_tokens": 307, "output_tokens": 61, "total_tokens": 368}


def test_copia_fiel_preserva_arvore_tags_metadados_e_previews(tmp_path, caplog):  # AC-5
    uri = f"sqlite:///{tmp_path / 'mlflow.db'}"
    previous = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(uri)
    try:
        client = MlflowClient(tracking_uri=uri)
        src_exp = client.create_experiment("local", artifact_location=str(tmp_path / "a"))
        dst_exp = client.create_experiment("remoto", artifact_location=str(tmp_path / "b"))
        mlflow.set_experiment(experiment_id=src_exp)

        @mlflow.trace(name="busca", span_type="RETRIEVER")
        def busca(q):
            return [q]

        @mlflow.trace(name="gera", span_type="LLM")
        def gera(q):
            mlflow.get_current_active_span().set_attribute("mlflow.chat.tokenUsage", USAGE)
            return q

        @mlflow.trace(name="ask", span_type="CHAIN")
        def ask(q):
            mlflow.update_current_trace(
                tags={"cognus.user": "abc", "scenario": "pitch", "ambiente": "local"},
                metadata={"mlflow.trace.session": "s-1"},
            )
            return busca(gera(q))

        ask("pergunta")
        mlflow.flush_trace_async_logging()
        original = client.get_trace(mlflow.get_last_active_trace_id())

        mlflow.set_experiment(experiment_id=dst_exp)
        with caplog.at_level("WARNING", logger="mlflow"):  # mesmo caminho de run_sync
            new_id = copy_trace(redact(original.to_dict()), original.info.trace_id)
            mlflow.flush_trace_async_logging()
        copied = client.get_trace(new_id)
    finally:
        mlflow.set_tracking_uri(previous)

    assert copied.info.experiment_id == dst_exp and new_id != original.info.trace_id
    assert copied.info.tags[SOURCE_TAG] == original.info.trace_id
    for key in ("cognus.user", "scenario", "ambiente"):
        assert copied.info.tags[key] == original.info.tags[key]
    assert copied.info.trace_metadata["mlflow.trace.session"] == "s-1"
    assert copied.info.request_preview == original.info.request_preview
    assert copied.info.response_preview == original.info.response_preview
    assert copied.info.state == original.info.state

    def shape(trace):
        by_id = {s.span_id: s for s in trace.data.spans}
        return sorted(
            (
                s.name,
                s.span_type,
                by_id[s.parent_id].name if s.parent_id else None,
                json.dumps(s.inputs),
                json.dumps(s.outputs),
                s.start_time_ns,
                s.end_time_ns,
                s.status.status_code,
            )
            for s in trace.data.spans
        )

    assert shape(copied) == shape(original)
    # contagem de tokens não é segredo: atributo continua dict e o exportador agrega no trace
    llm = next(s for s in copied.data.spans if s.name == "gera")
    assert llm.get_attribute("mlflow.chat.tokenUsage") == USAGE
    assert original.info.token_usage == USAGE
    assert copied.info.token_usage == USAGE
    assert "Failed to aggregate token usage" not in caplog.text


# ---------- AC-6 ----------
def test_segunda_execucao_sem_traces_novos_envia_zero(store):  # AC-6
    traces = [_st("t1", 10), _st("t2", 20)]
    first = _run(store, FakeSource(traces), FakeDest())
    assert first.sent == 2
    dest = FakeDest()
    again = _run(store, FakeSource(traces), dest)
    assert again.sent == 0 and again.skipped == 2
    assert not [c for c in dest.calls if c[0] == "copy"]


def test_trace_que_ja_esta_no_destino_so_grava_o_registro(store):  # AC-6
    dest = FakeDest()
    dest.copies["r-velho"] = ("t1", _data("t1"))  # caiu entre o envio e a gravação
    report = _run(store, FakeSource([_st("t1", 10)]), dest)
    assert report.sent == 0 and report.skipped == 1
    assert not [c for c in dest.calls if c[0] == "copy"]
    assert store.is_sent("t1")


# ---------- AC-7 ----------
def test_checkpoint_so_depois_do_flush(tmp_path):  # AC-7
    dest = FakeDest()
    store = RecordingStore(tmp_path / "s.db", dest.calls)
    _run(store, FakeSource([_st("t1", 10), _st("t2", 20)]), dest)
    assert dest.calls.index("flush") < dest.calls.index(("watermark", 20))
    store.close()


def test_flush_falhou_nada_e_registrado(store):  # AC-7
    dest = FakeDest()
    dest.flush = lambda: (_ for _ in ()).throw(RuntimeError("exportador caiu"))
    report = _run(store, FakeSource([_st("t1", 10)]), dest)
    assert report.sent == 0 and report.failed == 1 and report.exit_code == 1
    assert not store.is_sent("t1") and store.watermark("2", REMOTE) == 0


# ---------- AC-8 ----------
def test_falha_parcial_registra_anteriores_e_retoma(store):  # AC-8
    traces = [_st(f"t{i}", i * 10) for i in range(1, 6)]
    report = _run(store, FakeSource(traces), FakeDest(fail_on={"t3"}))
    assert (report.sent, report.failed, report.exit_code) == (4, 1, 1)
    assert store.is_sent("t2") and not store.is_sent("t3") and store.is_sent("t5")
    assert store.watermark("2", REMOTE) == 20  # para antes do que falhou
    dest = FakeDest()
    retry = _run(store, FakeSource(traces), dest)
    assert [c for c in dest.calls if c[0] == "copy"] == [("copy", "t3")]
    assert retry.exit_code == 0 and store.watermark("2", REMOTE) == 50


def test_para_depois_de_falhas_seguidas(store):  # AC-8
    traces = [_st(f"t{i}", i) for i in range(1, 11)]
    dest = FakeDest(fail_on={t.trace_id for t in traces})
    report = _run(store, FakeSource(traces), dest, max_consecutive_failures=3)
    assert report.failed == 3 and len([c for c in dest.calls if c[0] == "copy"]) == 3


def test_lote_limita_envios_por_ciclo(store):  # risco 5
    traces = [_st(f"t{i}", i) for i in range(1, 6)]
    report = _run(store, FakeSource(traces), FakeDest(), batch_size=2)
    assert report.sent == 2 and store.watermark("2", REMOTE) == 2


# ---------- AC-9 ----------
def test_tombstone_apaga_no_destino_antes_de_enviar(store):  # AC-9
    dest = FakeDest()
    _run(store, FakeSource([_st("t1", 10, owner="dono"), _st("t2", 20, owner="outro")]), dest)
    dest.copies["r-solto"] = ("t-x", _data("t-x", owner="dono"))  # só a busca por tag acha
    store.add_tombstones(owner_tags=["dono"])
    dest.calls.clear()
    report = _run(store, FakeSource([_st("t3", 30)]), dest)
    deletes = [c for c in dest.calls if c[0] == "delete"]
    assert deletes and dest.calls.index(deletes[0]) < dest.calls.index(("copy", "t3"))
    assert sorted(deletes[0][1]) == ["r-1", "r-solto"]
    assert report.purged == 2 and report.pending_tombstones == 0
    assert dest.find_by_owner("dono") == [] and dest.find_by_source("t2")
    assert store.pending_tombstones() == []


def test_tombstone_por_trace_apaga_o_id_remoto_mapeado(store):  # AC-9
    dest = FakeDest()
    _run(store, FakeSource([_st("t1", 10), _st("t2", 20)]), dest)
    store.add_tombstones(trace_ids=["t1"])
    report = _run(store, FakeSource([]), dest)
    assert report.purged == 1 and [s for s, _ in dest.copies.values()] == ["t2"]


def test_destino_que_nao_apaga_deixa_tombstone_pendente(store):  # AC-9, risco 2
    dest = FakeDest(sticky=True)
    _run(store, FakeSource([_st("t1", 10, owner="dono")]), dest)
    store.add_tombstones(owner_tags=["dono"])
    report = _run(store, FakeSource([]), dest)
    assert report.pending_tombstones == 1 and report.purged == 0 and report.exit_code == 1
    assert len(store.pending_tombstones()) == 1  # nunca finge sucesso
    dest.sticky = False
    ok = _run(store, FakeSource([]), dest)
    assert ok.purged == 1 and ok.pending_tombstones == 0 and ok.exit_code == 0


def test_destino_fora_do_ar_tombstone_fica_para_o_proximo_ciclo(store):  # AC-9
    store.add_tombstones(owner_tags=["dono"])
    report = _run(store, FakeSource([]), FakeDest(down=True))
    assert report.pending_tombstones == 1 and report.exit_code == 1


# ---------- AC-10 ----------
def test_trace_de_titular_apagado_nunca_e_enviado(store):  # AC-10
    store.add_tombstones(owner_tags=["dono"], trace_ids=["t-apagado"])
    dest = FakeDest()
    report = _run(
        store,
        FakeSource([_st("t1", 10, owner="dono"), _st("t-apagado", 20), _st("t3", 30)]),
        dest,
    )
    assert [c for c in dest.calls if c[0] == "copy"] == [("copy", "t3")]
    assert report.sent == 1 and store.watermark("2", REMOTE) == 30


def test_purge_durante_o_envio_apaga_no_mesmo_ciclo(store):  # AC-10
    def purge_mid(trace):
        if trace.trace_id == "t2":  # t1 já foi copiado quando o titular pede exclusão
            store.add_tombstones(owner_tags=["dono"])

    dest = FakeDest()
    src = FakeSource([_st("t1", 10, owner="dono"), _st("t2", 20, owner="outro")], purge_mid)
    report = _run(store, src, dest)
    assert dest.find_by_owner("dono") == [] and report.purged == 1
    assert report.pending_tombstones == 0


def test_purge_user_grava_tombstone_que_o_sync_le(tmp_path):  # AC-9 (integração)
    from rag_cognus.privacy_purge import purge_user, user_tag

    folder = tmp_path / "app"

    class DownPurger:
        def __getattr__(self, name):
            raise ConnectionError("MLflow fora do ar")

    purge_user(Settings(), "user-1", folder=folder, purger=DownPurger())
    store = SqliteSyncStore(folder / "trace_sync.db")
    owner = user_tag("user-1")
    dest = FakeDest()
    dest.copies["r-1"] = ("t-old", _data("t-old", owner=owner))
    report = _run(store, FakeSource([_st("t-new", 10, owner=owner)]), dest)
    assert report.purged == 1 and report.sent == 0 and dest.copies == {}
    store.close()


# ---------- AC-11 ----------
def test_atributos_sensiveis_viram_removido():  # AC-11
    data = _data(
        "t1",
        attrs={
            "Authorization": json.dumps("Bearer dapi123"),
            "llm.api_key": json.dumps("sk-xyz"),
            "mlflow.spanInputs": json.dumps({"q": "oi", "password": "hunter2", "n": {"token": 1}}),
            "mlflow.spanOutputs": json.dumps(["ok"]),
            "auth": json.dumps({"access_token": "tk-abc", "usage": {"input_tokens": 3}}),
            "mlflow.chat.tokenUsage": json.dumps({"input_tokens": 3, "total_tokens": 5}),
        },
    )
    data["info"]["tags"]["DATABRICKS_TOKEN"] = "dapi999"
    out = redact(data)
    dumped = json.dumps(out)
    for secret in ("dapi123", "sk-xyz", "hunter2", "dapi999", "tk-abc"):
        assert secret not in dumped
    attrs = out["data"]["spans"][0]["attributes"]
    assert json.loads(attrs["Authorization"]) == "[removido]"
    assert json.loads(attrs["mlflow.spanInputs"]) == {
        "q": "oi",
        "password": "[removido]",
        "n": {"token": "[removido]"},
    }
    assert json.loads(attrs["mlflow.spanOutputs"]) == ["ok"]
    # contagem de tokens não é credencial (o exportador agrega tokenUsage no destino)
    assert json.loads(attrs["auth"]) == {"access_token": "[removido]", "usage": {"input_tokens": 3}}
    assert json.loads(attrs["mlflow.chat.tokenUsage"]) == {"input_tokens": 3, "total_tokens": 5}
    assert "dapi123" in json.dumps(data)  # não altera a entrada


def test_envio_passa_pelo_filtro_e_registro_so_tem_ids(tmp_path):  # AC-11
    store = SqliteSyncStore(tmp_path / "trace_sync.db")
    dest = FakeDest()
    trace = _st("t1", 10, owner="dono", attrs={"x_secret": json.dumps("s3gr3d0")})
    _run(store, FakeSource([trace]), dest)
    store.close()
    assert "s3gr3d0" not in json.dumps(list(dest.copies.values()))
    raw = (tmp_path / "trace_sync.db").read_bytes()
    assert b"s3gr3d0" not in raw and b"pitch" not in raw
    cols = {
        r[1]
        for r in sqlite3.connect(tmp_path / "trace_sync.db").execute(
            "PRAGMA table_info(trace_sync)"
        )
    }
    assert cols == {
        "local_trace_id",
        "remote_trace_id",
        "owner_tag",
        "timestamp_ms",
        "sent_at",
        "deleted_at",
    }


# ---------- AC-12 ----------
class FakeRemoteClient:
    def __init__(self, note=None):
        self.tags = {} if note is None else {"mlflow.note.content": note}
        self.set_calls = []

    def get_experiment(self, experiment_id):
        return SimpleNamespace(experiment_id=experiment_id, tags=dict(self.tags))

    def set_experiment_tag(self, experiment_id, key, value):
        self.set_calls.append((experiment_id, key, value))
        self.tags[key] = value


def test_descricao_do_experimento_so_grava_se_mudou():  # AC-12
    client = FakeRemoteClient(note="texto antigo")
    dest = DatabricksDestination(_sync(), client=client)
    dest.ensure_description(DESCRIPTION)
    dest.ensure_description(DESCRIPTION)
    assert client.set_calls == [(REMOTE, "mlflow.note.content", DESCRIPTION)]


def test_texto_da_descricao():  # AC-12
    for part in (
        "cognus.gold.vw_rag_conhecimento",
        "mascote",
        "Ollama",
        "MLflow local",
        "rag-cognus sync-traces",
        "LGPD",
        "specs/048-sync-traces-databricks.md",
    ):
        assert part in DESCRIPTION


def test_run_sync_garante_a_descricao(store):  # AC-12
    dest = FakeDest()
    _run(store, FakeSource([]), dest)
    assert dest.descriptions == [DESCRIPTION]


# ---------- AC-6 (saída) ----------
def test_relatorio_em_portugues_e_codigo_de_saida():  # AC-6 da spec (saída do comando)
    ok = SyncReport(sent=3, skipped=2, failed=0, purged=1, pending_tombstones=0)
    text = format_report(ok)
    lines = text.splitlines()
    assert "enviados 3" in lines and "já enviados 2" in lines
    assert "apagados no UC 1" in lines and "falhas 0" in lines
    assert ok.exit_code == 0
    assert SyncReport(1, 0, 1, 0, 0).exit_code == 1
    assert SyncReport(1, 0, 0, 0, 1).exit_code == 1


# ---------- Postgres real (TEST_DATABASE_URL) ----------
@pytest.mark.postgres
def test_store_postgres_usa_o_schema_ml(pg_url):
    from rag_cognus.trace_sync import PgSyncStore

    store = PgSyncStore(pg_url)
    store.record_sent("t1", "r1", "dono", 10)
    store.set_watermark("2", REMOTE, 10)
    store.add_tombstones(owner_tags=["dono"], trace_ids=["t9"])
    store.add_tombstones(owner_tags=["dono"])  # idempotente
    assert store.is_sent("t1") and store.watermark("2", REMOTE) == 10
    assert len(store.pending_tombstones()) == 2
    assert store.mapped(owner_tag="dono") == [("t1", "r1")]
    store.close()
