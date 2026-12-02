"""Gamificação (spec 038): XP por sessão, 10 níveis, conquistas e itens do mascote.

Tudo é derivado dos registros de sessão salvos, em ordem cronológica (funções puras): o total é
sempre o mesmo recalculado do zero e nada conta em dobro. Registro: o mesmo do `progress`, mais
`session_id`, `words` (palavras faladas), `pitch` (veredito) e `objection_addressed`.
"""

from __future__ import annotations

from datetime import date, datetime

from rag_cognus import mascot, progress

LEVELS = (
    (0, "Iniciante"),
    (100, "Aprendiz"),
    (250, "Em evolução"),
    (450, "Comunicador"),
    (700, "Articulado"),
    (1000, "Persuasivo"),
    (1400, "Orador"),
    (1900, "Inspirador"),
    (2500, "Mestre da fala"),
    (3200, "Lenda Cognus"),
)
DAILY_LIMIT = 5
MIN_WORDS = 15
MIN_SECONDS = 10
SHORT = "Fala curta demais para pontuar: fale pelo menos 15 palavras."
LIMIT = f"Você já pontuou em {DAILY_LIMIT} sessões hoje. Volte amanhã para ganhar mais XP!"
PITCH_XP = {"compraria": 20, "talvez": 10}


def _day(record: dict) -> date:
    return datetime.fromisoformat(record["created_at"]).date()


def _ordered(records: list[dict]) -> list[dict]:
    return sorted(records, key=lambda r: r["created_at"])


def _item(item_id: str, label: str, xp: int) -> dict:
    return {"id": item_id, "label": label, "xp": xp}


def _session_xp(record: dict, earlier: list[dict], unfrozen=()) -> dict:
    day = _day(record)
    same_day = [r for r in earlier if _day(r) == day]
    words = record.get("words")
    # Palavras faladas são o sinal; o tempo só vale para registros antigos sem contagem.
    too_short = words < MIN_WORDS if words is not None else record["duration_seconds"] < MIN_SECONDS
    if too_short:
        return {"xp": 0, "breakdown": [], "capped": True, "cap_reason": SHORT}
    if len(same_day) >= DAILY_LIMIT:
        return {"xp": 0, "breakdown": [], "capped": True, "cap_reason": LIMIT}
    items = [
        _item("base", "Sessão concluída", 10),
        _item("qualidade", "Qualidade da fala", round(record["index"] / 5)),
    ]
    if not same_day:
        items.append(_item("primeira_do_dia", "Primeira sessão do dia", 10))
    streak = progress.streak([*earlier, record], day, unfrozen)  # spec 044 D8
    if streak >= 2:
        items.append(_item("sequencia", f"Sequência de {streak} dias", min(2 * streak, 20)))
    challenge = record.get("challenge_id")
    if challenge and challenge not in {r.get("challenge_id") for r in same_day}:
        items.append(_item("desafio", "Desafio do dia", 15))
    if record.get("pitch") in PITCH_XP:
        items.append(_item("pitch", "Comprador convencido", PITCH_XP[record["pitch"]]))
    if record.get("objection_addressed"):
        items.append(_item("objecao", "Objeção respondida", 15))
    return {
        "xp": sum(i["xp"] for i in items),
        "breakdown": items,
        "capped": False,
        "cap_reason": None,
    }


def ledger(records: list[dict], unfrozen=()) -> list[dict]:
    """XP de cada sessão, em ordem cronológica (dias descongelados contam na sequência)."""
    ordered = _ordered(records)
    return [_session_xp(r, ordered[:i], unfrozen) for i, r in enumerate(ordered)]


def total_xp(records: list[dict], unfrozen=()) -> int:
    return sum(x["xp"] for x in ledger(records, unfrozen))


def level_for(xp: int) -> dict:
    number = max(i for i, (floor, _) in enumerate(LEVELS) if xp >= floor) + 1
    floor, name = LEVELS[number - 1]
    nxt = LEVELS[number][0] if number < len(LEVELS) else None
    progress_ = 1.0 if nxt is None else round((xp - floor) / (nxt - floor), 3)
    return {
        "number": number,
        "name": name,
        "xp_floor": floor,
        "xp_next": nxt,
        "progress": progress_,
    }


def _badge(bid, icon, title, description, value, target) -> dict:
    return {
        "id": bid,
        "icon": icon,
        "title": title,
        "description": description,
        "progress": min(value, target),
        "target": target,
        "unlocked": value >= target,
    }


def badges(records: list[dict], modes: list[str]) -> list[dict]:
    n = len(records)
    best_streak = progress.longest_streak(records) if records else 0
    pillars = [r.get("pillars", {}) for r in records]
    ideal = sum(p.get("pace", 0) >= 100 for p in pillars)
    clean = any(p.get("fillers", 0) >= 95 and p.get("pauses", 0) >= 85 for p in pillars)
    zero = any(p.get("fillers", 0) >= 100 for p in pillars)
    tried = len({r.get("mode") for r in records} & set(modes))
    sold = any(r.get("pitch") == "compraria" for r in records)
    answered = any(r.get("objection_addressed") for r in records)
    lvl = level_for(total_xp(records))["number"]
    return [
        _badge("first_session", "🎙️", "Primeira Sessão", "Grave sua primeira prática.", n, 1),
        _badge("sessions_10", "📈", "Dez Treinos", "Complete 10 sessões.", n, 10),
        _badge("sessions_50", "🏆", "Cinquenta Treinos", "Complete 50 sessões.", n, 50),
        _badge("streak_3", "🔥", "Sequência de 3 Dias", "Treine 3 dias seguidos.", best_streak, 3),
        _badge("streak_7", "🌟", "Semana Completa", "Treine 7 dias seguidos.", best_streak, 7),
        _badge("streak_30", "💎", "Mês de Ouro", "Treine 30 dias seguidos.", best_streak, 30),
        _badge("concise", "⏱️", "Mestre do Ritmo", "3 sessões com ritmo ideal.", ideal, 3),
        _badge(
            "pauses_master",
            "⏸️",
            "Pausas Estratégicas",
            "Pausas boas e quase sem vícios.",
            int(clean),
            1,
        ),
        _badge("zero_fillers", "✨", "Fala Limpa", "Uma sessão sem nenhum vício.", int(zero), 1),
        _badge("all_modes", "🧭", "Explorador", "Experimente todos os modos.", tried, len(modes)),
        _badge(
            "first_sale", "🤝", "Primeira Venda", "Convença o comprador no pitch.", int(sold), 1
        ),
        _badge("objection", "🛡️", "Sem Objeções", "Responda bem a uma objeção.", int(answered), 1),
        _badge("level_5", "🎓", "Nível 5", "Chegue ao nível Articulado.", lvl, 5),
    ]


def items(level: int, opened=None) -> list[dict]:
    """Itens do mascote; os da Chama da Voz (spec 044) liberam ao abrir o baú do marco."""
    opened = set(opened or ())
    return [
        {
            "slot": o["slot"],
            "id": o["id"],
            "label": o["label"],
            "hex": o["hex"],
            "unlock_level": o["unlock_level"],
            "unlock_streak": o.get("unlock_streak"),
            "unlocked": level >= o["unlock_level"]
            and (not o.get("unlock_streak") or o["unlock_streak"] in opened),
        }
        for o in mascot.unlockables()
    ]


def reward_for(records: list[dict], session_id: str, modes: list[str], unfrozen=()) -> dict | None:
    """Recompensa da sessão `session_id`, considerando só as sessões até ela."""
    ordered = _ordered(records)
    position = next((i for i, r in enumerate(ordered) if r.get("session_id") == session_id), None)
    if position is None:
        return None
    upto, before = ordered[: position + 1], ordered[:position]
    gained = ledger(upto, unfrozen)[-1]
    total = total_xp(upto, unfrozen)
    level, previous = level_for(total), level_for(total - gained["xp"])
    had = {b["id"] for b in badges(before, modes) if b["unlocked"]}
    unlocked_items = [
        i
        for i in items(level["number"])
        if not i["unlock_streak"] and previous["number"] < i["unlock_level"] <= level["number"]
    ]
    return {
        "xp_gained": gained["xp"],
        "breakdown": gained["breakdown"],
        "capped": gained["capped"],
        "cap_reason": gained["cap_reason"],
        "total_xp": total,
        "previous_total_xp": total - gained["xp"],
        "level": level,
        "level_up": level["number"] > previous["number"],
        "badges_unlocked": [b for b in badges(upto, modes) if b["unlocked"] and b["id"] not in had],
        "items_unlocked": unlocked_items,
    }


def summary(records: list[dict], today: date, modes: list[str], unfrozen=(), opened=None) -> dict:
    total = total_xp(records, unfrozen)
    level = level_for(total)
    return {
        "total_xp": total,
        "level": level,
        "levels": [
            {"number": i + 1, "name": name, "xp_floor": floor}
            for i, (floor, name) in enumerate(LEVELS)
        ],
        "streak_days": progress.streak(records, today, unfrozen) if records else 0,
        "badges": badges(records, modes),
        "items": items(level["number"], opened),
    }
