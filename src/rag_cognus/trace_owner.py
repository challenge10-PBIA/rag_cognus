"""Dono dos traces do MLflow (spec 043 AC-4): pseudônimo do usuário em cada trace.

A autenticação marca o dono da requisição; cada ponto que cria um trace soma `tags()` às suas
tags. Assim a exclusão (LGPD) acha e apaga todos os traces do titular, não só os das perguntas.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

OWNER: ContextVar[str | None] = ContextVar("cognus_trace_owner", default=None)


def tags() -> dict[str, str]:
    """Tag pseudônima do dono atual, ou {} fora de uma requisição autenticada."""
    owner = OWNER.get()
    if not owner:
        return {}
    from rag_cognus.privacy_purge import trace_user_tags

    return trace_user_tags(owner)


@contextmanager
def owned(user_id: str | None) -> Iterator[None]:
    """Marca o dono num trecho (ex.: thread em segundo plano, que não herda a requisição)."""
    token = OWNER.set(user_id)
    try:
        yield
    finally:
        OWNER.reset(token)
