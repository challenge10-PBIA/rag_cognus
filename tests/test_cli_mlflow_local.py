"""Spec 012: `rag-cognus mlflow-local` sobe o servidor com o Ollama como LLM dos juízes."""

import os
import sys

import pytest

from rag_cognus import cli

JUDGE_VARS = ("OPENAI_API_BASE", "OPENAI_BASE_URL", "OPENAI_API_KEY")
JUDGE_VARS += ("MLFLOW_GENAI_JUDGE_DEFAULT_MODEL",)
SETTINGS_VARS = ("OLLAMA_BASE_URL", "OLLAMA_JUDGE_MODEL", "OLLAMA_CHAT_MODEL", "RAG_ONLINE_EVAL")


@pytest.fixture
def run_local(monkeypatch, tmp_path):
    """Roda `main()` com subprocess e porta falsos; devolve (command, env) do subprocess."""
    for name in JUDGE_VARS + SETTINGS_VARS:
        monkeypatch.delenv(name, raising=False)
    calls = []

    def fake_call(command, env=None):
        calls.append((command, env))
        return 0

    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "port_in_use", lambda port: False)
    monkeypatch.setattr(cli.subprocess, "call", fake_call)
    data_dir = tmp_path / "mlflow"
    argv = ["rag-cognus", "mlflow-local", "--port", "5001", "--data-dir", str(data_dir)]
    monkeypatch.setattr(sys, "argv", argv)

    def run():
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        assert exit_info.value.code == 0
        assert len(calls) == 1
        return calls[0]

    run.data_dir = data_dir.resolve()
    return run


def test_mlflow_local_passes_ollama_judge_env(monkeypatch, run_local):  # AC-1
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    command, env = run_local()
    assert env["OPENAI_API_BASE"] == "http://127.0.0.1:11434/v1"
    assert env["OPENAI_API_KEY"] == "ollama"
    assert (
        env["MLFLOW_GENAI_JUDGE_DEFAULT_MODEL"]
        == "openai:/eriktonon/deepseek-v4.1-flash-1017:latest"
    )
    assert env["PATH"] == os.environ["PATH"]  # herda o resto do ambiente
    folder = run_local.data_dir
    assert command == [
        sys.executable,
        "-m",
        "mlflow",
        "server",
        "--host",
        "127.0.0.1",
        "--port",
        "5001",
        "--backend-store-uri",
        "sqlite:///" + str(folder / "mlflow.db"),
        "--serve-artifacts",
        "--artifacts-destination",
        str(folder / "artifacts"),
    ]


def test_mlflow_local_uses_judge_model(monkeypatch, run_local):  # AC-1 (OLLAMA_JUDGE_MODEL)
    monkeypatch.setenv("OLLAMA_JUDGE_MODEL", "llama3.2:3b")
    _, env = run_local()
    assert env["MLFLOW_GENAI_JUDGE_DEFAULT_MODEL"] == "openai:/llama3.2:3b"


def test_mlflow_local_keeps_existing_vars_and_hides_key(monkeypatch, capsys, run_local):  # AC-2
    secret = "sk-valor-que-nao-pode-aparecer"
    monkeypatch.setenv("OPENAI_API_BASE", "http://outro-host:9999/v1")
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv(
        "MLFLOW_GENAI_JUDGE_DEFAULT_MODEL", "ollama:/eriktonon/deepseek-v4.1-flash-1017:latest"
    )
    _, env = run_local()
    assert env["OPENAI_API_BASE"] == "http://outro-host:9999/v1"
    assert env["OPENAI_API_KEY"] == secret
    assert (
        env["MLFLOW_GENAI_JUDGE_DEFAULT_MODEL"]
        == "ollama:/eriktonon/deepseek-v4.1-flash-1017:latest"
    )
    out = capsys.readouterr()
    assert secret not in out.out + out.err
    assert (
        "ollama:/eriktonon/deepseek-v4.1-flash-1017:latest" in out.out
    )  # a linha mostra o juiz efetivo


def test_mlflow_local_never_prints_default_key(capsys, run_local):  # AC-2
    run_local()
    out = capsys.readouterr().out
    assert "OPENAI_API_KEY=ollama" not in out
    assert (
        "openai:/eriktonon/deepseek-v4.1-flash-1017:latest" in out
        and "http://127.0.0.1:11434/v1" in out
    )


@pytest.mark.parametrize(
    "base",
    ["http://127.0.0.1:11434/", "http://127.0.0.1:11434/v1", "http://127.0.0.1:11434/v1/"],
)
def test_mlflow_local_single_v1_suffix(monkeypatch, run_local, base):  # AC-3
    monkeypatch.setenv("OLLAMA_BASE_URL", base)
    _, env = run_local()
    assert env["OPENAI_API_BASE"] == "http://127.0.0.1:11434/v1"


def test_mlflow_local_starts_with_defaults_on_bad_settings(monkeypatch, capsys, run_local):
    # Risco da spec 012: .env inválido não impede o MLflow de subir; usa os padrões.
    monkeypatch.setenv("RAG_ONLINE_EVAL", "talvez")
    _, env = run_local()
    assert env["OPENAI_API_BASE"] == "http://127.0.0.1:11434/v1"
    assert (
        env["MLFLOW_GENAI_JUDGE_DEFAULT_MODEL"]
        == "openai:/eriktonon/deepseek-v4.1-flash-1017:latest"
    )
    assert "RAG_ONLINE_EVAL" in capsys.readouterr().out  # avisa em uma linha


def test_mlflow_local_respects_openai_base_url(monkeypatch, capsys, run_local):  # AC-2
    # OPENAI_BASE_URL é o nome novo da mesma base; não criar uma segunda base conflitante.
    monkeypatch.setenv("OPENAI_BASE_URL", "http://outro-host:9999/v1")
    _, env = run_local()
    assert "OPENAI_API_BASE" not in env
    assert env["OPENAI_BASE_URL"] == "http://outro-host:9999/v1"
    assert "http://outro-host:9999/v1" in capsys.readouterr().out


# ---------- spec 041 AC-11: backend store no Postgres ----------
def test_mlflow_local_uses_postgres_backend_store(monkeypatch, capsys, run_local):  # 041 AC-11
    uri = "postgresql+psycopg://cognus:segredo@127.0.0.1:5432/mlflow"
    monkeypatch.setenv("MLFLOW_BACKEND_STORE_URI", uri)
    command, _ = run_local()
    assert command[command.index("--backend-store-uri") + 1] == uri
    assert command[command.index("--artifacts-destination") + 1] == str(
        run_local.data_dir / "artifacts"
    )
    out = capsys.readouterr().out
    assert "segredo" not in out and "127.0.0.1:5432/mlflow" in out


def test_mlflow_local_default_backend_is_sqlite(monkeypatch, run_local):  # 041 AC-11
    monkeypatch.setenv("MLFLOW_BACKEND_STORE_URI", "")
    command, _ = run_local()
    expected = "sqlite:///" + str(run_local.data_dir / "mlflow.db")
    assert command[command.index("--backend-store-uri") + 1] == expected


@pytest.mark.parametrize(
    "uri",
    ["databricks://perfil", "postgresql+psycopg://cognus:x@db.example.com:5432/mlflow"],
)
def test_mlflow_local_rejects_remote_backend(monkeypatch, uri):  # 041 AC-11
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "port_in_use", lambda port: False)
    monkeypatch.setenv("MLFLOW_BACKEND_STORE_URI", uri)
    monkeypatch.setattr(sys, "argv", ["rag-cognus", "mlflow-local"])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 2


def test_mlflow_local_host_defaults_to_loopback(run_local):  # spec 019 AC-B
    command, _ = run_local()
    assert command[command.index("--host") + 1] == "127.0.0.1"
    assert "--allowed-hosts" not in command


def test_mlflow_local_host_and_allowed_hosts_for_compose(monkeypatch, run_local):  # 019 AC-B
    allowed = "mlflow,mlflow:5001,localhost,localhost:5001,127.0.0.1,127.0.0.1:5001"
    monkeypatch.setattr(sys, "argv", sys.argv + ["--host", "0.0.0.0", "--allowed-hosts", allowed])
    command, _ = run_local()
    assert command[command.index("--host") + 1] == "0.0.0.0"
    assert command[command.index("--allowed-hosts") + 1] == allowed
