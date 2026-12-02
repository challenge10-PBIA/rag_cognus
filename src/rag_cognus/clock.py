"""Relógio do app no fuso do usuário (spec 044 AC-1).

O container da API roda em UTC; sem isso uma sessão às 22h de Brasília cairia no dia seguinte.
`now()` devolve a hora local **sem tzinfo**, no mesmo formato já gravado nos registros.
"""

from __future__ import annotations

import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

DEFAULT_TZ = "America/Sao_Paulo"


def zone() -> ZoneInfo:
    return ZoneInfo(os.getenv("COGNUS_TZ", "").strip() or DEFAULT_TZ)


def now() -> datetime:
    return datetime.now(zone()).replace(tzinfo=None)


def today() -> date:
    return now().date()
