"""Spec 041 §4–5: dados de IA no schema `ml` (casos de avaliação, asks julgados, resultados).

Transcrições de sessões NÃO entram (decisão do usuário). O Postgres é a fonte dos casos; os
datasets de avaliação do MLflow são o espelho publicado (merge_records, upsert por inputs).
"""

from __future__ import annotations

import json

from rag_cognus import db
from rag_cognus.auth import PENDING_OWNER

ONLINE_DATASET = "cognus-online-asks"
# Arquivo em data/evaluation -> (dataset, origem)
FILE_DATASETS = {
    "questions.jsonl": ("cognus-golden", "golden"),
    "pitch_cases.jsonl": ("cognus-pitch", "pitch"),
}
HUMAN_VERIFIED = "human_verified"


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def dataset_for_file(path) -> tuple[str, str]:
    from pathlib import Path

    name = Path(path).name
    return FILE_DATASETS.get(name, (f"cognus-{Path(path).stem}", "file"))


def online_case(ask_id: str, query: str, niche: str | None) -> dict:
    """Caso `online_ask` em rascunho: sem gabarito até a revisão humana."""
    expectations = {"label_status": "draft"}
    if niche:
        expectations["expected_niche"] = niche
    return {
        "case_id": f"ask-{ask_id}",
        "inputs": {"query": query, "niche": niche},
        "expectations": expectations,
        "tags": {"source": "online_ask", "ask_id": ask_id},
    }


class MlStore:
    def __init__(self, url: str):
        with db.connect(url, autocommit=True) as conn:
            db.migrate(conn, components=("ml",))
        self._pool = db.open_pool(url, max_size=2)

    def close(self) -> None:
        self._pool.close()

    def _query(self, sql: str, params=()) -> list[tuple]:
        with self._pool.connection() as conn:
            cursor = conn.execute(sql, params)
            return cursor.fetchall() if cursor.description else []

    @staticmethod
    def _json(value):
        from psycopg.types.json import Json

        return Json(value, dumps=lambda v: json.dumps(v, ensure_ascii=False))

    # ---------- casos ----------
    def upsert_cases(self, dataset: str, source: str, cases: list[dict]) -> list[dict]:
        """Grava os casos; devolve só os novos ou alterados (para publicar no MLflow)."""
        existing = {
            cid: (inputs, expectations)
            for cid, inputs, expectations in self._query(
                "SELECT case_id, inputs, expectations FROM ml.eval_cases WHERE case_id = ANY(%s)",
                ([c["case_id"] for c in cases],),
            )
        }
        changed = []
        for case in cases:
            expectations = case.get("expectations") or {}
            old = existing.get(case["case_id"])
            if old and _canonical(old) == _canonical((case["inputs"], expectations)):
                continue
            self._query(
                "INSERT INTO ml.eval_cases (case_id, dataset, source, inputs, expectations, "
                "label_status, tags) VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (case_id) DO UPDATE SET dataset = excluded.dataset, "
                "inputs = excluded.inputs, expectations = excluded.expectations, "
                "label_status = excluded.label_status, tags = excluded.tags, updated_at = now()",
                (
                    case["case_id"],
                    dataset,
                    source,
                    self._json(case["inputs"]),
                    self._json(expectations),
                    expectations.get("label_status") or "draft",
                    self._json(case.get("tags") or {}),
                ),
            )
            changed.append(case)
        return changed

    def cases(self, dataset: str) -> list[dict]:
        rows = self._query(
            "SELECT case_id, inputs, expectations, tags FROM ml.eval_cases "
            "WHERE dataset = %s ORDER BY case_id",
            (dataset,),
        )
        return [
            {"case_id": cid, "inputs": inputs, "expectations": expectations, "tags": tags}
            for cid, inputs, expectations, tags in rows
        ]

    def review_case(self, case_id: str, expectations: dict) -> dict:
        """Revisão humana: o caso passa a ter gabarito (`label_status = human_verified`)."""
        expectations = expectations | {"label_status": HUMAN_VERIFIED}
        rows = self._query(
            "UPDATE ml.eval_cases SET expectations = %s, label_status = %s, updated_at = now() "
            "WHERE case_id = %s RETURNING case_id, inputs, expectations, tags",
            (self._json(expectations), HUMAN_VERIFIED, case_id),
        )
        if not rows:
            raise KeyError(f"Caso {case_id} não existe.")
        cid, inputs, saved, tags = rows[0]
        return {"case_id": cid, "inputs": inputs, "expectations": saved, "tags": tags}

    # ---------- asks julgados ----------
    def record_ask(
        self,
        ask_id: str,
        *,
        created_at: str,
        query: str,
        niche: str | None,
        output: dict,
        metrics: dict | None,
        judges: list | None,
        config_fingerprint: str | None = None,
        trace_id: str | None = None,
        run_id: str | None = None,
        user_id: str = PENDING_OWNER,
    ) -> None:
        self._query(
            "INSERT INTO ml.ask_log (ask_id, created_at, query, niche, retrieved_chunk_ids, "
            "answer, abstained, config_fingerprint, trace_id, run_id, metrics, judges, user_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (ask_id) DO UPDATE SET retrieved_chunk_ids = excluded.retrieved_chunk_ids, "
            "answer = excluded.answer, abstained = excluded.abstained, "
            "config_fingerprint = excluded.config_fingerprint, trace_id = excluded.trace_id, "
            "run_id = excluded.run_id, metrics = excluded.metrics, judges = excluded.judges",
            (
                ask_id,
                created_at,
                query,
                niche,
                list(output.get("retrieved_chunk_ids") or []),
                output.get("response"),
                output.get("abstained"),
                config_fingerprint,
                trace_id,
                run_id,
                None if metrics is None else self._json(metrics),
                None if judges is None else self._json(judges),
                user_id,
            ),
        )

    def set_case_owner(self, case_id: str, user_id: str) -> None:
        """Spec 042: o caso online_ask tem o dono do ask (casos golden/arquivo não têm)."""
        self._query("UPDATE ml.eval_cases SET user_id = %s WHERE case_id = %s", (user_id, case_id))

    def ask(self, ask_id: str) -> dict | None:
        rows = self._query(
            "SELECT ask_id, created_at, query, niche, retrieved_chunk_ids, answer, abstained, "
            "config_fingerprint, trace_id, run_id, metrics, judges FROM ml.ask_log "
            "WHERE ask_id = %s",
            (ask_id,),
        )
        keys = ("ask_id", "created_at", "query", "niche", "retrieved_chunk_ids", "answer")
        keys += ("abstained", "config_fingerprint", "trace_id", "run_id", "metrics", "judges")
        return dict(zip(keys, rows[0], strict=True)) if rows else None

    # ---------- resultados por impressão digital ----------
    def register_fingerprint(self, fingerprint: str, config: dict) -> None:
        self._query(
            "INSERT INTO ml.eval_fingerprints (config_fingerprint, config) VALUES (%s, %s) "
            "ON CONFLICT (config_fingerprint) DO NOTHING",
            (fingerprint, self._json(config)),
        )

    def results(self, fingerprint: str, dataset: str) -> dict[str, dict]:
        rows = self._query(
            "SELECT case_id, metrics FROM ml.eval_results "
            "WHERE config_fingerprint = %s AND dataset = %s ORDER BY case_id",
            (fingerprint, dataset),
        )
        return dict(rows)

    def save_results(
        self, fingerprint: str, dataset: str, run_id: str, metrics_by_case: dict[str, dict]
    ) -> None:
        for case_id, metrics in metrics_by_case.items():
            self._query(
                "INSERT INTO ml.eval_results (case_id, config_fingerprint, dataset, run_id, "
                "metrics) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (case_id, config_fingerprint) "
                "DO UPDATE SET run_id = excluded.run_id, metrics = excluded.metrics, "
                "dataset = excluded.dataset, created_at = now()",
                (case_id, fingerprint, dataset, run_id, self._json(metrics)),
            )

    def latest_fingerprint(self, dataset: str) -> str | None:
        rows = self._query(
            "SELECT config_fingerprint FROM ml.eval_results WHERE dataset = %s "
            "GROUP BY config_fingerprint ORDER BY max(created_at) DESC LIMIT 1",
            (dataset,),
        )
        return rows[0][0] if rows else None

    def fingerprints(self, dataset: str) -> list[dict]:
        rows = self._query(
            "SELECT r.config_fingerprint, count(*), max(r.created_at), (SELECT f.config "
            "FROM ml.eval_fingerprints f WHERE f.config_fingerprint = r.config_fingerprint) "
            "FROM ml.eval_results r WHERE r.dataset = %s GROUP BY r.config_fingerprint "
            "ORDER BY max(r.created_at) DESC",
            (dataset,),
        )
        return [
            {"config_fingerprint": fp, "cases": n, "last": str(last), "config": config}
            for fp, n, last, config in rows
        ]


def record_online_ask(
    settings,
    ask_id: str,
    *,
    created_at: str,
    query: str,
    niche: str | None,
    output: dict,
    scored: dict | None,
    trace_id: str | None = None,
    run_id: str | None = None,
    ml: MlStore | None = None,
    user_id: str = PENDING_OWNER,
) -> dict:
    """Ask julgado → `ml.ask_log` + caso `online_ask` + dataset do MLflow. Idempotente por ask_id.

    Para a integração na API (spec 041 passo 6). Falha no MLflow não desfaz o Postgres:
    `mlflow_error` traz o motivo; `evaluate --incremental --dataset cognus-online-asks`
    publica de novo todos os casos do Postgres.
    """
    from rag_cognus.evaluation import online_fingerprint, publish_dataset

    own = ml is None
    ml = ml or MlStore(settings.database_url)
    try:
        fingerprint, config = online_fingerprint(settings)
        ml.register_fingerprint(fingerprint, config)
        ml.record_ask(
            ask_id,
            created_at=created_at,
            query=query,
            niche=niche,
            output=output,
            metrics=(scored or {}).get("metrics"),
            judges=(scored or {}).get("judges"),
            config_fingerprint=fingerprint,
            trace_id=trace_id,
            run_id=run_id,
            user_id=user_id,
        )
        case = online_case(ask_id, query, niche)
        changed = ml.upsert_cases(ONLINE_DATASET, "online_ask", [case])
        ml.set_case_owner(case["case_id"], user_id)
    finally:
        if own:
            ml.close()
    result = {"case_id": case["case_id"], "mlflow_dataset": ONLINE_DATASET, "mlflow_error": None}
    if changed:
        try:
            publish_dataset(settings, ONLINE_DATASET, changed, settings.online_experiment)
        except Exception as exc:  # o caso fica no Postgres; publica de novo depois
            result["mlflow_error"] = f"{type(exc).__name__}: {exc}"
    return result


def purge_user(settings, user_id: str, **kwargs) -> dict:
    """Spec 043 AC-4: ver `rag_cognus.privacy_purge.purge_user`."""
    from rag_cognus import privacy_purge

    return privacy_purge.purge_user(settings, user_id, **kwargs)


def retry_purge_queue(settings, **kwargs) -> dict:
    """Spec 043 AC-4: ver `rag_cognus.privacy_purge.retry_purge_queue` (chamar no start)."""
    from rag_cognus import privacy_purge

    return privacy_purge.retry_purge_queue(settings, **kwargs)
