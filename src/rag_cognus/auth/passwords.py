"""Senhas em Argon2id (spec 042). Nunca registre a senha em log, trace ou MLflow."""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

# Padrão do argon2-cffi = perfil RFC 9106 de baixa memória (64 MiB, t=3, p=4), acima do OWASP.
_HASHER = PasswordHasher()
MIN_LENGTH = 8
MAX_LENGTH = 256  # evita hash caro de entradas gigantes
_DUMMY: list[str] = []


def password_problems(password: str) -> list[str]:
    """Regras que faltam, em português; lista vazia = senha aceita."""
    problems = []
    if len(password) < MIN_LENGTH:
        problems.append(f"A senha precisa ter pelo menos {MIN_LENGTH} caracteres.")
    if len(password) > MAX_LENGTH:
        problems.append(f"A senha pode ter no máximo {MAX_LENGTH} caracteres.")
    if not any(c.isalpha() for c in password):
        problems.append("A senha precisa ter pelo menos uma letra.")
    if not any(c.isdigit() for c in password):
        problems.append("A senha precisa ter pelo menos um número.")
    return problems


def hash_password(password: str) -> str:
    return _HASHER.hash(password)


def verify_password(hashed: str, password: str) -> bool:
    try:
        return _HASHER.verify(hashed, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(hashed: str) -> bool:
    try:
        return _HASHER.check_needs_rehash(hashed)
    except InvalidHashError:
        return False


def burn_time(password: str) -> None:
    """E-mail inexistente custa o mesmo que senha errada (não revela quem tem conta)."""
    if not _DUMMY:
        _DUMMY.append(_HASHER.hash("senha-que-ninguem-usa-0"))
    verify_password(_DUMMY[0], password)
