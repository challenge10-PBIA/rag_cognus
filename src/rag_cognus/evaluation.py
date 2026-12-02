"""Avaliação no MLflow open source local: recuperação, citações e qualidade da resposta."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

import mlflow
from mlflow.entities import AssessmentSource, Feedback
from mlflow.genai.scorers import scorer

from rag_cognus.chain import RAG_NUM_PREDICT
from rag_cognus.config import Settings, ensure_local_tracking
from rag_cognus.judges import JUDGE_NUM_PREDICT, METRICS, as_dict, judge_response
from rag_cognus.llm import ollama_options
from rag_cognus.metrics import score_case

EVAL_TAG = "rag_cognus_eval"
ONLINE_TAG = "rag_cognus_online"


def configure_tracking(settings: Settings):
    mlflow.set_tracking_uri(ensure_local_tracking(settings.tracking_uri))
    if settings.experiment_id:  # spec 036 AC-1: o ID vence o nome
        mlflow.set_experiment(experiment_id=settings.experiment_id)
    else:
        mlflow.set_experiment(settings.experiment)
    # Spec 036 AC-2: chamadas LangChain/ChatOllama viram filhos do span ativo (tokens inclusos).
    mlflow.langchain.autolog(silent=True)


# Spec 047: o tracking (experimento + autolog) é configurado uma vez por URI, assim que o MLflow
# responder. Se ele não respondia na subida da API, a configuração roda em segundo plano quando a
# checagem de saúde em cache o vê de volta, sem segurar requisições.
_TRACKING_LOCK = threading.Lock()
_TRACKING_READY: set[str] = set()
_TRACKING_THREAD: threading.Thread | None = None


def _health(uri: str) -> bool:
    from rag_cognus.cli import mlflow_available  # checagem em cache (30 s)

    return mlflow_available(uri)


def mark_tracking_ready(settings: Settings) -> None:
    """A subida da API já configurou o tracking (MLflow no ar)."""
    with _TRACKING_LOCK:
        _TRACKING_READY.add(settings.tracking_uri)


def ensure_tracking(settings: Settings, *, available=None, configure=None) -> bool:
    """Tracking configurado? Se não e o MLflow voltou, configura em segundo plano (uma vez).

    Devolve `True` só quando já está configurado; nunca espera a configuração terminar.
    """
    global _TRACKING_THREAD
    uri = settings.tracking_uri
    if uri in _TRACKING_READY:
        return True
    if not (available or _health)(uri):
        return False
    configure = configure or configure_tracking
    with _TRACKING_LOCK:
        if uri in _TRACKING_READY or (_TRACKING_THREAD and _TRACKING_THREAD.is_alive()):
            return uri in _TRACKING_READY

        def run():
            try:
                configure(settings)
            except Exception as exc:  # MLflow caiu de novo: a próxima requisição tenta outra vez
                print(f"Aviso: tracking do MLflow ainda não configurado ({exc}).")
                return
            with _TRACKING_LOCK:
                _TRACKING_READY.add(uri)
            print(f"MLflow de volta em {uri}: tracking configurado (experimento e autolog).")

        _TRACKING_THREAD = threading.Thread(target=run, name="mlflow-tracking", daemon=True)
        _TRACKING_THREAD.start()
    return False


def wait_tracking(timeout: float | None = None) -> bool:
    """Espera a configuração em segundo plano terminar (testes). `True` se não há nada rodando."""
    thread = _TRACKING_THREAD
    if thread is not None:
        thread.join(timeout)
        return not thread.is_alive()
    return True


def reset_tracking_state() -> None:
    """Esquece o estado (testes)."""
    global _TRACKING_THREAD
    wait_tracking(5)
    with _TRACKING_LOCK:
        _TRACKING_READY.clear()
        _TRACKING_THREAD = None


def load_cases(path: str | Path) -> list[dict]:
    cases = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    if not cases:
        raise ValueError("Conjunto de avaliação vazio.")
    ids = set()
    for case in cases:
        if case["case_id"] in ids or not case["inputs"]["query"].strip():
            raise ValueError("Caso duplicado ou pergunta vazia.")
        ids.add(case["case_id"])
    return cases


HUMAN_VERIFIED = "human_verified"
# Gabarito que só vale depois da revisão humana (rascunho não é gabarito).
REVIEWED_ONLY = {"relevant_chunk_ids", "should_abstain"}
# Opções do LLM registradas como params do run (spec 010 AC-7).
OPTION_PARAMS = ("model", "temperature", "think", "seed", "top_p", "top_k")
OPTION_PARAMS += ("repeat_penalty", "presence_penalty", "num_predict", "num_ctx")


def _expectations(case: dict) -> dict:
    """Só expectativas não vazias e revisadas (spec 011 AC-5); `label_status` vira tag."""
    expected = case.get("expectations", {})
    reviewed = expected.get("label_status") == HUMAN_VERIFIED
    return {
        k: v
        for k, v in expected.items()
        if k != "label_status"
        and v not in (None, [], "", {})
        and (reviewed or k not in REVIEWED_ONLY)
    }


def _case_tags(case: dict, mode: str) -> dict:
    tags = {"case_id": case["case_id"]}
    if label := case.get("expectations", {}).get("label_status"):
        tags["label_status"] = str(label)
    if mode == "retrieval":  # no modo RAG o RagPipeline já marca flow=rag
        tags["flow"] = "retrieval"
    return tags


def _options_param(settings: Settings, role: str, num_predict: int) -> str:
    options = ollama_options(settings, role, num_predict=num_predict)
    return json.dumps({k: options.get(k) for k in OPTION_PARAMS})


def ui_judge_model_uri(settings: Settings) -> str:
    """URI dos juízes da UI do MLflow: provedor OpenAI apontado para o /v1 do Ollama."""
    return "openai:/" + settings.judge


def ui_judge_env(settings: Settings) -> dict[str, str]:
    """Ambiente do `mlflow server` para os juízes da UI usarem o Ollama local (spec 011/012)."""
    base = settings.ollama_url.rstrip("/").removesuffix("/v1").rstrip("/")
    return {
        "OPENAI_API_BASE": f"{base}/v1",
        "OPENAI_API_KEY": "ollama",  # o Ollama ignora, mas o provedor exige
        "MLFLOW_GENAI_JUDGE_DEFAULT_MODEL": ui_judge_model_uri(settings),
    }


def _build_scorers(settings: Settings, judge, generate: bool):
    @scorer
    def operational(outputs):
        return [
            Feedback(name="latency_seconds", value=float(outputs.get("latency_seconds", 0))),
            Feedback(name="error", value=float(bool(outputs.get("error")))),
        ]

    @scorer
    def retrieval_and_citations(outputs, expectations):
        if outputs.get("error"):
            return Feedback(name="citation_integrity", value=0.0, rationale=outputs["error"])
        # O dataset só traz referências revisadas (ver _expectations).
        case = {"expectations": (expectations or {}) | {"label_status": HUMAN_VERIFIED}}
        values = score_case(case, outputs, settings.top_k)
        return [Feedback(name=k, value=float(v)) for k, v in values.items()] or Feedback(
            name="retrieved_chunks", value=float(len(outputs.get("retrieved_chunk_ids", [])))
        )

    scorers = [operational, retrieval_and_citations]
    if generate and judge is not None:
        source = AssessmentSource(source_type="LLM_JUDGE", source_id=settings.judge)

        @scorer
        def response_quality(inputs, outputs, expectations):
            if outputs.get("error"):
                return Feedback(name="quality_score", error=outputs["error"])
            facts = (expectations or {}).get("expected_facts")
            judgment = judge_response(judge, inputs["query"], outputs, facts)
            feedback = [
                Feedback(
                    name=name,
                    value=getattr(judgment, name).score,
                    rationale=getattr(judgment, name).reason,
                    source=source,
                )
                for name in METRICS
            ]
            overall = as_dict(judgment)["quality_score"]
            return feedback + [Feedback(name="quality_score", value=overall, source=source)]

        scorers.append(response_quality)
    return scorers


def evaluate(
    cases: list[dict],
    retriever,
    settings: Settings,
    pipeline=None,
    judge=None,
    output_dir: str | Path = "outputs",
    run_name: str | None = None,
    tags: dict | None = None,
) -> dict:
    """Roda os casos, registra traces + notas por pergunta e médias no run do MLflow."""
    if not cases:
        raise ValueError("Conjunto de avaliação vazio.")
    configure_tracking(settings)
    known = {d.metadata["chunk_id"] for d in retriever.documents}
    for c in cases:
        e = c.get("expectations", {})
        if (
            e.get("label_status") == "human_verified"
            and set(e.get("relevant_chunk_ids", [])) - known
        ):
            raise ValueError("Referências humanas ausentes deste snapshot Gold; revisar dataset.")

    # Sem @mlflow.trace: o span raiz é o do RagPipeline (ou o retrieve_gold), com inputs
    # {query, niche}; o case_id vai como tag pelo dataset (spec 011 AC-4).
    def predict(query: str, niche: str | None = None) -> dict:
        start = time.perf_counter()
        try:
            if pipeline:
                output = pipeline.predict(query, niche)
            else:
                docs = retriever.retrieve(query, niche)
                output = {
                    "retrieved_chunk_ids": [d.id for d in docs],
                    "retrieved_context": [
                        {"chunk_id": d.id, "text": d.page_content, "metadata": d.metadata}
                        for d in docs
                    ],
                }
        except Exception as exc:  # erro vira métrica, não interrompe a avaliação
            output = {"error": f"{type(exc).__name__}: {exc}"}
            if mlflow.get_current_active_span() is not None:  # span criado pelo harness
                mlflow.update_current_trace(state="ERROR", tags={"error": "true"})
        output["latency_seconds"] = time.perf_counter() - start
        return output

    mode = "rag" if pipeline else "retrieval"
    judged = bool(pipeline and judge)
    data = [
        {"inputs": c["inputs"], "expectations": _expectations(c), "tags": _case_tags(c, mode)}
        for c in cases
    ]
    # Ollama local atende uma requisição por vez; paralelismo só distorce a latência.
    os.environ.setdefault("MLFLOW_GENAI_EVAL_MAX_WORKERS", "1")
    with mlflow.start_run(
        run_name=run_name or f"{mode}-{settings.backend}-k{settings.top_k}"
    ) as run:
        mlflow.set_tags({EVAL_TAG: "true", "mode": mode, "judged": str(judged).lower()})
        if tags:
            mlflow.set_tags(tags)
        mlflow.log_params(
            {
                "backend": settings.backend,
                "top_k": settings.top_k,
                "chat_model": settings.chat_model if pipeline else "not_used",
                "judge_model": settings.judge if judged else "not_used",
                "gold_view": settings.gold_view,
                "gold_chunk_count": len(known),
                "gold_fingerprint": gold_fingerprint(retriever),
                "cases": len(cases),
                "generator_options": (
                    _options_param(settings, "generator", RAG_NUM_PREDICT)
                    if pipeline
                    else "not_used"
                ),
                "judge_options": (
                    _options_param(settings, "judge", JUDGE_NUM_PREDICT) if judged else "not_used"
                ),
                "judge_is_generator": str(settings.judge == settings.chat_model).lower(),
            }
        )
        mlflow.log_metric("index_build_seconds", retriever.build_seconds)
        result = mlflow.genai.evaluate(
            data=data, predict_fn=predict, scorers=_build_scorers(settings, judge, bool(pipeline))
        )
        metrics = {k: float(v) for k, v in result.metrics.items()}
        expectation_keys = {k for row in data for k in row["expectations"]}
        rows = _per_case_rows(result.result_df, expectation_keys)
        mlflow.log_table(rows, "per_case.json")
        summary = {"run_id": run.info.run_id, "mode": mode, "judged": judged, "metrics": metrics}
        folder = Path(output_dir)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{run.info.run_id}.json").write_text(
            json.dumps({"summary": summary, "results": rows}, ensure_ascii=False, indent=2)
        )
    return summary | {"rows": rows}


def gold_fingerprint(retriever) -> str:
    payload = json.dumps(sorted((d.id, d.page_content) for d in retriever.documents))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _per_case_rows(df, skip: set[str]) -> dict:
    """Tabela por pergunta (colunas -> listas) para mlflow.log_table e o app."""
    names = sorted(
        {str(c).removesuffix("/value") for c in df.columns if str(c).endswith("/value")} - skip
    )
    table = {"case_id": [], "query": [], "response": []}
    table.update({n: [] for n in names})
    for _, row in df.iterrows():
        request, response = _as_dict(row.get("request")), _as_dict(row.get("response"))
        tags = _as_dict(row.get("tags"))
        table["case_id"].append(tags.get("case_id") or request.get("case_id", ""))
        table["query"].append(request.get("query", ""))
        table["response"].append(response.get("response") or response.get("error") or "")
        for n in names:
            value = row.get(f"{n}/value")
            table[n].append(None if value is None or value != value else value)
    return table


def _as_dict(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


# ---------- avaliação online de cada /v1/ask (spec 004) ----------
def score_online(
    judge, query: str, output: dict, *, niche: str | None, latency_seconds: float, k: int = 5
) -> dict:
    """Notas do juiz + métricas determinísticas com os mesmos nomes do lote."""
    judgment = judge_response(judge, query, output)
    case = {"expectations": {"expected_niche": niche}} if niche else {}
    extra = score_case(case, output, k)
    metrics = as_dict(judgment) | {
        "niche_metadata_precision_proxy": extra.get("niche_metadata_precision_proxy"),
        "citation_integrity": extra.get("citation_integrity", 0.0),
        "latency_seconds": float(latency_seconds),
    }
    judges = [
        {
            "name": name,
            "label": label,
            "score": getattr(judgment, name).score,
            "reason": getattr(judgment, name).reason,
        }
        for name, label in METRICS.items()
    ]
    return {"metrics": metrics, "judges": judges}


def online_run_payload(
    settings: Settings,
    ask_id: str,
    output: dict,
    scored: dict,
    niche: str | None,
    trace_id: str | None,
) -> dict:
    """O que o logger online registra: um run por ask no experimento online."""
    return {
        "experiment": settings.online_experiment,
        "run_name": f"ask-{ask_id}",
        "tags": {
            ONLINE_TAG: "true",
            "ask_id": ask_id,
            "abstained": str(bool(output.get("abstained"))).lower(),
        },
        "params": {
            "chat_model": settings.chat_model,
            "judge_model": settings.judge,
            "backend": settings.backend,
            "top_k": str(settings.top_k),
            "niche": niche or "none",
            "gold_view": settings.gold_view,
        },
        "metrics": {k: float(v) for k, v in scored["metrics"].items() if v is not None},
        "judges": scored["judges"],
        "judge_model": settings.judge,
        "trace_id": trace_id,
    }


def log_online_evaluation(settings: Settings, payload: dict) -> str:
    """Grava o run online no MLflow local e as notas do juiz como assessments do trace."""
    from mlflow import MlflowClient
    from mlflow.entities import Metric, Param

    uri = ensure_local_tracking(settings.tracking_uri)
    client = MlflowClient(tracking_uri=uri)
    # Garante o experimento na hora de logar: o MLflow pode ter subido depois da API.
    experiment = client.get_experiment_by_name(payload["experiment"])
    experiment_id = (
        experiment.experiment_id if experiment else client.create_experiment(payload["experiment"])
    )
    tags = dict(payload["tags"])
    if payload.get("trace_id"):
        tags["trace_id"] = payload["trace_id"]
    run = client.create_run(experiment_id, run_name=payload["run_name"], tags=tags)
    run_id = run.info.run_id
    try:
        now = int(time.time() * 1000)
        client.log_batch(
            run_id,
            metrics=[Metric(k, v, now, 0) for k, v in payload["metrics"].items()],
            params=[Param(k, str(v)) for k, v in payload["params"].items()],
        )
        trace_id = payload.get("trace_id")
        if trace_id:
            if mlflow.get_tracking_uri() != uri:
                mlflow.set_tracking_uri(uri)
            mlflow.flush_trace_async_logging()
            source = AssessmentSource(source_type="LLM_JUDGE", source_id=payload["judge_model"])
            for item in payload["judges"]:
                mlflow.log_feedback(
                    trace_id=trace_id,
                    name=item["name"],
                    value=item["score"],
                    rationale=item["reason"],
                    source=source,
                )
            client.link_traces_to_run([trace_id], run_id)
        client.set_terminated(run_id)
    except Exception:
        client.set_terminated(run_id, status="FAILED")
        raise
    return run_id


# ---------- avaliação incremental (spec 041 §5) ----------
INCREMENTAL_TAG = "rag_cognus_incremental"
BASELINE_TAG = "baseline_fingerprint"
_ROW_COLUMNS = {"case_id", "query", "response"}


def _fingerprint(config: dict) -> str:
    payload = json.dumps(config, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _prompts_sha(*, generate: bool, judged: bool) -> str:
    from rag_cognus import chain, judges

    parts = [chain.SYSTEM if generate else "", judges.SYSTEM if judged else ""]
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def config_fingerprint(settings: Settings, retriever, *, mode: str, judged: bool):
    """Impressão digital do que muda o resultado: modelos, busca, prompts e snapshot da Gold."""
    generate = mode == "rag"
    config = {
        "mode": mode,
        "judged": judged,
        "backend": settings.backend,
        "top_k": settings.top_k,
        "embed_model": settings.embed_model if settings.backend != "bm25" else None,
        "dense_min_score": settings.dense_min_score if settings.backend != "bm25" else None,
        "chat_model": settings.chat_model if generate else None,
        "generator_options": (
            _options_param(settings, "generator", RAG_NUM_PREDICT) if generate else None
        ),
        "judge_model": settings.judge if judged else None,
        "judge_options": (_options_param(settings, "judge", JUDGE_NUM_PREDICT) if judged else None),
        "prompts_sha256": _prompts_sha(generate=generate, judged=judged),
        "gold_fingerprint": gold_fingerprint(retriever),
    }
    return _fingerprint(config), config


def online_fingerprint(settings: Settings):
    """Impressão digital dos asks online (sem o snapshot: a API não o recalcula por ask)."""
    config = {
        "mode": "online",
        "backend": settings.backend,
        "top_k": settings.top_k,
        "embed_model": settings.embed_model if settings.backend != "bm25" else None,
        "chat_model": settings.chat_model,
        "judge_model": settings.judge,
        "prompts_sha256": _prompts_sha(generate=True, judged=True),
    }
    return _fingerprint(config), config


def dataset_digest(cases: list[dict]) -> str:
    """Versão do dataset pelo conteúdo (o digest do MLflow muda a cada merge)."""
    items = sorted(
        (c["case_id"], json.dumps([c["inputs"], c.get("expectations") or {}], sort_keys=True))
        for c in cases
    )
    return hashlib.sha256(json.dumps(items).encode()).hexdigest()[:16]


def _experiment_id(client, name: str) -> str:
    experiment = client.get_experiment_by_name(name)
    return experiment.experiment_id if experiment else client.create_experiment(name)


def _eval_experiment_id(settings: Settings, client) -> str:
    return settings.experiment_id or _experiment_id(client, settings.experiment)


def publish_dataset(settings: Settings, name: str, cases: list[dict], experiment: str):
    """Espelha os casos num dataset de avaliação do MLflow (upsert por inputs)."""
    from mlflow import MlflowClient
    from mlflow.exceptions import MlflowException
    from mlflow.genai import datasets

    uri = ensure_local_tracking(settings.tracking_uri)
    if mlflow.get_tracking_uri() != uri:
        mlflow.set_tracking_uri(uri)
    experiment_id = _experiment_id(MlflowClient(tracking_uri=uri), experiment)
    try:
        dataset = datasets.get_dataset(name=name)
    except MlflowException:
        dataset = datasets.create_dataset(name=name, experiment_id=experiment_id)
    if experiment_id not in (dataset.experiment_ids or []):
        datasets.add_dataset_to_experiments(dataset.dataset_id, [experiment_id])
    records = [
        {
            "inputs": c["inputs"],
            "expectations": _expectations(c),
            "tags": {k: str(v) for k, v in _case_tags(c, "dataset").items() if k != "flow"},
        }
        for c in cases
    ]
    if records:
        dataset.merge_records(records)
    return dataset.dataset_id


def _number(value):
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, int | float):
        return None if value != value else float(value)
    if isinstance(value, str) and value.lower() in {"yes", "no"}:
        return 1.0 if value.lower() == "yes" else 0.0
    return None


def per_case_metrics(rows: dict) -> dict[str, dict]:
    """Tabela por pergunta (colunas -> listas) → {case_id: {métrica: número}}."""
    names = [n for n in rows if n not in _ROW_COLUMNS]
    out = {}
    for i, case_id in enumerate(rows.get("case_id", [])):
        values = {n: _number(rows[n][i]) for n in names}
        out[case_id] = {k: v for k, v in values.items() if v is not None}
    return out


def _means(results: dict[str, dict]) -> dict[str, float]:
    totals: dict[str, list[float]] = {}
    for metrics in results.values():
        for name, value in metrics.items():
            totals.setdefault(name, []).append(float(value))
    return {name: sum(v) / len(v) for name, v in sorted(totals.items())}


def compare_fingerprints(ml, dataset: str, current: str, against: str) -> dict:
    """Médias por métrica só nos casos avaliados pelas duas impressões digitais."""
    a, b = ml.results(current, dataset), ml.results(against, dataset)
    common = sorted(set(a) & set(b))
    mean_a = _means({c: a[c] for c in common})
    mean_b = _means({c: b[c] for c in common})
    metrics = {
        name: {
            "current": mean_a[name],
            "against": mean_b[name],
            "delta": mean_a[name] - mean_b[name],
        }
        for name in mean_a
        if name in mean_b
    }
    return {"current": current, "against": against, "common": len(common), "metrics": metrics}


def baseline_fingerprint(settings: Settings) -> str | None:
    from mlflow import MlflowClient

    client = MlflowClient(tracking_uri=ensure_local_tracking(settings.tracking_uri))
    experiment = client.get_experiment(_eval_experiment_id(settings, client))
    return experiment.tags.get(BASELINE_TAG)


def promote_baseline(settings: Settings, fingerprint: str) -> None:
    from mlflow import MlflowClient

    client = MlflowClient(tracking_uri=ensure_local_tracking(settings.tracking_uri))
    client.set_experiment_tag(_eval_experiment_id(settings, client), BASELINE_TAG, fingerprint)


def evaluate_incremental(
    cases: list[dict],
    dataset: str,
    retriever,
    settings: Settings,
    ml,
    pipeline=None,
    judge=None,
    evaluate_fn=evaluate,
) -> dict:
    """Avalia só os casos sem resultado para a configuração atual e loga o acumulado.

    O run traz `cumulative/<métrica>` (todos os casos desta impressão digital), `cases_new`,
    `cases_total` e, com linha de base, `delta/<métrica>` nos casos em comum.
    """
    from mlflow import MlflowClient
    from mlflow.entities import Metric

    if not cases:
        raise ValueError("Conjunto de avaliação vazio.")
    configure_tracking(settings)
    mode = "rag" if pipeline else "retrieval"
    judged = bool(pipeline and judge)
    fingerprint, config = config_fingerprint(settings, retriever, mode=mode, judged=judged)
    ml.register_fingerprint(fingerprint, config)
    done = ml.results(fingerprint, dataset)
    todo = [c for c in cases if c["case_id"] not in done]
    baseline = baseline_fingerprint(settings)
    tags = {
        INCREMENTAL_TAG: "true",
        "dataset": dataset,
        "config_fingerprint": fingerprint,
        "dataset_digest": dataset_digest(cases),
    }
    if baseline:
        tags[BASELINE_TAG] = baseline
    run_name = f"incr-{dataset}-{fingerprint[:8]}"
    if todo:
        summary = evaluate_fn(
            todo, retriever, settings, pipeline=pipeline, judge=judge, run_name=run_name, tags=tags
        )
        run_id = summary["run_id"]
        ml.save_results(fingerprint, dataset, run_id, per_case_metrics(summary["rows"]))
    else:
        with mlflow.start_run(run_name=run_name) as run:
            mlflow.set_tags(tags | {EVAL_TAG: "true", "mode": mode})
        run_id = run.info.run_id
    ids = {c["case_id"] for c in cases}
    current = {cid: m for cid, m in ml.results(fingerprint, dataset).items() if cid in ids}
    cumulative = _means(current)
    delta = {}
    if baseline and baseline != fingerprint:
        table = compare_fingerprints(ml, dataset, fingerprint, baseline)
        delta = {name: row["delta"] for name, row in table["metrics"].items()}
    now = int(time.time() * 1000)
    values = {"cases_new": float(len(todo)), "cases_total": float(len(current))}
    values |= {f"cumulative/{k}": v for k, v in cumulative.items()}
    values |= {f"delta/{k}": v for k, v in delta.items()}
    client = MlflowClient(tracking_uri=ensure_local_tracking(settings.tracking_uri))
    client.log_batch(run_id, metrics=[Metric(k, v, now, 0) for k, v in values.items()])
    return {
        "run_id": run_id,
        "dataset": dataset,
        "config_fingerprint": fingerprint,
        "baseline_fingerprint": baseline,
        "dataset_digest": tags["dataset_digest"],
        "cases_new": len(todo),
        "cases_total": len(current),
        "cumulative": cumulative,
        "delta": delta,
    }
