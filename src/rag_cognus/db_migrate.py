"""Spec 041 §3: cópia única e re-executável do SQLite do app para o Postgres.

Só lê o SQLite (modo `ro`), nunca o apaga nem o altera, e não toca nos WAVs.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from rag_cognus.api.store import INTERRUPTED, interrupted_result, upgraded_record
from rag_cognus.auth import PENDING_OWNER

# Tabela -> (chave primária, colunas na ordem do Postgres, colunas JSON).
# Spec 042: SQLite antigo (sem user_id) vira dados do dono pendente; o novo leva os usuários.
TABLES = {
    "users": (
        ("id",),
        ("id", "email", "name", "password_hash", "created_at", "privacy_version", "deleted_at"),
        set(),
    ),
    "profile": (
        ("user_id",),
        ("user_id", "name", "daily_goal_minutes", "mascot"),
        {"mascot"},
    ),
    "sessions": (
        ("id",),
        ("id", "user_id", "created_at", "result", "record"),
        {"result", "record"},
    ),
    "habits": (
        ("id",),
        ("id", "user_id", "created_at", "text", "session_id", "exercise_id"),
        set(),
    ),
    "evaluations": (
        ("ask_id",),
        (
            "ask_id",
            "user_id",
            "created_at",
            "finished_at",
            "status",
            "judge_model",
            "mlflow_logged",
            "error",
            "metrics",
            "judges",
        ),
        {"metrics", "judges"},
    ),
    "app_state": (("user_id", "key"), ("user_id", "key", "value"), {"value"}),
}
# Coluna no Postgres -> coluna no SQLite (quando o nome muda).
SQLITE_NAMES = {
    "mascot": "mascot_json",
    "result": "result_json",
    "record": "record_json",
    "metrics": "metrics_json",
    "judges": "judges_json",
    "value": "value_json",
}


def _key(row: dict, pk: tuple) -> str:
    return "/".join(str(row.get(k)) for k in pk)


def _open_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(f"SQLite não encontrado: {path}")
    conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def read_sqlite(path: str | Path) -> dict:
    """Linhas prontas para o Postgres, com as mesmas correções que o SqliteStore faz no start."""
    path = Path(path)
    conn = _open_readonly(path)
    warnings: list[str] = []
    tables: dict[str, list[dict]] = {}
    try:
        for table, (pk, columns, json_columns) in TABLES.items():
            present = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            rows = []
            if not present:  # SQLite de antes da spec 042 não tem `users`
                tables[table] = rows
                continue
            for raw in conn.execute(f"SELECT * FROM {table} ORDER BY rowid"):
                row, skip = {}, False
                for column in columns:
                    name = SQLITE_NAMES.get(column, column)
                    value = raw[name] if name in present else None
                    if column == "user_id" and value is None:
                        value = PENDING_OWNER
                    if column in json_columns and value is not None:
                        try:
                            value = json.loads(value)
                        except ValueError:
                            warnings.append(f"{table} {_key(row, pk)}: JSON ilegível em {name}")
                            if table in {"sessions", "app_state"}:
                                skip = True  # o app também não leria esta linha
                            value = None
                    row[column] = value
                if table == "users" and row["id"] == PENDING_OWNER:
                    skip = True  # a migração do Postgres já cria o dono pendente
                if not skip:
                    rows.append(row)
            tables[table] = rows
    finally:
        conn.close()
    for row in tables["sessions"]:
        upgraded = upgraded_record(row["id"], row["result"], row["record"])
        if upgraded is not None:
            row["record"] = upgraded
        if row["result"].get("mode_result_status") == "pending":
            row["result"] = interrupted_result(row["result"])
    for row in tables["evaluations"]:
        row["mlflow_logged"] = bool(row["mlflow_logged"])
        if row["status"] == "pending":
            row |= {"status": "error", "error": INTERRUPTED}
    return {"tables": tables, "warnings": warnings}


def _backup(path: Path, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"cognus-{datetime.now():%Y%m%d-%H%M%S}.db"
    n = 1
    while target.exists():
        target = folder / f"cognus-{datetime.now():%Y%m%d-%H%M%S}-{n}.db"
        n += 1
    source = _open_readonly(path)
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)  # cópia consistente; o original só é lido
    finally:
        copy.close()
        source.close()
    return target


def _refuse_after_purge(sqlite_path: Path, url: str) -> None:
    """Spec 043 AC-5: base legada apagada a pedido do titular não volta para o Postgres."""
    from rag_cognus.privacy_purge import legacy_purged

    when = legacy_purged(sqlite_path.parent)
    if when is None:
        from rag_cognus import db

        try:
            with db.connect(url) as conn:
                exists = conn.execute("SELECT to_regclass('app.app_state')").fetchone()[0]
                row = (
                    conn.execute(
                        "SELECT value FROM app.app_state WHERE user_id = %s AND key = %s",
                        (PENDING_OWNER, "legacy_purged_at"),
                    ).fetchone()
                    if exists
                    else None
                )
        except db.DatabaseUnavailable:
            row = None  # o resto da migração dá o erro de conexão
        when = row[0] if row else None
    if when:
        raise ValueError(
            f"A base antiga foi apagada a pedido do titular (LGPD) em {when}; "
            "o db-migrate não a copia de novo."
        )


def _audio_folder(audio_dir: Path, user_id) -> Path:
    """Spec 042: áudio do dono pendente na raiz; de um usuário em `sessions/<user_id>/`."""
    return audio_dir if str(user_id) == PENDING_OWNER else audio_dir / str(user_id)


def _assign_pending(data: dict, url: str, owner: str | None) -> None:
    """Linhas sem dono (SQLite antigo) só voltam ao dono pendente se ninguém as assumiu.

    Depois do primeiro cadastro (spec 042), re-copiar como "pendente" duplicaria o perfil e,
    com --update, tiraria as sessões do usuário. Aí é preciso dizer o dono: --owner <user_id>.
    """
    from rag_cognus import db

    pending = any(
        str(row.get("user_id")) == PENDING_OWNER
        for table, rows in data["tables"].items()
        if table != "users"
        for row in rows
    )
    if not pending:
        return
    with db.connect(url) as conn:
        exists = conn.execute("SELECT to_regclass('app.users')").fetchone()[0]
        users = (
            {
                str(r[0])
                for r in conn.execute("SELECT id FROM app.users WHERE id <> %s", (PENDING_OWNER,))
            }
            if exists
            else set()
        )
    users |= {str(r["id"]) for r in data["tables"]["users"]}
    if owner is None:
        if users:
            raise ValueError(
                "Os dados sem dono já foram assumidos pelo primeiro cadastro (spec 042). "
                "Rode com --owner <user_id> para copiá-los para esse usuário."
            )
        return
    owner = str(uuid.UUID(owner))
    if owner not in users:
        raise ValueError(f"--owner {owner}: usuário não existe no Postgres.")
    for table, rows in data["tables"].items():
        for row in rows:
            if table != "users" and str(row.get("user_id")) == PENDING_OWNER:
                row["user_id"] = owner


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def migrate_sqlite(
    sqlite_path: str | Path,
    url: str,
    *,
    dry_run: bool = False,
    update: bool = False,
    backup_dir: str | Path | None = None,
    audio_dir: str | Path | None = None,
    owner: str | None = None,
) -> dict:
    """Copia por chave primária (ON CONFLICT DO NOTHING; `update=True`: SQLite vence).

    Tudo numa transação; `dry_run` desfaz no fim. Confere linha a linha depois da cópia.
    """
    from psycopg.types.json import Json

    from rag_cognus import db

    sqlite_path = Path(sqlite_path)
    started = time.perf_counter()
    _refuse_after_purge(sqlite_path, url)
    data = read_sqlite(sqlite_path)
    audio_dir = Path(audio_dir) if audio_dir else sqlite_path.parent / "sessions"
    _assign_pending(data, url, owner)
    backup = None
    if not dry_run:
        backup = _backup(sqlite_path, Path(backup_dir or sqlite_path.parent / "backup"))

    report = {"dry_run": dry_run, "update": update, "tables": {}, "warnings": data["warnings"]}
    conn = db.connect(url)
    try:
        with conn.transaction(force_rollback=dry_run):
            db.migrate(conn, components=("app",))
            for table, (pk, columns, json_columns) in TABLES.items():
                stats = {"source": 0, "inserted": 0, "updated": 0, "unchanged": 0}
                stats["mismatched"] = []
                for row in data["tables"][table]:
                    stats["source"] += 1
                    values = [
                        Json(row[c], dumps=_dumps)
                        if c in json_columns and row[c] is not None
                        else row[c]
                        for c in columns
                    ]
                    where = " AND ".join(f"{k} = %s" for k in pk)
                    found = conn.execute(
                        f"SELECT {', '.join(columns)} FROM app.{table} WHERE {where}",
                        [row[k] for k in pk],
                    ).fetchone()
                    if found is None:
                        conn.execute(
                            f"INSERT INTO app.{table} ({', '.join(columns)}) "
                            f"OVERRIDING SYSTEM VALUE VALUES ({', '.join(['%s'] * len(columns))})"
                            if table == "habits"
                            else f"INSERT INTO app.{table} ({', '.join(columns)}) "
                            f"VALUES ({', '.join(['%s'] * len(columns))})",
                            values,
                        )
                        stats["inserted"] += 1
                    elif _canonical(dict(zip(columns, found, strict=True))) == _canonical(row):
                        stats["unchanged"] += 1
                    elif update:
                        sets = ", ".join(f"{c} = %s" for c in columns if c not in pk)
                        conn.execute(
                            f"UPDATE app.{table} SET {sets} WHERE {where}",
                            [v for c, v in zip(columns, values, strict=True) if c not in pk]
                            + [row[k] for k in pk],
                        )
                        stats["updated"] += 1
                    else:
                        stats["mismatched"].append(_key(row, pk))
                report["tables"][table] = stats
            conn.execute(
                "SELECT setval(pg_get_serial_sequence('app.habits', 'id'), "
                "COALESCE((SELECT max(id) FROM app.habits), 1), "
                "(SELECT max(id) FROM app.habits) IS NOT NULL)"
            )
            # Verificação: o que está no Postgres bate com a fonte, linha a linha.
            for table, (pk, columns, _) in TABLES.items():
                stats = report["tables"][table]
                stats["target"] = conn.execute(f"SELECT count(*) FROM app.{table}").fetchone()[0]
                if dry_run:
                    continue
                stored = {}
                for r in conn.execute(f"SELECT {', '.join(columns)} FROM app.{table}"):
                    found = dict(zip(columns, r, strict=True))
                    stored[_key(found, pk)] = found
                for row in data["tables"][table]:
                    key = _key(row, pk)
                    same = key in stored and _canonical(stored[key]) == _canonical(row)
                    if not same and key not in stats["mismatched"]:
                        stats["mismatched"].append(key)
            if not dry_run:
                conn.execute(
                    "INSERT INTO app.app_state (user_id, key, value) VALUES (%s, %s, %s) "
                    "ON CONFLICT (user_id, key) DO UPDATE SET value = excluded.value",
                    (
                        owner or PENDING_OWNER,
                        "migrated_from_sqlite_at",
                        Json(datetime.now(UTC).isoformat(timespec="seconds")),
                    ),
                )
    finally:
        conn.close()

    report["missing_audio"] = [
        row["id"]
        for row in data["tables"]["sessions"]
        if not (_audio_folder(audio_dir, row["user_id"]) / f"{Path(row['id']).name}.wav").exists()
    ]
    report["backup"] = str(backup) if backup else None
    report["seconds"] = round(time.perf_counter() - started, 2)
    report["ok"] = not any(t["mismatched"] for t in report["tables"].values())
    return report


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def print_report(report: dict) -> None:
    mode = " (simulação: nada gravado)" if report["dry_run"] else ""
    print(f"Cópia SQLite → PostgreSQL{mode}")
    print(f"{'tabela':<12} {'origem':>6} {'novas':>6} {'atualiz.':>8} {'iguais':>6} {'destino':>7}")
    for table, s in report["tables"].items():
        print(
            f"{table:<12} {s['source']:>6} {s['inserted']:>6} {s['updated']:>8} "
            f"{s['unchanged']:>6} {s['target']:>7}"
        )
        if s["mismatched"]:
            print(f"  diferente no Postgres: {', '.join(s['mismatched'])} (use --update)")
    for warning in report["warnings"]:
        print(f"aviso: {warning}")
    if report["missing_audio"]:
        print(f"Sessões sem WAV em disco: {', '.join(report['missing_audio'])}")
    if report["backup"]:
        print(f"Cópia de segurança do SQLite: {report['backup']}")
    print("OK: dados conferidos." if report["ok"] else "ATENÇÃO: há linhas diferentes.")
