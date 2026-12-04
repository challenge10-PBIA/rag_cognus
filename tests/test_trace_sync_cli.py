"""Spec 048 — agendamento (AC-13) e, depois, CLI `rag-cognus sync-traces` (sem rede)."""

from __future__ import annotations

import plistlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLIST = ROOT / "deploy" / "launchd" / "ai.cognus.sync-traces.plist.example"
README = ROOT / "deploy" / "launchd" / "README.md"
LOG_SUFFIX = "Library/Logs/rag-cognus/sync-traces.log"


def _plist() -> dict:
    with PLIST.open("rb") as fh:
        return plistlib.load(fh)


def test_plist_e_xml_valido_e_chama_sync_traces():
    data = _plist()
    assert data["Label"] == "ai.cognus.sync-traces"
    args = data["ProgramArguments"]
    assert args[0].endswith(".venv/bin/rag-cognus")
    assert args[1:] == ["sync-traces"]
    assert data["WorkingDirectory"]


def test_plist_roda_uma_vez_por_dia_sem_run_at_load():
    data = _plist()
    assert data["RunAtLoad"] is False
    interval = data["StartCalendarInterval"]
    assert isinstance(interval, dict)
    assert set(interval) == {"Hour", "Minute"}
    assert data["StandardOutPath"].endswith(LOG_SUFFIX)
    assert data["StandardErrorPath"].endswith(LOG_SUFFIX)


def test_agendamento_sem_segredos_nem_env():
    assert "EnvironmentVariables" not in _plist()
    for path in (PLIST, README):
        text = path.read_text(encoding="utf-8")
        assert ".env" not in text, path
        for marker in ("TOKEN", "SECRET", "PASSWORD", "dapi"):
            assert marker not in text, (path, marker)


def test_readme_traz_launchagent_e_cron_equivalente():
    text = README.read_text(encoding="utf-8")
    assert "Sync diário de traces" in text
    assert "launchctl" in text
    cron = [ln for ln in text.splitlines() if ln.lstrip().startswith("0 3 * * *")]
    assert cron and ".venv/bin/rag-cognus sync-traces" in cron[0]


# ---------- CLI sync-traces (passo 6): códigos de saída sem rede ----------
import subprocess  # noqa: E402
import sys  # noqa: E402

import pytest  # noqa: E402

from rag_cognus import cli, config, trace_sync  # noqa: E402

FAKE_SYNC = object()


def _run_cli(monkeypatch, capsys, *, sync=None, sync_error=None, run=None):
    calls = []

    def fake_from_env():
        if sync_error is not None:
            raise sync_error
        return sync if sync is not None else FAKE_SYNC

    def fake_run_sync(settings, sync_settings, **kwargs):
        calls.append(sync_settings)
        if isinstance(run, BaseException):
            raise run
        return run

    monkeypatch.setattr(sys, "argv", ["rag-cognus", "sync-traces"])
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(config.SyncSettings, "from_env", staticmethod(fake_from_env))
    monkeypatch.setattr(trace_sync, "run_sync", fake_run_sync)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    out = capsys.readouterr()
    return exc.value.code, out.out, out.err, calls


def _report(**kw):
    base = dict(sent=3, skipped=1, failed=0, purged=0, pending_tombstones=0)
    base.update(kw)
    return trace_sync.SyncReport(**base)


def test_cli_sync_sucesso_sai_0_e_imprime_relatorio(monkeypatch, capsys):
    code, out, _, calls = _run_cli(monkeypatch, capsys, run=_report())
    assert code == 0
    assert "enviados 3" in out
    assert calls == [FAKE_SYNC]


def test_cli_sync_report_com_falha_sai_1(monkeypatch, capsys):
    code, out, _, _ = _run_cli(monkeypatch, capsys, run=_report(failed=2))
    assert code == 1
    assert "falhas 2" in out


def test_cli_sync_excecao_inesperada_sai_1_sem_traceback(monkeypatch, capsys):
    erro = RuntimeError("perfil cognus-sync não encontrado")
    code, out, err, _ = _run_cli(monkeypatch, capsys, run=erro)
    assert code == 1
    msg = out + err
    assert "RuntimeError" in msg and "perfil cognus-sync não encontrado" in msg
    assert "Traceback" not in msg
    assert "falhou" in msg.lower()


def test_cli_sync_config_faltando_sai_2_sem_run_sync(monkeypatch, capsys):
    erro = config.SyncConfigError(["MLFLOW_SYNC_TRACKING_URI", "MLFLOW_SYNC_EXPERIMENT_ID"])
    code, out, err, calls = _run_cli(monkeypatch, capsys, sync_error=erro, run=_report())
    assert code == 2
    assert calls == []
    assert "MLFLOW_SYNC_TRACKING_URI" in err and "MLFLOW_SYNC_EXPERIMENT_ID" in err
    assert out == ""


def test_cli_sync_schema_gold_sai_2(monkeypatch, capsys):
    erro = ValueError("MLFLOW_SYNC_UC_SCHEMA não pode ser 'gold': a Gold é somente leitura.")
    code, _, err, calls = _run_cli(monkeypatch, capsys, sync_error=erro, run=_report())
    assert code == 2
    assert calls == []
    assert "somente leitura" in err
    assert "invalid choice" not in err


def test_cli_nao_importa_trace_sync_no_topo():
    code = "import sys, rag_cognus.cli; print('rag_cognus.trace_sync' in sys.modules)"
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "False"
