"""Regras de cadastro, login, renovação e conta (spec 042), sobre a interface do Store."""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from rag_cognus.auth import passwords, tokens

LOGIN_LIMIT = 5
LOGIN_WINDOW = timedelta(minutes=15)
GENERIC_LOGIN = "E-mail ou senha inválidos."
INVALID_REFRESH = "Sessão expirada. Entre de novo."


class AuthError(Exception):
    """Erro com status HTTP e mensagem segura (nunca contém senha nem token)."""

    def __init__(self, status: int, detail: str, code: str, **extra):
        super().__init__(detail)
        self.status, self.detail, self.code, self.extra = status, detail, code, extra


def normalize_email(email: str) -> str:
    return "".join(email.split()).lower()


def public_user(user: dict) -> dict:
    return {k: user[k] for k in ("id", "name", "email", "created_at")}


class AuthService:
    def __init__(self, store, secret: str, clock: Callable[[], datetime] | None = None):
        self.store = store
        self.secret = tokens.check_secret(secret)
        self._clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        return self._clock()

    def _stamp(self, when: datetime | None = None) -> str:
        return (when or self._now()).astimezone(UTC).isoformat(timespec="seconds")

    def _issue(self, user: dict, family_id: str | None = None) -> dict:
        now = self._now()
        raw = tokens.new_refresh()
        self.store.add_refresh(
            id=str(uuid.uuid4()),
            user_id=user["id"],
            family_id=family_id or str(uuid.uuid4()),
            token_hash=tokens.refresh_hash(raw),
            expires_at=self._stamp(now + timedelta(days=tokens.REFRESH_DAYS)),
            created_at=self._stamp(now),
        )
        return {
            "user": public_user(user),
            "access_token": tokens.issue_access(self.secret, user["id"], now=now),
            "refresh_token": raw,
            "token_type": "bearer",
            "expires_in": tokens.ACCESS_MINUTES * 60,
        }

    @staticmethod
    def _check_password(password: str) -> None:
        problems = passwords.password_problems(password)
        if problems:
            raise AuthError(422, " ".join(problems), "weak_password", rules=problems)

    # ---------- cadastro e login ----------
    def register(
        self,
        name: str,
        email: str,
        password: str,
        *,
        accept_privacy: bool,
        privacy_version: int,
    ) -> dict:
        email = normalize_email(email)
        if not accept_privacy:
            raise AuthError(422, "Aceite a política de privacidade para criar a conta.", "privacy")
        self._check_password(password)
        if self.store.user_by_email(email) is not None:
            raise AuthError(409, "Este e-mail já está cadastrado. Entre com ele.", "email_taken")
        first = self.store.count_users() == 0
        user = {
            "id": str(uuid.uuid4()),
            "email": email,
            "name": name.strip(),
            "password_hash": passwords.hash_password(password),
            "created_at": self._stamp(),
            "privacy_version": privacy_version,
        }
        try:
            self.store.create_user(user)
        except Exception as exc:  # corrida: o mesmo e-mail entrou entre a checagem e o insert
            if self.store.user_by_email(email) is not None:
                raise AuthError(
                    409, "Este e-mail já está cadastrado. Entre com ele.", "email_taken"
                ) from None
            raise exc
        claimed = self.store.claim_pending(user["id"]) if first else {}
        if not claimed.get("profile"):
            mine = self.store.for_user(user["id"])
            mine.save_profile(user["name"], mine.profile()["daily_goal_minutes"])
        return self._issue(user)

    def login(self, email: str, password: str, ip: str = "") -> dict:
        email = normalize_email(email)
        key = f"{email}|{ip}"
        now = self._now()
        since = self._stamp(now - LOGIN_WINDOW)
        # A tentativa é reservada antes de checar a senha: chamadas em paralelo não passam do
        # limite (revisão do BD Vector, ponto d). Login certo apaga as reservas da chave.
        count = self.store.reserve_login_attempt(key, self._stamp(now), since)
        if count > LOGIN_LIMIT:
            recent = self.store.login_attempts(key, since)
            oldest = datetime.fromisoformat(min(recent))
            wait = max(1, math.ceil((oldest + LOGIN_WINDOW - now).total_seconds()))
            raise AuthError(
                429,
                f"Muitas tentativas. Tente de novo em {math.ceil(wait / 60)} min.",
                "too_many_attempts",
                retry_after=wait,
            )
        user = self.store.user_by_email(email)
        if user is None:
            passwords.burn_time(password)
        if user is None or not passwords.verify_password(user["password_hash"], password):
            raise AuthError(401, GENERIC_LOGIN, "invalid_credentials")
        self.store.clear_login_attempts(key)
        if passwords.needs_rehash(user["password_hash"]):
            self.store.update_password(user["id"], passwords.hash_password(password))
        return self._issue(user)

    # ---------- renovação ----------
    def refresh(self, raw: str) -> dict:
        now = self._now()
        row = self.store.refresh_by_hash(tokens.refresh_hash(raw))
        if row is None or row["revoked_at"]:
            raise AuthError(401, INVALID_REFRESH, "refresh_invalid")
        if row["used_at"] or not self.store.use_refresh(row["id"], self._stamp(now)):
            # Reuso de um refresh já trocado = possível roubo: derruba a família inteira.
            self.store.revoke_family(row["family_id"], self._stamp(now))
            raise AuthError(401, INVALID_REFRESH, "refresh_reused")
        if datetime.fromisoformat(row["expires_at"]) <= now:
            raise AuthError(401, INVALID_REFRESH, "refresh_expired")
        user = self.store.user_by_id(row["user_id"])
        if user is None:
            raise AuthError(401, INVALID_REFRESH, "refresh_invalid")
        return self._issue(user, family_id=row["family_id"])

    def logout(self, raw: str) -> None:
        row = self.store.refresh_by_hash(tokens.refresh_hash(raw))
        if row is not None:
            self.store.revoke_family(row["family_id"], self._stamp())

    # ---------- conta ----------
    def user(self, user_id: str) -> dict | None:
        return self.store.user_by_id(user_id)

    def _verified(self, user_id: str, password: str) -> dict:
        user = self.store.user_by_id(user_id)
        if user is None:
            raise AuthError(401, INVALID_REFRESH, "token_invalid")
        if not passwords.verify_password(user["password_hash"], password):
            raise AuthError(403, "Senha atual incorreta.", "wrong_password")
        return user

    def change_password(
        self, user_id: str, current: str, new: str, keep_refresh: str | None = None
    ) -> None:
        self._verified(user_id, current)
        self._check_password(new)
        self.store.update_password(user_id, passwords.hash_password(new))
        keep = None
        if keep_refresh:
            row = self.store.refresh_by_hash(tokens.refresh_hash(keep_refresh))
            if row is not None and row["user_id"] == user_id:
                keep = row["family_id"]
        self.store.revoke_user_refresh(user_id, self._stamp(), keep_family=keep)

    def verify_password(self, user_id: str, password: str) -> None:
        """Senha do próprio usuário antes de ação destrutiva (spec 043 AC-7): erro → 403."""
        self._verified(user_id, password)

    def delete_account(self, user_id: str, password: str) -> None:
        self._verified(user_id, password)
        self.store.delete_user(user_id)
