"""Access token JWT (HS256, 15 min) e refresh token opaco de 256 bits (spec 042)."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt

ALGORITHM = "HS256"
ACCESS_MINUTES = 15
REFRESH_DAYS = 30
MIN_SECRET_BYTES = 32


class TokenExpired(Exception):
    pass


class TokenInvalid(Exception):
    pass


def check_secret(secret: str) -> str:
    if len((secret or "").encode()) < MIN_SECRET_BYTES:
        raise RuntimeError(
            "AUTH_JWT_SECRET ausente ou curto: defina no .env um segredo aleatório de pelo menos "
            f"{MIN_SECRET_BYTES} bytes, por exemplo com "
            '`python -c "import secrets; print(secrets.token_urlsafe(64))"`.'
        )
    return secret


def issue_access(secret: str, user_id: str, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    claims = {
        "sub": user_id,
        "jti": uuid.uuid4().hex,
        "typ": "access",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ACCESS_MINUTES)).timestamp()),
    }
    return jwt.encode(claims, secret, algorithm=ALGORITHM)


def read_access(secret: str, token: str) -> str:
    """Id do usuário do token; levanta TokenExpired ou TokenInvalid."""
    try:
        claims = jwt.decode(
            token, secret, algorithms=[ALGORITHM], options={"require": ["exp", "sub", "jti"]}
        )
    except jwt.ExpiredSignatureError as exc:
        raise TokenExpired from exc
    except jwt.InvalidTokenError as exc:
        raise TokenInvalid from exc
    if claims.get("typ") != "access":
        raise TokenInvalid
    return str(claims["sub"])


def new_refresh() -> str:
    return secrets.token_urlsafe(32)  # 256 bits


def refresh_hash(raw: str) -> str:
    """O banco guarda só o SHA-256 do refresh token."""
    return hashlib.sha256(raw.encode()).hexdigest()
