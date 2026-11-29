"""Spec 041 §5: copiar o histórico do MLflow em SQLite para o backend store no Postgres.

Só cópia: lê uma cópia temporária de cada `mlflow.db` (o original nunca é aberto para escrita)
e insere linha a linha no Postgres com `ON CONFLICT DO NOTHING` (re-executável). Os artefatos
não mudam de lugar: as linhas guardam o mesmo `artifact_location`/`mlflow.artifactLocation`.

A primeira fonte mantém os nomes dos experimentos; as seguintes (ex. o `./mlflow.db` antigo)
entram com o prefixo `legado-<arquivo>/` para não misturar com os experimentos atuais.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
from pathlib import Path

# Estado de execução do servidor, não histórico.
SKIP_TABLES = {"alembic_version", "jobs", "job_locks", "scheduler_leases"}
SKIP_TABLES |= {"sql_trace_rollup_rebuild_queue"}
BATCH = 500


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _readonly_copy(path: Path, folder: Path) -> Path:
    target = folder / f"{len(list(folder.iterdir()))}-{path.name}"
    source = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    return target


def _inventory(path: Path) -> dict[str, int]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        counts = {n: conn.execute(f'SELECT count(*) FROM "{n}"').fetchone()[0] for n in names}
    finally:
        conn.close()
    return {n: c for n, c in sorted(counts.items()) if c and n not in SKIP_TABLES}


def _target_engine(uri: str):
    """Inicializa o schema do MLflow no Postgres (igual ao `mlflow server` no 1º start)."""
    from mlflow.store.tracking.sqlalchemy_store import SqlAlchemyStore

    store = SqlAlchemyStore(uri, "mlflow-artifacts:/")
    return store.engine


def _alembic_version(conn) -> str | None:
    try:
        return conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    except sqlite3.Error:
        return None


def copy_history(sources: list[Path], target_uri: str, *, dry_run: bool = False) -> dict:
    """Copia cada fonte; devolve o relatório por fonte e por tabela, mais a conferência."""
    import sqlalchemy as sa
    from sqlalchemy.dialects.postgresql import insert

    report = {"target": target_uri.split("@")[-1], "dry_run": dry_run, "sources": []}
    existing = [p for p in sources if p.is_file()]
    for missing in [p for p in sources if not p.is_file()]:
        report["sources"].append({"path": str(missing), "skipped": "arquivo não existe"})
    if dry_run:
        for path in existing:
            report["sources"].append({"path": str(path), "inventory": _inventory(path)})
        report["ok"] = True
        return report

    engine = _target_engine(target_uri)
    meta = sa.MetaData()
    meta.reflect(engine)
    with engine.connect() as conn:
        head = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar()
    tmp = Path(tempfile.mkdtemp(prefix="cognus-mlflow-copy-"))
    try:
        for n, path in enumerate(existing):
            before = _digest(path)
            copy = _readonly_copy(path, tmp)
            src = sqlite3.connect(copy)
            version = _alembic_version(src)
            if version != head:
                src.close()
                from mlflow.store.db.utils import _upgrade_db

                _upgrade_db(sa.create_engine(f"sqlite:///{copy}"))  # só na cópia temporária
                src = sqlite3.connect(copy)
            prefix = "" if n == 0 else f"legado-{path.resolve().parent.name}/"
            entry = {"path": str(path), "prefix": prefix, "schema": version, "tables": {}}
            entry["truncated"] = {}
            with engine.begin() as dst:
                mapping = _map_experiments(src, dst, prefix, sa)
                entry["experiments"] = mapping
                for table in meta.sorted_tables:
                    if table.name in SKIP_TABLES or table.name == "experiments":
                        continue  # experimentos já entraram em _map_experiments
                    try:
                        cursor = src.execute(f'SELECT * FROM "{table.name}"')
                    except sqlite3.OperationalError:
                        continue  # tabela que a fonte não tem
                    names = [d[0] for d in cursor.description]
                    rows = [dict(zip(names, r, strict=True)) for r in cursor.fetchall()]
                    if not rows:
                        continue
                    rows = [_convert(table, r, mapping, entry["truncated"]) for r in rows]
                    count = sa.select(sa.func.count()).select_from(table)
                    before_rows = dst.execute(count).scalar()
                    for start in range(0, len(rows), BATCH):
                        batch = rows[start : start + BATCH]
                        dst.execute(insert(table).values(batch).on_conflict_do_nothing())
                    inserted = dst.execute(count).scalar() - before_rows
                    entry["tables"][table.name] = {"source": len(rows), "inserted": inserted}
                _reset_sequences(dst, meta, sa)
            src.close()
            entry["source_unchanged"] = _digest(path) == before
            entry["copy"] = copy
            report["sources"].append(entry)
        # Conferência na cópia temporária: o cliente do MLflow nunca abre o original.
        report["check"] = _check(report, target_uri)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    for entry in report["sources"]:
        entry.pop("copy", None)
    report["ok"] = all(s.get("source_unchanged", True) for s in report["sources"]) and all(
        c["ok"] for c in report["check"]
    )
    return report


def _map_experiments(src, dst, prefix: str, sa) -> dict:
    """Experimento da fonte -> id no destino, pelo nome (com prefixo nas fontes legadas)."""
    mapping = {}
    rows = src.execute(
        "SELECT experiment_id, name, artifact_location, lifecycle_stage, creation_time, "
        "last_update_time FROM experiments ORDER BY experiment_id"
    ).fetchall()
    for exp_id, name, location, stage, created, updated in rows:
        target_name = f"{prefix}{name}"
        found = dst.execute(
            sa.text("SELECT experiment_id FROM experiments WHERE name = :n"), {"n": target_name}
        ).scalar()
        if found is None:
            free = not prefix and (
                dst.execute(
                    sa.text("SELECT 1 FROM experiments WHERE experiment_id = :i"), {"i": exp_id}
                ).scalar()
                is None
            )
            params = {"n": target_name, "a": location, "s": stage, "c": created, "u": updated}
            if free:  # mantém o mesmo id (os caminhos mlflow-artifacts:/<id> ficam coerentes)
                found = dst.execute(
                    sa.text(
                        "INSERT INTO experiments (experiment_id, name, artifact_location, "
                        "lifecycle_stage, creation_time, last_update_time) "
                        "VALUES (:i, :n, :a, :s, :c, :u) RETURNING experiment_id"
                    ),
                    params | {"i": exp_id},
                ).scalar()
            else:
                found = dst.execute(
                    sa.text(
                        "INSERT INTO experiments (name, artifact_location, lifecycle_stage, "
                        "creation_time, last_update_time) VALUES (:n, :a, :s, :c, :u) "
                        "RETURNING experiment_id"
                    ),
                    params,
                ).scalar()
        mapping[int(exp_id)] = {"name": target_name, "target_id": int(found)}
    return mapping


def _convert(table, row: dict, mapping: dict, truncated: dict) -> dict:
    """Tipos do Postgres a partir do SQLite. O SQLite não impõe VARCHAR(n): texto maior que a
    coluna é cortado no limite e contado em `truncated` (ex. prévias de trace > 1000)."""
    import sqlalchemy as sa

    out = {}
    for column in table.columns:
        if column.name not in row or column.computed is not None:
            continue  # coluna gerada (ex. spans.duration_ns): o Postgres calcula
        value = row[column.name]
        if column.name == "experiment_id" and value is not None:
            value = mapping[int(value)]["target_id"]
        elif isinstance(column.type, sa.Boolean) and value is not None:
            value = str(value).strip().lower() in {"1", "true", "t"}
        elif isinstance(value, str) and getattr(column.type, "length", None):
            if len(value) > column.type.length:
                value = value[: column.type.length]
                key = f"{table.name}.{column.name}"
                truncated[key] = truncated.get(key, 0) + 1
        out[column.name] = value
    return out


def _reset_sequences(dst, meta, sa) -> None:
    for table in meta.sorted_tables:
        pk = list(table.primary_key.columns)
        if len(pk) != 1 or not isinstance(pk[0].type, sa.Integer):
            continue
        seq = dst.execute(
            sa.text("SELECT pg_get_serial_sequence(:t, :c)"), {"t": table.name, "c": pk[0].name}
        ).scalar()
        if seq:
            dst.execute(
                sa.text(
                    f'SELECT setval(:s, COALESCE((SELECT max("{pk[0].name}") '
                    f'FROM "{table.name}"), 0) + 1, false)'
                ),
                {"s": seq},
            )


def _check(report: dict, target_uri: str) -> list[dict]:
    """Confere pelo cliente do MLflow: runs, métricas, params, traces e assessments."""
    from mlflow import MlflowClient

    target = MlflowClient(tracking_uri=target_uri)
    checks = []
    for entry in [s for s in report["sources"] if "copy" in s]:
        source = MlflowClient(tracking_uri=f"sqlite:///{entry['copy']}")
        for exp_id, info in entry["experiments"].items():
            a = _counts(source, str(exp_id))
            b = _counts(target, str(info["target_id"]))
            checks.append(
                {
                    "source": entry["path"],
                    "experiment": info["name"],
                    "source_counts": a,
                    "target_counts": b,
                    "ok": all(b[k] >= v for k, v in a.items()),
                }
            )
    return checks


def _counts(client, experiment_id: str) -> dict:
    runs = client.search_runs([experiment_id], max_results=50000)
    traces = client.search_traces(locations=[experiment_id], max_results=50000)
    metrics = sum(
        len(client.get_metric_history(r.info.run_id, k)) for r in runs for k in r.data.metrics
    )
    assessments = sum(len(t.info.assessments or []) for t in traces)
    return {
        "runs": len(runs),
        "metrics": metrics,
        "params": sum(len(r.data.params) for r in runs),
        "traces": len(traces),
        "assessments": assessments,
    }


def print_history_report(report: dict) -> None:
    mode = " (simulação: nada gravado)" if report["dry_run"] else ""
    print(f"Histórico MLflow → {report['target']}{mode}")
    for entry in report["sources"]:
        print(f"\n{entry['path']}")
        if "skipped" in entry:
            print(f"  pulado: {entry['skipped']}")
            continue
        if "inventory" in entry:
            for name, count in entry["inventory"].items():
                print(f"  {name:<28} {count:>6}")
            continue
        for exp_id, info in entry["experiments"].items():
            print(f"  experimento {exp_id} → {info['target_id']} ({info['name']})")
        for name, t in entry["tables"].items():
            print(f"  {name:<28} origem {t['source']:>6}  copiadas {t['inserted']:>6}")
        for key, count in entry["truncated"].items():
            print(f"  cortado no limite da coluna: {key} ({count} linha(s))")
        print("  original intacto" if entry["source_unchanged"] else "  ATENÇÃO: original mudou")
    for c in report.get("check", []):
        flag = "ok" if c["ok"] else "DIFERENTE"
        print(f"conferência {c['experiment']}: {c['source_counts']} → {c['target_counts']} {flag}")
    print("\nOK: histórico conferido." if report["ok"] else "\nATENÇÃO: há diferenças.")
