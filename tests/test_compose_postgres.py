"""Spec 041 AC-1: serviço Postgres + pgvector no compose.yaml da raiz."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_compose_postgres_service():  # AC-1
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    pg = compose["services"]["postgres"]
    assert pg["image"] == "pgvector/pgvector:0.8.7-pg18"
    assert pg["ports"] == ["127.0.0.1:5432:5432"]
    assert "cognus_pgdata:/var/lib/postgresql" in pg["volumes"]
    assert "cognus_pgdata" in compose["volumes"]
    assert any("pg_isready" in part for part in pg["healthcheck"]["test"])
    assert pg["environment"]["POSTGRES_PASSWORD"].startswith("${POSTGRES_PASSWORD:?")
    assert "./infra/postgres/init:/docker-entrypoint-initdb.d:ro" in pg["volumes"]


def test_init_sql_creates_extension_schemas_and_mlflow_db():  # AC-1
    sql = (ROOT / "infra/postgres/init/01-init.sql").read_text()
    for part in (
        "CREATE EXTENSION IF NOT EXISTS vector",
        "CREATE SCHEMA IF NOT EXISTS app",
        "CREATE SCHEMA IF NOT EXISTS ml",
        "CREATE DATABASE mlflow",
    ):
        assert part in sql


def test_env_example_documents_postgres():  # AC-1
    text = (ROOT / ".env.example").read_text()
    for name in ("POSTGRES_PASSWORD=", "DATABASE_URL=", "MLFLOW_BACKEND_STORE_URI="):
        assert name in text
