"""Persistência local do produto (SQLite + áudio em disco). Nada sai da máquina."""

from __future__ import annotations

import copy
import json
import shutil
import sqlite3
import threading
import uuid
from pathlib import Path

from rag_cognus.auth import PENDING_OWNER

DEFAULT_PROFILE = {"name": "Você", "daily_goal_minutes": 10, "mascot": None}

SCHEMA = """
CREATE TABLE IF NOT EXISTS profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    name TEXT NOT NULL,
    daily_goal_minutes INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    result_json TEXT NOT NULL,
    record_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS habits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    text TEXT NOT NULL,
    session_id TEXT
);
CREATE TABLE IF NOT EXISTS evaluations (
    ask_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    judge_model TEXT,
    mlflow_logged INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    metrics_json TEXT,
    judges_json TEXT
);
CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
"""
# Spec 042: o banco antigo (perfil id = 1, sem dono) vira multiusuário. Idempotente.
SQLITE_AUTH_VERSION = 42
SQLITE_AUTH = f"""
BEGIN;
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    privacy_version INTEGER,
    deleted_at TEXT
);
INSERT OR IGNORE INTO users (id, email, name, password_hash, created_at)
VALUES ('{PENDING_OWNER}', 'pendente@cognus.invalid', 'Dados sem dono', '!',
        '1970-01-01T00:00:00+00:00');
CREATE TABLE IF NOT EXISTS refresh_tokens (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    family_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS refresh_tokens_user ON refresh_tokens (user_id);
CREATE INDEX IF NOT EXISTS refresh_tokens_family ON refresh_tokens (family_id);
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    attempted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS login_attempts_key ON login_attempts (key, attempted_at);
CREATE TABLE profile_042 (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    daily_goal_minutes INTEGER NOT NULL,
    mascot_json TEXT
);
INSERT INTO profile_042 SELECT '{PENDING_OWNER}', name, daily_goal_minutes, mascot_json
FROM profile;
DROP TABLE profile;
ALTER TABLE profile_042 RENAME TO profile;
CREATE TABLE app_state_042 (
    user_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
INSERT INTO app_state_042 SELECT '{PENDING_OWNER}', key, value_json FROM app_state;
DROP TABLE app_state;
ALTER TABLE app_state_042 RENAME TO app_state;
ALTER TABLE sessions ADD COLUMN user_id TEXT NOT NULL DEFAULT '{PENDING_OWNER}';
ALTER TABLE habits ADD COLUMN user_id TEXT NOT NULL DEFAULT '{PENDING_OWNER}';
ALTER TABLE evaluations ADD COLUMN user_id TEXT NOT NULL DEFAULT '{PENDING_OWNER}';
CREATE INDEX sessions_user ON sessions (user_id, created_at);
CREATE INDEX habits_user ON habits (user_id, id);
CREATE INDEX evaluations_user ON evaluations (user_id);
PRAGMA user_version = {SQLITE_AUTH_VERSION};
COMMIT;
"""
OWNED = ("profile", "sessions", "habits", "evaluations", "app_state")
LEGACY_KEY = "legacy_owner"  # spec 043: estado do dono pendente com quem herdou a base antiga
INTERRUPTED = "Avaliação interrompida."
PENDING_RESULT = '%"mode_result_status": "pending"%'


def upgraded_record(session_id: str, result: dict, record: dict) -> dict | None:
    """Spec 038: registro antigo ganha `session_id`, `words` e o veredito; None = já está ok."""
    if "words" in record and "session_id" in record:
        return None
    record = record | {"session_id": session_id, "words": len(result.get("transcript") or [])}
    output = result.get("mode_result") or {}
    if output.get("kind") == "pitch_venda":
        record["pitch"] = output.get("verdict")
    elif output.get("kind") == "pitch_objecao":
        record["objection_addressed"] = bool(output.get("addressed"))
    return record


def interrupted_result(result: dict) -> dict:
    """Spec 034 AC-5: avaliação de cenário pendente de um processo anterior nunca termina."""
    return result | {"mode_result_status": "error", "mode_result_error": INTERRUPTED}


def _user_id(value: str) -> str:
    """Id de usuário sempre UUID: entra no caminho do áudio, nada de `../`."""
    return str(uuid.UUID(str(value)))


class _Accounts:
    """Usuários, refresh tokens e tentativas de login (spec 042), iguais nos dois backends.

    `_q(sql, params)` usa `?` e `{t}` (prefixo das tabelas); cada backend traduz.
    Cada Store tem um dono (`user_id`): o padrão é o dono pendente dos dados antigos, e
    `for_user(id)` devolve a visão de um usuário. Nenhuma leitura de dados ignora o dono.
    """

    user_id: str = PENDING_OWNER
    USER_COLUMNS = ("id", "email", "name", "password_hash", "created_at", "privacy_version")

    def for_user(self, user_id: str):
        view = copy.copy(self)
        view.user_id = _user_id(user_id)
        view.audio_dir = self.folder / "sessions" / view.user_id
        return view

    def _user(self, where: str, value) -> dict | None:
        cols = ", ".join(self._cast_id(c) for c in self.USER_COLUMNS)
        rows = self._q(
            f"SELECT {cols} FROM {{t}}users WHERE {where} = ? AND deleted_at IS NULL "
            f"AND id <> '{PENDING_OWNER}'",
            (value,),
        )
        return dict(zip(self.USER_COLUMNS, rows[0], strict=True)) if rows else None

    def user_by_email(self, email: str) -> dict | None:
        return self._user("email", email)

    def user_by_id(self, user_id: str) -> dict | None:
        try:
            return self._user("id", _user_id(user_id))
        except ValueError:
            return None

    def count_users(self) -> int:
        rows = self._q(f"SELECT count(*) FROM {{t}}users WHERE id <> '{PENDING_OWNER}'")
        return int(rows[0][0])

    def create_user(self, user: dict) -> None:
        self._q(
            "INSERT INTO {t}users (id, email, name, password_hash, created_at, privacy_version) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            tuple(user[c] for c in self.USER_COLUMNS),
        )

    def update_password(self, user_id: str, password_hash: str) -> None:
        self._q("UPDATE {t}users SET password_hash = ? WHERE id = ?", (password_hash, user_id))

    def add_refresh(self, **row) -> None:
        keys = ("id", "user_id", "family_id", "token_hash", "expires_at", "created_at")
        self._q(
            f"INSERT INTO {{t}}refresh_tokens ({', '.join(keys)}) VALUES (?, ?, ?, ?, ?, ?)",
            tuple(row[k] for k in keys),
        )

    def refresh_by_hash(self, token_hash: str) -> dict | None:
        keys = ("id", "user_id", "family_id", "expires_at", "used_at", "revoked_at")
        cols = ", ".join(self._cast_id(k) for k in keys)
        rows = self._q(
            f"SELECT {cols} FROM {{t}}refresh_tokens WHERE token_hash = ?", (token_hash,)
        )
        return dict(zip(keys, rows[0], strict=True)) if rows else None

    def use_refresh(self, token_id: str, at: str) -> bool:
        """Marca como usado só se ninguém usou antes (atômico: corrida conta como reuso)."""
        rows = self._q(
            "UPDATE {t}refresh_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL "
            "AND revoked_at IS NULL RETURNING id",
            (at, token_id),
        )
        return bool(rows)

    def revoke_family(self, family_id: str, at: str) -> None:
        self._q(
            "UPDATE {t}refresh_tokens SET revoked_at = ? WHERE family_id = ? "
            "AND revoked_at IS NULL",
            (at, family_id),
        )

    def revoke_user_refresh(self, user_id: str, at: str, keep_family: str | None = None) -> None:
        self._q(
            "UPDATE {t}refresh_tokens SET revoked_at = ? WHERE user_id = ? "
            "AND revoked_at IS NULL AND family_id <> ?",
            (at, user_id, keep_family or PENDING_OWNER),
        )

    def login_attempts(self, key: str, since: str) -> list[str]:
        rows = self._q(
            "SELECT attempted_at FROM {t}login_attempts WHERE key = ? AND attempted_at >= ?",
            (key, since),
        )
        return [r[0] for r in rows]

    def add_login_attempt(self, key: str, at: str) -> None:
        self._q("INSERT INTO {t}login_attempts (key, attempted_at) VALUES (?, ?)", (key, at))

    def clear_login_attempts(self, key: str) -> None:
        self._q("DELETE FROM {t}login_attempts WHERE key = ?", (key,))

    def _move_pending_audio(self, user_id: str, session_ids: list[str]) -> None:
        target = self.folder / "sessions" / user_id
        target.mkdir(parents=True, exist_ok=True)
        for sid in session_ids:
            source = self.folder / "sessions" / f"{Path(sid).name}.wav"
            if source.exists():
                shutil.move(source, target / source.name)

    def _drop_audio(self, user_id: str) -> None:
        shutil.rmtree(self.folder / "sessions" / _user_id(user_id), ignore_errors=True)

    # ---------- Chama da Voz (spec 044) ----------
    def _streak_ddl(self) -> list[str]:
        postgres = self._cast_id("id") != "id"  # o PostgresStore converte uuid para texto
        uid = "uuid REFERENCES app.users(id)" if postgres else "TEXT REFERENCES users(id)"
        return [
            f"CREATE TABLE IF NOT EXISTS {{t}}unfreezes (user_id {uid} ON DELETE CASCADE "
            "NOT NULL, day TEXT NOT NULL, unfrozen_at TEXT NOT NULL, cost INTEGER NOT NULL, "
            "PRIMARY KEY (user_id, day))",
            f"CREATE TABLE IF NOT EXISTS {{t}}chests_opened (user_id {uid} ON DELETE CASCADE "
            "NOT NULL, milestone INTEGER NOT NULL, opened_at TEXT NOT NULL, "
            "foguinhos INTEGER NOT NULL, item TEXT, PRIMARY KEY (user_id, milestone))",
        ]

    def _ensure_streak(self) -> None:
        if getattr(self, "_streak_ready", False):
            return
        for ddl in self._streak_ddl():
            self._q(ddl)
        self._streak_ready = True

    def unfreezes(self) -> list[dict]:
        self._ensure_streak()
        rows = self._q(
            "SELECT day, unfrozen_at, cost FROM {t}unfreezes WHERE user_id = ? ORDER BY day",
            (self.user_id,),
        )
        return [{"day": r[0], "unfrozen_at": r[1], "cost": r[2]} for r in rows]

    def add_unfreeze(self, day: str, at: str, cost: int) -> bool:
        self._ensure_streak()
        rows = self._q(
            "INSERT INTO {t}unfreezes (user_id, day, unfrozen_at, cost) VALUES (?, ?, ?, ?) "
            "ON CONFLICT DO NOTHING RETURNING day",
            (self.user_id, day, at, cost),
        )
        return bool(rows)

    def chests_opened(self) -> list[dict]:
        self._ensure_streak()
        rows = self._q(
            "SELECT milestone, opened_at, foguinhos, item FROM {t}chests_opened "
            "WHERE user_id = ? ORDER BY milestone",
            (self.user_id,),
        )
        return [
            {"milestone": r[0], "opened_at": r[1], "foguinhos": r[2], "item": r[3]} for r in rows
        ]

    def add_chest(self, milestone: int, at: str, foguinhos: int, item: str | None) -> bool:
        """Grava o baú aberto; False se já estava aberto (único por usuário e marco)."""
        self._ensure_streak()
        rows = self._q(
            "INSERT INTO {t}chests_opened (user_id, milestone, opened_at, foguinhos, item) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING RETURNING milestone",
            (self.user_id, milestone, at, foguinhos, item),
        )
        return bool(rows)

    # ---------- LGPD (spec 043) ----------
    KEEP_STATE = ("onboarding", "privacy", "mascot_settings")  # preferências, não histórico

    def delete_user_data(self, user_id: str) -> dict:
        """Apaga sessões, áudios, hábitos, avaliações e estado de jogo; a conta fica (AC-2)."""
        uid = _user_id(user_id)
        counts = {}
        for table in ("sessions", "habits", "evaluations"):
            rows = self._q(f"SELECT count(*) FROM {{t}}{table} WHERE user_id = ?", (uid,))
            counts[table] = int(rows[0][0])
            self._q(f"DELETE FROM {{t}}{table} WHERE user_id = ?", (uid,))
        self._ensure_streak()  # spec 044 AC-14: descongelamentos e baús também saem
        for table, key in (("unfreezes", "unfreezes"), ("chests_opened", "chests")):
            rows = self._q(f"SELECT count(*) FROM {{t}}{table} WHERE user_id = ?", (uid,))
            counts[key] = int(rows[0][0])
            self._q(f"DELETE FROM {{t}}{table} WHERE user_id = ?", (uid,))
        marks = ", ".join("?" for _ in self.KEEP_STATE)
        self._q(
            f"DELETE FROM {{t}}app_state WHERE user_id = ? AND key NOT IN ({marks})",
            (uid, *self.KEEP_STATE),
        )
        folder = self.folder / "sessions" / uid
        counts["audios"] = len(list(folder.glob("*.wav"))) if folder.exists() else 0
        self._drop_audio(uid)
        return counts

    def _ensure_deletion_log(self) -> None:
        self._q(
            "CREATE TABLE IF NOT EXISTS {t}deletion_log (user_hash TEXT NOT NULL, "
            "scope TEXT NOT NULL, deleted_at TEXT NOT NULL, counts TEXT NOT NULL)"
        )

    def log_deletion(self, user_hash: str, scope: str, deleted_at: str, counts: dict) -> None:
        """Auditoria mínima (AC-6): hash do id, escopo, data e contagens; nada pessoal."""
        self._ensure_deletion_log()
        self._q(
            "INSERT INTO {t}deletion_log (user_hash, scope, deleted_at, counts) "
            "VALUES (?, ?, ?, ?)",
            (user_hash, scope, deleted_at, json.dumps(counts, sort_keys=True)),
        )

    def deletion_log(self) -> list[dict]:
        self._ensure_deletion_log()
        rows = self._q("SELECT user_hash, scope, deleted_at, counts FROM {t}deletion_log")
        return [
            {"user_hash": r[0], "scope": r[1], "deleted_at": r[2], "counts": json.loads(r[3])}
            for r in rows
        ]

    def evaluation_ids(self, user_id: str) -> list[str]:
        rows = self._q(
            "SELECT ask_id FROM {t}evaluations WHERE user_id = ? ORDER BY created_at",
            (_user_id(user_id),),
        )
        return [r[0] for r in rows]

    def user_asks(self, user_id: str) -> list[dict]:
        """Perguntas do usuário guardadas para avaliação (só no Postgres; spec 041)."""
        return []


class SqliteStore(_Accounts):
    """Backend padrão (testes e fallback por configuração, spec 041)."""

    def __init__(self, folder: str | Path):
        self.folder = Path(folder)
        self.audio_dir = self.folder / "sessions"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.folder / "cognus.db", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        # Spec 006, AC-11: bancos antigos ganham a coluna sem perder hábitos (idempotente).
        columns = {r["name"] for r in self._db.execute("PRAGMA table_info(habits)")}
        if "exercise_id" not in columns:
            self._db.execute("ALTER TABLE habits ADD COLUMN exercise_id TEXT")
        # Spec 008, AC-5: perfil antigo ganha o mascote (JSON) sem perder nome e meta.
        columns = {r["name"] for r in self._db.execute("PRAGMA table_info(profile)")}
        if "mascot_json" not in columns:
            self._db.execute("ALTER TABLE profile ADD COLUMN mascot_json TEXT")
        self._db.commit()
        self._migrate_accounts()  # spec 042, depois das colunas antigas existirem
        # Avaliação pendente de um processo anterior nunca vai terminar (spec 004, AC-4).
        self._db.execute(
            "UPDATE evaluations SET status = 'error', error = ? WHERE status = 'pending'",
            (INTERRUPTED,),
        )
        # Spec 038: registros antigos ganham `session_id`, `words` e o veredito do pitch a partir
        # do resultado salvo, para pontuar igual às sessões novas (idempotente).
        for row in self._db.execute("SELECT id, result_json, record_json FROM sessions").fetchall():
            record = upgraded_record(
                row["id"], json.loads(row["result_json"]), json.loads(row["record_json"])
            )
            if record is None:
                continue
            self._db.execute(
                "UPDATE sessions SET record_json = ? WHERE id = ?",
                (json.dumps(record, ensure_ascii=False), row["id"]),
            )
        # Spec 034 AC-5: avaliação de cenário pendente também nunca vai terminar.
        for row in self._db.execute(
            "SELECT id, result_json FROM sessions WHERE result_json LIKE ?",
            (PENDING_RESULT,),
        ).fetchall():
            result = interrupted_result(json.loads(row["result_json"]))
            self._db.execute(
                "UPDATE sessions SET result_json = ? WHERE id = ?",
                (json.dumps(result, ensure_ascii=False), row["id"]),
            )
        self._db.commit()

    def _migrate_accounts(self) -> None:
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= SQLITE_AUTH_VERSION:
            return
        backup = self.folder / "cognus.pre-042.db"
        has_data = any(
            self._db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in OWNED
        )
        if has_data and not backup.exists():  # o SQLite original nunca é apagado
            with sqlite3.connect(backup) as copy_db:
                self._db.backup(copy_db)
            copy_db.close()
        self._db.executescript(SQLITE_AUTH)

    def _query(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self._lock:
            rows = self._db.execute(sql, params).fetchall()
            self._db.commit()
            return rows

    def _q(self, sql: str, params=()) -> list[sqlite3.Row]:
        return self._query(sql.replace("{t}", ""), params)

    def reserve_login_attempt(self, key: str, at: str, since: str) -> int:
        """Spec 042 AC-3: poda, registra e conta numa operação só (o _lock serializa)."""
        with self._lock:
            self._db.execute(
                "DELETE FROM login_attempts WHERE key = ? AND attempted_at < ?", (key, since)
            )
            self._db.execute(
                "INSERT INTO login_attempts (key, attempted_at) VALUES (?, ?)", (key, at)
            )
            count = self._db.execute(
                "SELECT count(*) FROM login_attempts WHERE key = ?", (key,)
            ).fetchone()[0]
            self._db.commit()
            return count

    @staticmethod
    def _cast_id(column: str) -> str:
        return column

    def claim_pending(self, user_id: str) -> dict:
        """Spec 042 AC-7: o primeiro cadastro assume os dados sem dono (e os áudios)."""
        counts = {}
        with self._lock:
            sessions = [
                r[0]
                for r in self._db.execute(
                    "SELECT id FROM sessions WHERE user_id = ?", (PENDING_OWNER,)
                )
            ]
            for table in OWNED:
                cursor = self._db.execute(
                    f"UPDATE {table} SET user_id = ? WHERE user_id = ?", (user_id, PENDING_OWNER)
                )
                counts[table] = cursor.rowcount
            if any(counts.values()):  # spec 043 AC-5: quem herdou a base antiga
                self._db.execute(
                    "INSERT OR IGNORE INTO app_state (user_id, key, value_json) VALUES (?, ?, ?)",
                    (PENDING_OWNER, LEGACY_KEY, json.dumps(_legacy_mark(user_id))),
                )
            self._db.commit()
        self._move_pending_audio(user_id, sessions)
        return counts

    def legacy_claim(self) -> dict | None:
        """Spec 043 AC-5: {user_id, claimed_at} de quem assumiu a base antiga, ou None."""
        rows = self._query(
            "SELECT value_json FROM app_state WHERE user_id = ? AND key = ?",
            (PENDING_OWNER, LEGACY_KEY),
        )
        return json.loads(rows[0]["value_json"]) if rows else None

    def is_legacy_owner(self, user_id: str) -> bool:
        claim = self.legacy_claim()
        return bool(claim) and claim.get("user_id") == str(user_id)

    def delete_user(self, user_id: str) -> None:
        """Spec 042 AC-8: apaga a conta, os dados e os áudios. Irreversível."""
        with self._lock:
            for table in (*OWNED, "refresh_tokens"):
                self._db.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            self._db.execute("DELETE FROM users WHERE id = ?", (user_id,))
            self._db.commit()
        self._drop_audio(user_id)

    # ---------- perfil ----------
    def profile(self) -> dict:
        """Perfil salvo; `mascot` é o JSON gravado (dict) ou None se ausente/ilegível."""
        rows = self._query(
            "SELECT name, daily_goal_minutes, mascot_json FROM profile WHERE user_id = ?",
            (self.user_id,),
        )
        if not rows:
            return dict(DEFAULT_PROFILE)
        row = dict(rows[0])
        try:
            mascot = json.loads(row.pop("mascot_json") or "null")
        except ValueError:
            mascot = None  # JSON corrompido: a API aplica o padrão (spec 008 AC-4)
        return row | {"mascot": mascot}

    def save_profile(self, name: str, daily_goal_minutes: int, mascot: dict | None = None) -> dict:
        """`mascot=None` mantém o salvo; um dict substitui o objeto inteiro (spec 008 AC-3)."""
        mascot_json = None if mascot is None else json.dumps(mascot, ensure_ascii=False)
        self._query(
            "INSERT INTO profile (user_id, name, daily_goal_minutes, mascot_json) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, "
            "daily_goal_minutes = excluded.daily_goal_minutes, "
            "mascot_json = COALESCE(excluded.mascot_json, profile.mascot_json)",
            (self.user_id, name, daily_goal_minutes, mascot_json),
        )
        return self.profile()

    # ---------- estado do app (spec 013 AC-10, spec 014 AC-6) ----------
    def state(self, key: str, default=None):
        rows = self._query(
            "SELECT value_json FROM app_state WHERE user_id = ? AND key = ?", (self.user_id, key)
        )
        if not rows:
            return default
        try:
            return json.loads(rows[0]["value_json"])
        except ValueError:
            return default

    def set_state(self, key: str, value) -> None:
        self._query(
            "INSERT INTO app_state (user_id, key, value_json) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, key) DO UPDATE SET value_json = excluded.value_json",
            (self.user_id, key, json.dumps(value, ensure_ascii=False)),
        )

    # ---------- sessões ----------
    def save_session(self, result: dict, record: dict, audio: bytes) -> None:
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        (self.audio_dir / f"{result['session_id']}.wav").write_bytes(audio)
        self._query(
            "INSERT INTO sessions (id, user_id, created_at, result_json, record_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                result["session_id"],
                self.user_id,
                result["created_at"],
                json.dumps(result, ensure_ascii=False),
                json.dumps(record, ensure_ascii=False),
            ),
        )

    def update_session(self, session_id: str, changes: dict) -> None:
        """Mescla `changes` no resultado salvo (cenário em segundo plano, spec 034 AC-4)."""
        with self._lock:
            row = self._db.execute(
                "SELECT result_json FROM sessions WHERE id = ? AND user_id = ?",
                (session_id, self.user_id),
            ).fetchone()
            if row is None:
                return
            result = json.loads(row["result_json"]) | changes
            self._db.execute(
                "UPDATE sessions SET result_json = ? WHERE id = ? AND user_id = ?",
                (json.dumps(result, ensure_ascii=False), session_id, self.user_id),
            )
            self._db.commit()

    def update_record(self, session_id: str, changes: dict) -> None:
        """Mescla `changes` no registro de progresso (bônus do pitch, spec 038 AC-3)."""
        with self._lock:
            row = self._db.execute(
                "SELECT record_json FROM sessions WHERE id = ? AND user_id = ?",
                (session_id, self.user_id),
            ).fetchone()
            if row is None:
                return
            record = json.loads(row["record_json"]) | changes
            self._db.execute(
                "UPDATE sessions SET record_json = ? WHERE id = ? AND user_id = ?",
                (json.dumps(record, ensure_ascii=False), session_id, self.user_id),
            )
            self._db.commit()

    def session(self, session_id: str) -> dict | None:
        rows = self._query(
            "SELECT result_json FROM sessions WHERE id = ? AND user_id = ?",
            (session_id, self.user_id),
        )
        return json.loads(rows[0]["result_json"]) if rows else None

    def sessions(self) -> list[dict]:
        """Resultados completos, mais recentes primeiro."""
        rows = self._query(
            "SELECT result_json FROM sessions WHERE user_id = ? ORDER BY created_at DESC",
            (self.user_id,),
        )
        return [json.loads(r["result_json"]) for r in rows]

    def records(self) -> list[dict]:
        """Registros enxutos para o cálculo de progresso (ordem cronológica)."""
        rows = self._query(
            "SELECT record_json FROM sessions WHERE user_id = ? ORDER BY created_at",
            (self.user_id,),
        )
        return [json.loads(r["record_json"]) for r in rows]

    def audio_path(self, session_id: str) -> Path | None:
        path = self.audio_dir / f"{Path(session_id).name}.wav"
        return path if path.exists() else None

    # ---------- hábitos ----------
    def add_habit(
        self,
        created_at: str,
        text: str,
        session_id: str | None,
        exercise_id: str | None = None,
    ) -> dict:
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO habits (user_id, created_at, text, session_id, exercise_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (self.user_id, created_at, text, session_id, exercise_id),
            )
            self._db.commit()
        return {
            "id": cursor.lastrowid,
            "created_at": created_at,
            "text": text,
            "session_id": session_id,
            "exercise_id": exercise_id,
        }

    def habits(self) -> list[dict]:
        rows = self._query(
            "SELECT id, created_at, text, session_id, exercise_id FROM habits "
            "WHERE user_id = ? ORDER BY id",
            (self.user_id,),
        )
        return [dict(r) for r in rows]

    # ---------- avaliação online do /v1/ask (spec 004) ----------
    def create_evaluation(
        self, ask_id: str, created_at: str, status: str, judge_model: str | None
    ) -> None:
        self._query(
            "INSERT INTO evaluations (ask_id, user_id, created_at, status, judge_model) "
            "VALUES (?, ?, ?, ?, ?)",
            (ask_id, self.user_id, created_at, status, judge_model),
        )

    def finish_evaluation(
        self,
        ask_id: str,
        finished_at: str,
        status: str,
        *,
        metrics: dict | None = None,
        judges: list[dict] | None = None,
        mlflow_logged: bool = False,
        error: str | None = None,
    ) -> None:
        self._query(
            "UPDATE evaluations SET finished_at = ?, status = ?, metrics_json = ?, "
            "judges_json = ?, mlflow_logged = ?, error = ? WHERE ask_id = ? AND user_id = ?",
            (
                finished_at,
                status,
                None if metrics is None else json.dumps(metrics, ensure_ascii=False),
                None if judges is None else json.dumps(judges, ensure_ascii=False),
                int(mlflow_logged),
                error,
                ask_id,
                self.user_id,
            ),
        )

    def evaluation(self, ask_id: str) -> dict | None:
        rows = self._query(
            "SELECT * FROM evaluations WHERE ask_id = ? AND user_id = ?", (ask_id, self.user_id)
        )
        if not rows:
            return None
        row = dict(rows[0])
        return {
            "ask_id": row["ask_id"],
            "status": row["status"],
            "metrics": json.loads(row["metrics_json"]) if row["metrics_json"] else None,
            "judges": json.loads(row["judges_json"]) if row["judges_json"] else [],
            "judge_model": row["judge_model"],
            "mlflow_logged": bool(row["mlflow_logged"]),
            "error": row["error"],
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
        }


Store = SqliteStore  # nome antigo: `Store(pasta)` continua sendo o SQLite


class PostgresStore(_Accounts):
    """Mesma interface e mesmos retornos do SqliteStore, no schema `app` (spec 041).

    O áudio continua em disco (`<pasta>/sessions/<id>.wav`); o banco não guarda WAV.
    """

    def __init__(self, folder: str | Path, url: str, pool=None):
        from rag_cognus import db

        self.folder = Path(folder)
        self.audio_dir = self.folder / "sessions"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self._pool = pool or db.open_pool(url)
        with self._pool.connection() as conn:
            db.migrate(conn)
            self._fix_interrupted(conn)

    def close(self) -> None:
        self._pool.close()

    @staticmethod
    def _fix_interrupted(conn) -> None:
        from psycopg.types.json import Json

        conn.execute(
            "UPDATE app.evaluations SET status = 'error', error = %s WHERE status = 'pending'",
            (INTERRUPTED,),
        )
        rows = conn.execute("SELECT id, result, record FROM app.sessions").fetchall()
        for session_id, result, record in rows:
            upgraded = upgraded_record(session_id, result, record)
            if upgraded is not None:
                conn.execute(
                    "UPDATE app.sessions SET record = %s WHERE id = %s",
                    (Json(upgraded, dumps=_dumps), session_id),
                )
            if result.get("mode_result_status") == "pending":
                conn.execute(
                    "UPDATE app.sessions SET result = %s WHERE id = %s",
                    (Json(interrupted_result(result), dumps=_dumps), session_id),
                )

    def _query(self, sql: str, params=()) -> list[tuple]:
        with self._pool.connection() as conn:
            cursor = conn.execute(sql, params)
            return cursor.fetchall() if cursor.description else []

    def _q(self, sql: str, params=()) -> list[tuple]:
        return self._query(sql.replace("{t}", "app.").replace("?", "%s"), params)

    def reserve_login_attempt(self, key: str, at: str, since: str) -> int:
        """Spec 042 AC-3: poda, registra e conta numa transação com trava por chave."""
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
            conn.execute(
                "DELETE FROM app.login_attempts WHERE key = %s AND attempted_at < %s", (key, since)
            )
            conn.execute(
                "INSERT INTO app.login_attempts (key, attempted_at) VALUES (%s, %s)", (key, at)
            )
            return conn.execute(
                "SELECT count(*) FROM app.login_attempts WHERE key = %s", (key,)
            ).fetchone()[0]

    @staticmethod
    def _cast_id(column: str) -> str:
        return f"{column}::text" if column in {"id", "user_id", "family_id"} else column

    def claim_pending(self, user_id: str) -> dict:
        """Spec 042 AC-7: o primeiro cadastro assume os dados sem dono (e os áudios)."""
        counts = {}
        with self._pool.connection() as conn, conn.transaction():
            # Dois "primeiros" cadastros ao mesmo tempo: um assume tudo, o outro nada.
            conn.execute("SELECT pg_advisory_xact_lock(42042)")
            sessions = []
            for table in OWNED:
                cursor = conn.execute(
                    f"UPDATE app.{table} SET user_id = %s WHERE user_id = %s"
                    + (" RETURNING id" if table == "sessions" else ""),
                    (user_id, PENDING_OWNER),
                )
                counts[table] = cursor.rowcount
                if table == "sessions":
                    # Só as sessões que este claim trocou de dono levam o áudio junto.
                    sessions = [r[0] for r in cursor.fetchall()]
            for table in ("ml.ask_log", "ml.eval_cases"):
                conn.execute(
                    f"UPDATE {table} SET user_id = %s WHERE user_id = %s", (user_id, PENDING_OWNER)
                )
            if any(counts.values()):  # spec 043 AC-5: quem herdou a base antiga
                conn.execute(
                    "INSERT INTO app.app_state (user_id, key, value) VALUES (%s, %s, %s) "
                    "ON CONFLICT (user_id, key) DO NOTHING",
                    (PENDING_OWNER, LEGACY_KEY, self._json(_legacy_mark(user_id))),
                )
        self._move_pending_audio(user_id, sessions)
        return counts

    def legacy_claim(self) -> dict | None:
        """Spec 043 AC-5: {user_id, claimed_at} de quem assumiu a base antiga, ou None."""
        rows = self._query(
            "SELECT value FROM app.app_state WHERE user_id = %s AND key = %s",
            (PENDING_OWNER, LEGACY_KEY),
        )
        return rows[0][0] if rows else None

    def is_legacy_owner(self, user_id: str) -> bool:
        claim = self.legacy_claim()
        return bool(claim) and claim.get("user_id") == str(user_id)

    def user_asks(self, user_id: str) -> list[dict]:
        rows = self._query(
            "SELECT ask_id, created_at, query, niche, answer FROM ml.ask_log "
            "WHERE user_id = %s ORDER BY created_at",
            (_user_id(user_id),),
        )
        keys = ("ask_id", "created_at", "query", "niche", "answer")
        return [dict(zip(keys, r, strict=True)) for r in rows]

    def delete_user(self, user_id: str) -> None:
        """Spec 042 AC-8: apaga a conta, os dados e os áudios (ON DELETE CASCADE no app)."""
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM ml.ask_log WHERE user_id = %s", (user_id,))
            # Revisão do BD Vector: as notas dos casos do usuário não ficam órfãs.
            conn.execute(
                "DELETE FROM ml.eval_results WHERE case_id IN "
                "(SELECT case_id FROM ml.eval_cases WHERE user_id = %s)",
                (user_id,),
            )
            conn.execute("DELETE FROM ml.eval_cases WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM app.users WHERE id = %s", (user_id,))
        self._drop_audio(user_id)

    @staticmethod
    def _json(value):
        from psycopg.types.json import Json

        return Json(value, dumps=_dumps)

    # ---------- perfil ----------
    def profile(self) -> dict:
        rows = self._query(
            "SELECT name, daily_goal_minutes, mascot FROM app.profile WHERE user_id = %s",
            (self.user_id,),
        )
        if not rows:
            return dict(DEFAULT_PROFILE)
        name, goal, mascot = rows[0]
        return {"name": name, "daily_goal_minutes": goal, "mascot": mascot}

    def save_profile(self, name: str, daily_goal_minutes: int, mascot: dict | None = None) -> dict:
        self._query(
            "INSERT INTO app.profile (user_id, name, daily_goal_minutes, mascot) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (user_id) DO UPDATE SET name = excluded.name, "
            "daily_goal_minutes = excluded.daily_goal_minutes, "
            "mascot = COALESCE(excluded.mascot, app.profile.mascot)",
            (
                self.user_id,
                name,
                daily_goal_minutes,
                None if mascot is None else self._json(mascot),
            ),
        )
        return self.profile()

    # ---------- estado do app ----------
    def state(self, key: str, default=None):
        rows = self._query(
            "SELECT value FROM app.app_state WHERE user_id = %s AND key = %s", (self.user_id, key)
        )
        return rows[0][0] if rows else default

    def set_state(self, key: str, value) -> None:
        self._query(
            "INSERT INTO app.app_state (user_id, key, value) VALUES (%s, %s, %s) "
            "ON CONFLICT (user_id, key) DO UPDATE SET value = excluded.value",
            (self.user_id, key, self._json(value)),
        )

    # ---------- sessões ----------
    def save_session(self, result: dict, record: dict, audio: bytes) -> None:
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        (self.audio_dir / f"{result['session_id']}.wav").write_bytes(audio)
        self._query(
            "INSERT INTO app.sessions (id, user_id, created_at, result, record) "
            "VALUES (%s, %s, %s, %s, %s)",
            (
                result["session_id"],
                self.user_id,
                result["created_at"],
                self._json(result),
                self._json(record),
            ),
        )

    def _merge(self, column: str, session_id: str, changes: dict) -> None:
        # Mescla rasa igual ao `dict |` do SQLite; FOR UPDATE serializa escritas concorrentes.
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                f"SELECT {column} FROM app.sessions WHERE id = %s AND user_id = %s FOR UPDATE",
                (session_id, self.user_id),
            ).fetchone()
            if row is None:
                return
            conn.execute(
                f"UPDATE app.sessions SET {column} = %s WHERE id = %s AND user_id = %s",
                (self._json(row[0] | changes), session_id, self.user_id),
            )

    def update_session(self, session_id: str, changes: dict) -> None:
        self._merge("result", session_id, changes)

    def update_record(self, session_id: str, changes: dict) -> None:
        self._merge("record", session_id, changes)

    def session(self, session_id: str) -> dict | None:
        rows = self._query(
            "SELECT result FROM app.sessions WHERE id = %s AND user_id = %s",
            (session_id, self.user_id),
        )
        return rows[0][0] if rows else None

    def sessions(self) -> list[dict]:
        rows = self._query(
            "SELECT result FROM app.sessions WHERE user_id = %s ORDER BY created_at DESC, seq DESC",
            (self.user_id,),
        )
        return [r[0] for r in rows]

    def records(self) -> list[dict]:
        rows = self._query(
            "SELECT record FROM app.sessions WHERE user_id = %s ORDER BY created_at, seq",
            (self.user_id,),
        )
        return [r[0] for r in rows]

    def audio_path(self, session_id: str) -> Path | None:
        path = self.audio_dir / f"{Path(session_id).name}.wav"
        return path if path.exists() else None

    # ---------- hábitos ----------
    def add_habit(
        self,
        created_at: str,
        text: str,
        session_id: str | None,
        exercise_id: str | None = None,
    ) -> dict:
        rows = self._query(
            "INSERT INTO app.habits (user_id, created_at, text, session_id, exercise_id) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (self.user_id, created_at, text, session_id, exercise_id),
        )
        return {
            "id": rows[0][0],
            "created_at": created_at,
            "text": text,
            "session_id": session_id,
            "exercise_id": exercise_id,
        }

    def habits(self) -> list[dict]:
        rows = self._query(
            "SELECT id, created_at, text, session_id, exercise_id FROM app.habits "
            "WHERE user_id = %s ORDER BY id",
            (self.user_id,),
        )
        keys = ("id", "created_at", "text", "session_id", "exercise_id")
        return [dict(zip(keys, r, strict=True)) for r in rows]

    # ---------- avaliação online do /v1/ask ----------
    def create_evaluation(
        self, ask_id: str, created_at: str, status: str, judge_model: str | None
    ) -> None:
        self._query(
            "INSERT INTO app.evaluations (ask_id, user_id, created_at, status, judge_model) "
            "VALUES (%s, %s, %s, %s, %s)",
            (ask_id, self.user_id, created_at, status, judge_model),
        )

    def finish_evaluation(
        self,
        ask_id: str,
        finished_at: str,
        status: str,
        *,
        metrics: dict | None = None,
        judges: list[dict] | None = None,
        mlflow_logged: bool = False,
        error: str | None = None,
    ) -> None:
        self._query(
            "UPDATE app.evaluations SET finished_at = %s, status = %s, metrics = %s, "
            "judges = %s, mlflow_logged = %s, error = %s WHERE ask_id = %s AND user_id = %s",
            (
                finished_at,
                status,
                None if metrics is None else self._json(metrics),
                None if judges is None else self._json(judges),
                bool(mlflow_logged),
                error,
                ask_id,
                self.user_id,
            ),
        )

    def evaluation(self, ask_id: str) -> dict | None:
        rows = self._query(
            "SELECT ask_id, status, metrics, judges, judge_model, mlflow_logged, error, "
            "created_at, finished_at FROM app.evaluations WHERE ask_id = %s AND user_id = %s",
            (ask_id, self.user_id),
        )
        if not rows:
            return None
        ask, status, metrics, judges, judge_model, logged, error, created, finished = rows[0]
        return {
            "ask_id": ask,
            "status": status,
            "metrics": metrics or None,
            "judges": judges or [],
            "judge_model": judge_model,
            "mlflow_logged": bool(logged),
            "error": error,
            "created_at": created,
            "finished_at": finished,
        }


def _legacy_mark(user_id: str) -> dict:
    from datetime import UTC, datetime

    return {"user_id": str(user_id), "claimed_at": datetime.now(UTC).isoformat()}


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def open_store(settings, folder: str | Path):
    """Spec 041: DATABASE_URL preenchido = PostgresStore; vazio = SqliteStore (padrão)."""
    if settings.database_url:
        return PostgresStore(folder, settings.database_url)
    return SqliteStore(folder)
