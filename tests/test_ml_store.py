"""Spec 041 AC-12: casos de avaliação, log dos asks e resultados no schema `ml` (Postgres real)."""

import dataclasses

import mlflow
import pytest

from rag_cognus.config import Settings
from rag_cognus.ml_store import MlStore, record_online_ask


@pytest.mark.postgres
def test_cases_upsert_and_results(pg_url):
    ml = MlStore(pg_url)
    cases = [
        {"case_id": "g1", "inputs": {"query": "a"}, "expectations": {"label_status": "draft"}},
        {"case_id": "g2", "inputs": {"query": "b"}, "expectations": {}},
    ]
    assert len(ml.upsert_cases("cognus-golden", "golden", cases)) == 2
    assert ml.upsert_cases("cognus-golden", "golden", cases) == []  # nada mudou
    cases[0]["expectations"]["expected_niche"] = "voz_saude_vocal"
    assert [c["case_id"] for c in ml.upsert_cases("cognus-golden", "golden", cases)] == ["g1"]
    assert [c["case_id"] for c in ml.cases("cognus-golden")] == ["g1", "g2"]
    ml.register_fingerprint("fp1", {"chat_model": "x"})
    ml.save_results("fp1", "cognus-golden", "run1", {"g1": {"recall": 1.0}})
    ml.save_results("fp1", "cognus-golden", "run2", {"g1": {"recall": 0.5}, "g2": {"recall": 1}})
    assert ml.results("fp1", "cognus-golden") == {"g1": {"recall": 0.5}, "g2": {"recall": 1}}
    assert ml.latest_fingerprint("cognus-golden") == "fp1"
    reviewed = ml.review_case("g2", {"expected_niche": "clareza_linguagem"})
    assert reviewed["expectations"]["label_status"] == "human_verified"
    ml.close()


@pytest.mark.postgres
def test_record_online_ask_is_idempotent(pg_url, isolated_tracking):  # AC-12
    settings = dataclasses.replace(
        Settings(), database_url=pg_url, tracking_uri=isolated_tracking, online_experiment="onl"
    )
    output = {
        "response": "Respire fundo.",
        "abstained": False,
        "retrieved_chunk_ids": ["a", "b"],
    }
    scored = {"metrics": {"faithfulness": 0.9}, "judges": [{"name": "faithfulness"}]}
    kwargs = dict(created_at="2026-11-29T10:00:00+00:00", query="Como respirar?", niche=None)
    first = record_online_ask(settings, "ask-1", output=output, scored=scored, **kwargs)
    again = record_online_ask(settings, "ask-1", output=output, scored=scored, **kwargs)
    assert first["case_id"] == again["case_id"] == "ask-ask-1"
    assert first["mlflow_dataset"] == "cognus-online-asks"
    ml = MlStore(pg_url)
    assert [c["case_id"] for c in ml.cases("cognus-online-asks")] == ["ask-ask-1"]
    assert ml.ask("ask-1")["retrieved_chunk_ids"] == ["a", "b"]
    ml.close()
    from mlflow.genai.datasets import get_dataset

    mlflow.set_tracking_uri(isolated_tracking)
    assert len(get_dataset(name="cognus-online-asks").to_df()) == 1
