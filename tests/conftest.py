import json

import mlflow
import pytest
from langchain_core.documents import Document


@pytest.fixture(autouse=True)
def auth_secret(monkeypatch):
    """Spec 042: a API exige AUTH_JWT_SECRET; nos testes, um segredo fixo e falso."""
    monkeypatch.setenv("AUTH_JWT_SECRET", "segredo-de-teste-" + "x" * 40)


@pytest.fixture(autouse=True)
def no_real_mlflow_recovery(monkeypatch):
    """Spec 047: o middleware da API nunca consulta nem configura o MLflow real nos testes."""
    from rag_cognus import evaluation

    monkeypatch.setattr(evaluation, "_health", lambda uri: False)


@pytest.fixture(scope="session", autouse=True)
def isolated_tracking(tmp_path_factory):
    uri = "sqlite:///" + str(tmp_path_factory.mktemp("tracking") / "mlflow.db")
    mlflow.set_tracking_uri(uri)
    mlflow.set_experiment("tests")
    return uri


@pytest.fixture
def documents():
    values = [
        ("a", "Storytelling e oratória para uma apresentação clara.", "apresentacoes_oratoria"),
        ("b", "Rouquidão e saúde vocal: orientações para professores.", "voz_saude_vocal"),
        ("c", "Escuta ativa e feedback em comunicação assertiva.", "assertividade_escuta"),
    ]
    return [
        Document(
            id=cid,
            page_content=text,
            metadata={
                "chunk_id": cid,
                "doc_id": "doc-" + cid,
                "doc_version": "v1",
                "gold_version": "test",
                "retrieval_eligible": True,
                "source_url": "https://example.org/" + cid,
                "title": cid,
                "audience": "teste",
                "nichos_json": json.dumps([niche]),
            },
        )
        for cid, text, niche in values
    ]


@pytest.fixture
def pg_url():
    """Postgres real só com TEST_DATABASE_URL (spec 041); sem ele o teste é pulado."""
    import os
    from urllib.parse import urlparse

    url = os.getenv("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("TEST_DATABASE_URL vazio: testes no Postgres real pulados.")
    if "test" not in urlparse(url.replace("+psycopg", "")).path:
        # Os testes apagam os schemas app/ml: nunca rode contra o banco de verdade.
        pytest.skip("TEST_DATABASE_URL precisa apontar para um banco com 'test' no nome.")
    import psycopg

    with psycopg.connect(url.replace("+psycopg", ""), autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS app CASCADE")
        conn.execute("DROP SCHEMA IF EXISTS ml CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.cognus_schema")
    return url
