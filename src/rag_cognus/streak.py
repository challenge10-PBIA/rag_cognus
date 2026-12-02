"""Ofensivas "Chama da Voz" (spec 044): estágios, estados, foguinhos, missões e baús.

Funções puras sobre os registros de sessão (como o XP da spec 038). Só os gastos
(`unfreezes`) e os baús abertos (`chests_opened`) vêm de tabelas, passados como listas.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import date, datetime, timedelta

from rag_cognus import mascot
from rag_cognus.progress import _day, is_valid, streak_days

STAGES = (
    (1, "fagulha", "Fagulha"),
    (3, "faisca", "Faísca"),
    (7, "chama", "Chama"),
    (14, "fogueira", "Fogueira"),
    (30, "azul", "Azul"),
    (100, "dourada", "Dourada"),
)
MILESTONES = (7, 14, 30, 60, 100, 365)
CHEST_RANGES = {
    7: (40, 60),
    14: (50, 80),
    30: (80, 120),
    60: (100, 150),
    100: (150, 200),
    365: (200, 200),
}
UNFREEZE_COST = 50
PER_SESSION, SESSIONS_PER_DAY, PER_MISSION, PERFECT_DAY = 10, 3, 5, 20
MISSIONS = (
    ("minutos", "Falar 3 minutos no dia", 3),
    ("ritmo", "Ritmo 80+ numa sessão", 80),
    ("vicios", "Vícios 80+ numa sessão", 80),
)


def stage_for(days: int) -> dict:
    """Estágio da chama; com 0 dias, o primeiro (a chama ainda não acendeu)."""
    chosen = STAGES[0]
    for stage in STAGES:
        if days >= stage[0]:
            chosen = stage
    return {"id": chosen[1], "label": chosen[2], "min_days": chosen[0]}


# ---------- missões e foguinhos ----------
def _by_day(records: list[dict]) -> dict[date, list[dict]]:
    days: dict[date, list[dict]] = defaultdict(list)
    for r in sorted(records, key=lambda r: r["created_at"]):
        if is_valid(r):
            days[_day(r)].append(r)
    return days


def _mission_progress(day_records: list[dict]) -> dict[str, float]:
    pillars = [r.get("pillars") or {} for r in day_records]
    return {
        "minutos": round(sum(r["duration_seconds"] for r in day_records) / 60, 1),
        "ritmo": max((p.get("pace", 0) for p in pillars), default=0),
        "vicios": max((p.get("fillers", 0) for p in pillars), default=0),
    }


def _day_earnings(day_records: list[dict]) -> int:
    done = sum(_mission_progress(day_records)[mid] >= target for mid, _label, target in MISSIONS)
    sessions = min(len(day_records), SESSIONS_PER_DAY) * PER_SESSION
    return sessions + done * PER_MISSION + (PERFECT_DAY if done == len(MISSIONS) else 0)


def earned(records: list[dict]) -> int:
    return sum(_day_earnings(day) for day in _by_day(records).values())


def balance(records: list[dict], unfreezes: list[dict], chests: list[dict]) -> int:
    total = earned(records) + sum(c.get("foguinhos", 0) for c in chests)
    return max(0, total - sum(u.get("cost", UNFREEZE_COST) for u in unfreezes))


def foguinhos_for(records: list[dict], session_id: str) -> int:
    """Foguinhos que esta sessão rendeu (sessão + missões + dia perfeito que ela completou)."""
    target = next((r for r in records if r.get("session_id") == session_id), None)
    if target is None or not is_valid(target):
        return 0
    same_day = _by_day(records).get(_day(target), [])
    upto = [r for r in same_day if r["created_at"] <= target["created_at"]]
    before = [r for r in upto if r.get("session_id") != session_id]
    return _day_earnings(upto) - _day_earnings(before)


def missions(records: list[dict], today: date) -> list[dict]:
    day = _by_day(records).get(today, [])
    progress = _mission_progress(day)
    return [
        {
            "id": mid,
            "label": label,
            "target": target,
            "progress": progress[mid],
            "done": progress[mid] >= target,
        }
        for mid, label, target in MISSIONS
    ]


# ---------- baús ----------
def chest_reward(user_id: str, milestone: int) -> dict:
    """Sorteio determinístico: mesmo usuário e marco, mesmo resultado (AC-9)."""
    low, high = CHEST_RANGES[milestone]
    seed = int(hashlib.sha256(f"{user_id}:{milestone}".encode()).hexdigest(), 16)
    return {"foguinhos": low + seed % (high - low + 1), "item": mascot.streak_item(milestone)}


# ---------- estado ----------
def _run_end(days: set[date], end: date) -> int:
    count, current = 0, end
    while current in days:
        count += 1
        current -= timedelta(days=1)
    return count


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day)


def _frozen_gap(days: set[date], today: date) -> tuple[date, datetime] | None:
    """Dia perdido ainda descongelável e o prazo (D1: dois dias perdidos seguidos apagam).

    O dia perdido M fica entre dois treinos (ou é ontem, com anteontem treinado). Prazo:
    00:00 de M+3 se treinou em M+1; senão 00:00 de M+2.
    """
    if today in days or today - timedelta(days=1) in days:
        end = today if today in days else today - timedelta(days=1)
        start = end - timedelta(days=_run_end(days, end) - 1)
        missed = start - timedelta(days=1)
        if missed - timedelta(days=1) not in days:
            return None
        return missed, _midnight(missed + timedelta(days=3))
    missed = today - timedelta(days=1)
    if missed - timedelta(days=1) in days:
        return missed, _midnight(missed + timedelta(days=2))
    return None


def status(
    records: list[dict],
    unfrozen: set[date],
    now: datetime,
    *,
    unfreezes: list[dict] | None = None,
    opened: list[dict] | None = None,
) -> dict:
    today = now.date()
    days = streak_days(records, unfrozen)
    opened = opened or []
    gap = _frozen_gap(days, today)
    if gap and now < gap[1]:
        missed, deadline = gap
        state, count = "congelada", _run_end(days, missed - timedelta(days=1))
    else:
        missed = deadline = None
        if today in days:
            state, count = "ativa", _run_end(days, today)
        elif today - timedelta(days=1) in days:
            state, count = "em_risco", _run_end(days, today - timedelta(days=1))
        else:
            state, count = "apagada", 0
    foguinhos = balance(records, unfreezes or [], opened)
    longest = _longest(days)
    opened_set = {c["milestone"] for c in opened}
    milestones = [
        {
            "days": m,
            "stage_id": next((s[1] for s in STAGES if s[0] == m), None),
            "chest": True,
            "reached": longest >= m,
            "opened": m in opened_set,
        }
        for m in MILESTONES
    ]
    stage_marks = [s for s in STAGES if s[0] >= 3 and s[0] not in MILESTONES]
    for first, sid, _label in stage_marks:
        milestones.append(
            {
                "days": first,
                "stage_id": sid,
                "chest": False,
                "reached": longest >= first,
                "opened": False,
            }
        )
    milestones.sort(key=lambda m: m["days"])
    upcoming = next((m for m in milestones if m["days"] > count), None)
    today_missions = missions(records, today)
    return {
        "days": count,
        "stage": stage_for(count),
        "state": state,
        "foguinhos": foguinhos,
        "unfreeze": {
            "cost": UNFREEZE_COST,
            "deadline": deadline.isoformat() if deadline else None,
            "missed_day": missed.isoformat() if missed else None,
            "affordable": foguinhos >= UNFREEZE_COST,
        },
        "missions": today_missions,
        "perfect_today": all(m["done"] for m in today_missions),
        "next_milestone": (
            {
                "days": upcoming["days"],
                "stage_id": upcoming["stage_id"],
                "chest": upcoming["chest"],
                "remaining": upcoming["days"] - count,
            }
            if upcoming
            else None
        ),
        "pending_chests": [
            m["days"] for m in milestones if m["chest"] and m["reached"] and not m["opened"]
        ],
        "milestones": milestones,
    }


def _longest(days: set[date]) -> int:
    best = run = 0
    previous = None
    for day in sorted(days):
        run = run + 1 if previous and day - previous == timedelta(days=1) else 1
        best, previous = max(best, run), day
    return best


def calendar(records: list[dict], unfrozen: set[date], year: int, month: int) -> list[dict]:
    first = date(year, month, 1)
    nxt = date(year + month // 12, month % 12 + 1, 1)
    trained = streak_days(records)  # mesma regra da sequência (D4)
    valid_days = _by_day(records)
    out, day = [], first
    while day < nxt:
        out.append(
            {
                "date": day.isoformat(),
                "trained": day in trained,
                "unfrozen": day in unfrozen,
                "perfect": all(m["done"] for m in missions(records, day))
                if day in valid_days
                else False,
            }
        )
        day += timedelta(days=1)
    return out


def expired_gap(records: list[dict], unfrozen: set[date], now: datetime) -> bool:
    """A chama apagou há pouco por prazo vencido (para a mensagem do 422 de descongelar)."""
    days = streak_days(records, unfrozen)
    past = [d for d in days if d <= now.date()]
    if not past:
        return False
    gap = (now.date() - max(past)).days
    return 3 <= gap <= 7
