"""Spec 019: o compose.yaml sobe postgres + mlflow + api com um comando (Ollama fica no host)."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def load():
    return yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))


def test_compose_has_the_three_services_and_no_ollama():  # AC-C
    services = load()["services"]
    assert set(services) == {"postgres", "mlflow", "api"}
    assert not any("ollama" in str(s.get("image", "")) for s in services.values())


def test_only_the_api_is_published_outside_loopback():  # AC-C
    services = load()["services"]
    for name in ("postgres", "mlflow"):
        assert all(str(p).startswith("127.0.0.1:") for p in services[name]["ports"]), name
    assert services["api"]["ports"] == ["8001:8001"]  # o celular acessa pela rede Wi-Fi


def test_api_waits_for_postgres_and_uses_service_names():  # AC-C
    api = load()["services"]["api"]
    assert api["depends_on"]["postgres"]["condition"] == "service_healthy"
    env = api["environment"]
    assert "@postgres:5432/cognus" in env["DATABASE_URL"]
    assert env["MLFLOW_TRACKING_URI"] == "http://mlflow:5001"
    assert env["OLLAMA_BASE_URL"] == "http://host.docker.internal:11434"
    assert (env["DATABASE_ALLOWED_HOSTS"], env["MLFLOW_ALLOWED_HOSTS"]) == ("postgres", "mlflow")


def test_secrets_and_local_data_stay_out_of_the_image():  # AC-C
    ignore = set((ROOT / ".dockerignore").read_text(encoding="utf-8").split())
    assert {".env", ".venv", ".cache"} <= ignore
