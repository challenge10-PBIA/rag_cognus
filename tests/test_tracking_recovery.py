"""Spec 047: o tracing do MLflow retoma quando o MLflow sobe depois da API (offline)."""

import threading
import time
from pathlib import Path

import pytest
import yaml

from rag_cognus import evaluation
from rag_cognus.config import Settings


@pytest.fixture(autouse=True)
def fresh_state():
    evaluation.reset_tracking_state()
    yield
    evaluation.reset_tracking_state()


def settings():
    return Settings(tracking_uri="http://127.0.0.1:5001")


class Recorder:
    def __init__(self, fail=False, delay=0.0):
        self.calls = 0
        self.fail = fail
        self.delay = delay
        self.lock = threading.Lock()

    def __call__(self, s):
        with self.lock:
            self.calls += 1
        time.sleep(self.delay)
        if self.fail:
            raise ConnectionError("MLflow caiu de novo")


def wait_done():
    assert evaluation.wait_tracking(timeout=2)


def test_ac1_mlflow_fora_nao_configura():
    configure = Recorder()
    assert (
        evaluation.ensure_tracking(settings(), available=lambda uri: False, configure=configure)
        is False
    )
    wait_done()
    assert configure.calls == 0


def test_ac2_mlflow_volta_configura_uma_vez_sem_travar():
    up = {"ok": False}
    configure = Recorder(delay=0.3)
    available = lambda uri: up["ok"]  # noqa: E731
    assert evaluation.ensure_tracking(settings(), available=available, configure=configure) is False
    up["ok"] = True
    start = time.monotonic()
    assert evaluation.ensure_tracking(settings(), available=available, configure=configure) is False
    assert time.monotonic() - start < 0.1  # não espera a configuração
    wait_done()
    assert evaluation.ensure_tracking(settings(), available=available, configure=configure) is True
    assert evaluation.ensure_tracking(settings(), available=available, configure=configure) is True
    assert configure.calls == 1


def test_ac3_threads_simultaneas_configuram_uma_vez():
    configure = Recorder(delay=0.1)
    threads = [
        threading.Thread(
            target=evaluation.ensure_tracking,
            args=(settings(),),
            kwargs={"available": lambda u: True, "configure": configure},
        )
        for _ in range(20)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wait_done()
    assert configure.calls == 1


def test_ac4_falha_tenta_de_novo():
    configure = Recorder(fail=True)
    evaluation.ensure_tracking(settings(), available=lambda u: True, configure=configure)
    wait_done()
    configure.fail = False
    evaluation.ensure_tracking(settings(), available=lambda u: True, configure=configure)
    wait_done()
    assert configure.calls == 2
    assert (
        evaluation.ensure_tracking(settings(), available=lambda u: True, configure=configure)
        is True
    )


def test_ac2_configura_experimento_e_autolog(monkeypatch):
    """A configuração real chama set_experiment e autolog (com o MLflow simulado)."""
    calls = []
    monkeypatch.setattr(
        evaluation.mlflow, "set_tracking_uri", lambda uri: calls.append(("uri", uri))
    )
    monkeypatch.setattr(
        evaluation.mlflow, "set_experiment", lambda *a, **k: calls.append(("exp", a, k))
    )
    import importlib

    # mlflow.langchain é carregado sob demanda: o patch vai no módulo de verdade.
    monkeypatch.setattr(
        importlib.import_module("mlflow.langchain"),
        "autolog",
        lambda **k: calls.append(("autolog", k)),
    )
    s = Settings(tracking_uri="http://127.0.0.1:5001", experiment_id="2")
    evaluation.ensure_tracking(s, available=lambda u: True)
    wait_done()
    assert ("exp", (), {"experiment_id": "2"}) in calls
    assert any(c[0] == "autolog" for c in calls)


def test_ac5_subida_com_mlflow_no_ar_marca_configurado():
    configure = Recorder()
    evaluation.mark_tracking_ready(settings())
    assert (
        evaluation.ensure_tracking(settings(), available=lambda u: True, configure=configure)
        is True
    )
    assert configure.calls == 0


def test_ac5_api_chama_ensure_tracking_a_cada_requisicao(monkeypatch):
    from fastapi.testclient import TestClient

    from rag_cognus.api.app import Services, create_app

    seen = []
    monkeypatch.setattr(
        evaluation, "ensure_tracking", lambda s, **k: seen.append(s.tracking_uri) or True
    )
    monkeypatch.setenv("AUTH_JWT_SECRET", "x" * 48)
    app = create_app(Services(Settings(tracking_uri="http://127.0.0.1:5001")))
    client = TestClient(app)
    client.get("/v1/health")
    client.get("/v1/health")
    assert seen == ["http://127.0.0.1:5001", "http://127.0.0.1:5001"]


def test_ac6_compose_api_espera_mlflow_saudavel():
    compose = yaml.safe_load((Path(__file__).resolve().parents[1] / "compose.yaml").read_text())
    assert compose["services"]["api"]["depends_on"]["mlflow"]["condition"] == "service_healthy"


def test_ac7_testes_nunca_tocam_o_mlflow_real():
    """Sem `available=`, a checagem de saúde fica desligada nos testes (conftest)."""
    configure = Recorder()
    assert evaluation.ensure_tracking(settings(), configure=configure) is False
    wait_done()
    assert configure.calls == 0
