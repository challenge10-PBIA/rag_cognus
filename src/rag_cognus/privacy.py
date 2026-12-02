"""LGPD (spec 043): baixar os dados, apagar os dados e excluir a conta, sem deixar cópias.

A purga do MLflow e da base legada fica nos ganchos `services.purge_ml` e
`services.purge_legacy` (implementados no `ml_store`/`db_migrate`); aqui só se orquestra.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from rag_cognus import gamification


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def export(services, user: dict, modes: list[str]) -> dict:
    """AC-1: tudo o que é do usuário, sem hashes, tokens ou dados de outros."""
    store = services.store
    mine = store.for_user(user["id"])
    sessions = [
        result
        | {
            "audio": f"{result['session_id']}.wav"
            if mine.audio_path(result["session_id"])
            else None
        }
        for result in mine.sessions()
    ]
    records = mine.records()
    return {
        "exported_at": _now(),
        "user": {k: user[k] for k in ("id", "name", "email", "created_at")},
        "profile": mine.profile(),
        "sessions": sessions,
        "habits": mine.habits(),
        "gamification": gamification.summary(records, datetime.now(UTC).date(), modes),
        "evaluations": [mine.evaluation(ask_id) for ask_id in store.evaluation_ids(user["id"])],
        "asks": store.user_asks(user["id"]),
        # Spec 044 AC-14: descongelamentos (gastos de foguinhos) e baús abertos.
        "streak": {"unfreezes": mine.unfreezes(), "chests": mine.chests_opened()},
    }


def delete(services, user_id: str, *, account: bool) -> dict:
    """AC-2/AC-3: apaga dados (e a conta, se `account`), purga cópias e registra auditoria."""
    store = services.store
    deleted = {"asks": 0, "mlflow_traces": 0, "mlflow_records": 0}
    deleted |= services.purge_ml(user_id) or {}  # antes: precisa ler ml.ask_log do usuário
    deleted |= services.purge_legacy(user_id) or {}
    deleted |= store.delete_user_data(user_id)
    if account:
        store.delete_user(user_id)
    deleted_at = _now()
    user_hash = hashlib.sha256(user_id.encode()).hexdigest()
    store.log_deletion(user_hash, "account" if account else "data", deleted_at, deleted)
    return {"deleted": deleted, "deleted_at": deleted_at, "account": account}
