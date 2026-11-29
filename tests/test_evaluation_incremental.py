"""Spec 041 AC-12..AC-14: casos online, avaliação incremental e comparação com a linha de base."""

import dataclasses

import mlflow
import pytest

from rag_cognus.config import Settings
from rag_cognus.evaluation import (
    compare_fingerprints,
    config_fingerprint,
    dataset_digest,
    evaluate_incremental,
    promote_baseline,
)
from rag_cognus.ml_store import online_case
from rag_cognus.retrieval import GoldRetriever


class FakeMl:
    """MlStore em memória, mesma interface usada pela avaliação incremental."""

    def __init__(self):
        self.store, self.configs = {}, {}

    def register_fingerprint(self, fingerprint, config):
        self.configs[fingerprint] = config

    def results(self, fingerprint, dataset):
        return {
            cid: metrics
            for (cid, fp, ds), metrics in self.store.items()
            if fp == fingerprint and ds == dataset
        }

    def save_results(self, fingerprint, dataset, run_id, metrics_by_case):
        for cid, metrics in metrics_by_case.items():
            self.store[(cid, fingerprint, dataset)] = metrics

    def latest_fingerprint(self, dataset):
        fps = [fp for (_, fp, ds) in self.store if ds == dataset]
        return fps[-1] if fps else None


def _cases(n):
    return [
        {"case_id": f"c{i}", "inputs": {"query": f"pergunta {i}"}, "expectations": {}}
        for i in range(n)
    ]


@pytest.fixture
def setup(documents, isolated_tracking):
    settings = dataclasses.replace(Settings(), tracking_uri=isolated_tracking, experiment="incr")
    calls = []

    def fake_evaluate(cases, retriever, settings, pipeline=None, judge=None, **kwargs):
        calls.append([c["case_id"] for c in cases])
        with mlflow.start_run(run_name=kwargs.get("run_name")) as run:
            mlflow.set_tags(kwargs.get("tags") or {})
        score = 1.0 if settings.chat_model == "outro" else 0.5
        rows = {
            "case_id": [c["case_id"] for c in cases],
            "query": [c["inputs"]["query"] for c in cases],
            "response": [""] * len(cases),
            "recall_at_k": [score] * len(cases),
            "judge_label": ["yes"] * len(cases),
        }
        return {"run_id": run.info.run_id, "metrics": {}, "rows": rows}

    return settings, GoldRetriever(documents, settings), FakeMl(), fake_evaluate, calls


def test_fingerprint_changes_with_model_and_gold(documents):  # AC-13
    settings = Settings()
    retriever = GoldRetriever(documents, settings)
    base, config = config_fingerprint(settings, retriever, mode="rag", judged=True)
    assert config["chat_model"] == settings.chat_model and len(base) == 16
    other = dataclasses.replace(settings, chat_model="outro")
    assert config_fingerprint(other, retriever, mode="rag", judged=True)[0] != base
    smaller = GoldRetriever(documents[:2], settings)
    assert config_fingerprint(settings, smaller, mode="rag", judged=True)[0] != base
    # No modo só recuperação o modelo de chat não entra na impressão digital.
    retrieval = config_fingerprint(settings, retriever, mode="retrieval", judged=False)[0]
    assert config_fingerprint(other, retriever, mode="retrieval", judged=False)[0] == retrieval


def test_dataset_digest_is_content_based():  # AC-13
    assert dataset_digest(_cases(3)) == dataset_digest(list(reversed(_cases(3))))
    assert dataset_digest(_cases(3)) != dataset_digest(_cases(4))


def test_incremental_only_evaluates_new_cases(setup):  # AC-13
    settings, retriever, ml, fake_evaluate, calls = setup
    first = evaluate_incremental(
        _cases(10), "golden", retriever, settings, ml, None, None, fake_evaluate
    )
    assert (first["cases_new"], first["cases_total"]) == (10, 10)
    second = evaluate_incremental(
        _cases(12), "golden", retriever, settings, ml, None, None, fake_evaluate
    )
    assert calls[-1] == ["c10", "c11"]
    assert (second["cases_new"], second["cases_total"]) == (2, 12)
    run = mlflow.get_run(second["run_id"])
    assert run.data.metrics["cases_new"] == 2 and run.data.metrics["cases_total"] == 12
    assert run.data.metrics["cumulative/recall_at_k"] == 0.5
    assert run.data.metrics["cumulative/judge_label"] == 1.0
    assert run.data.tags["config_fingerprint"] == second["config_fingerprint"]
    assert run.data.tags["dataset_digest"] == dataset_digest(_cases(12))
    nothing = evaluate_incremental(
        _cases(12), "golden", retriever, settings, ml, None, None, fake_evaluate
    )
    assert nothing["cases_new"] == 0 and len(calls) == 2  # nada novo: sem prever/julgar


def test_new_model_reevaluates_everything_and_compares(setup):  # AC-13, AC-14
    settings, retriever, ml, fake_evaluate, calls = setup
    pipeline = object()  # modo RAG: o modelo de chat entra na impressão digital
    base = evaluate_incremental(
        _cases(4), "golden", retriever, settings, ml, pipeline, None, fake_evaluate
    )
    promote_baseline(settings, base["config_fingerprint"])
    newer = dataclasses.replace(settings, chat_model="outro")
    result = evaluate_incremental(
        _cases(4), "golden", retriever, newer, ml, pipeline, None, fake_evaluate
    )
    assert result["cases_new"] == 4 and result["config_fingerprint"] != base["config_fingerprint"]
    assert result["delta"]["recall_at_k"] == pytest.approx(0.5)
    run = mlflow.get_run(result["run_id"])
    assert run.data.metrics["delta/recall_at_k"] == pytest.approx(0.5)
    assert run.data.tags["baseline_fingerprint"] == base["config_fingerprint"]
    table = compare_fingerprints(
        ml, "golden", result["config_fingerprint"], base["config_fingerprint"]
    )
    assert table["common"] == 4
    assert table["metrics"]["recall_at_k"] == {"current": 1.0, "against": 0.5, "delta": 0.5}
    promote_baseline(settings, result["config_fingerprint"])
    experiment = mlflow.get_experiment_by_name("incr")
    assert experiment.tags["baseline_fingerprint"] == result["config_fingerprint"]


def test_online_case_shape():  # AC-12
    case = online_case("abc", "Como respirar?", "voz_saude_vocal")
    assert case == {
        "case_id": "ask-abc",
        "inputs": {"query": "Como respirar?", "niche": "voz_saude_vocal"},
        "expectations": {"label_status": "draft", "expected_niche": "voz_saude_vocal"},
        "tags": {"source": "online_ask", "ask_id": "abc"},
    }
    assert online_case("x", "Oi", None)["inputs"] == {"query": "Oi", "niche": None}
