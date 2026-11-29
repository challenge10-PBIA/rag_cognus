"""Spec 038: XP, níveis, conquistas e itens do mascote (funções puras)."""

from datetime import date

from rag_cognus import gamification as g
from rag_cognus import mascot

MODES = ["daily_pitch", "espontanea", "pitch_venda"]


def rec(day, n=0, index=60, **extra):
    return {
        "session_id": f"s{day}-{n}",
        "created_at": f"2026-11-{day:02d}T10:{n:02d}:00",
        "duration_seconds": 40.0,
        "words": 90,
        "index": index,
        "challenge_id": None,
        "mode": "espontanea",
        "pillars": {"pace": 80, "pauses": 70, "fillers": 60, "clarity": 75},
    } | extra


def ids(breakdown):
    return {b["id"]: b["xp"] for b in breakdown}


def test_first_session_xp_breakdown():  # AC-1
    out = g.ledger([rec(10, index=60)])[0]
    assert ids(out["breakdown"]) == {"base": 10, "qualidade": 12, "primeira_do_dia": 10}
    assert out["xp"] == 32 and out["capped"] is False


def test_streak_challenge_and_first_of_day():  # AC-1
    records = [
        rec(10),
        rec(11),
        rec(12, challenge_id="pauses"),
        rec(12, n=1, challenge_id="pauses"),
    ]
    third, fourth = g.ledger(records)[2:]
    assert ids(third["breakdown"]) == {
        "base": 10,
        "qualidade": 12,
        "primeira_do_dia": 10,
        "sequencia": 6,
        "desafio": 15,
    }
    labels = {b["id"]: b["label"] for b in third["breakdown"]}
    assert labels["sequencia"] == "Sequência de 3 dias"
    assert "primeira_do_dia" not in ids(fourth["breakdown"])
    assert "desafio" not in ids(fourth["breakdown"])  # mesmo desafio já pontuou hoje


def test_streak_bonus_is_capped():  # AC-1
    records = [rec(d) for d in range(1, 16)]
    assert ids(g.ledger(records)[-1]["breakdown"])["sequencia"] == 20


def test_short_speech_and_daily_limit_give_zero():  # AC-2
    short = g.ledger([rec(10, words=8)])[0]
    assert short["xp"] == 0 and short["capped"] and "curta" in short["cap_reason"]
    day = [rec(10, n=i) for i in range(6)]
    sixth = g.ledger(day)[-1]
    assert sixth["xp"] == 0 and sixth["capped"] and "5 sessões" in sixth["cap_reason"]


def test_old_records_without_words_still_score():  # AC-6
    old = rec(10)
    del old["words"]
    assert g.ledger([old])[0]["xp"] > 0


def test_pitch_and_objection_bonus():  # AC-3
    sold = rec(10, mode="pitch_venda", pitch="compraria")
    maybe = rec(10, n=1, mode="pitch_venda", pitch="talvez")
    answered = rec(10, n=2, mode="pitch_venda", objection_addressed=True)
    a, b, c = g.ledger([sold, maybe, answered])
    assert ids(a["breakdown"])["pitch"] == 20 and ids(b["breakdown"])["pitch"] == 10
    assert ids(c["breakdown"])["objecao"] == 15


def test_levels():  # AC-4
    assert g.level_for(0) == {
        "number": 1,
        "name": "Iniciante",
        "xp_floor": 0,
        "xp_next": 100,
        "progress": 0.0,
    }
    lv = g.level_for(175)
    assert (lv["number"], lv["name"], lv["xp_next"], lv["progress"]) == (2, "Aprendiz", 250, 0.5)
    top = g.level_for(99999)
    assert top["number"] == 10 and top["xp_next"] is None and top["progress"] == 1.0


def test_reward_for_session_reports_level_up_badges_and_items():  # AC-1
    records = [rec(d, index=100) for d in range(1, 4)]  # 3 dias seguidos
    reward = g.reward_for(records, "s3-0", MODES)
    assert reward["xp_gained"] == g.ledger(records)[-1]["xp"]
    assert reward["total_xp"] == sum(x["xp"] for x in g.ledger(records))
    assert "streak_3" in {b["id"] for b in reward["badges_unlocked"]}
    assert "first_session" not in {b["id"] for b in reward["badges_unlocked"]}
    first = g.reward_for(records[:1], "s1-0", MODES)
    assert [b["id"] for b in first["badges_unlocked"]] == ["first_session"]


def test_level_up_unlocks_mascot_items():  # AC-1/AC-5
    records = [rec(d, index=100) for d in range(1, 6)]  # ~50 XP por dia
    levels = [g.reward_for(records[: i + 1], r["session_id"], MODES) for i, r in enumerate(records)]
    up = next(r for r in levels if r["level_up"])
    assert up["level"]["number"] == 2
    assert {(i["slot"], i["id"]) for i in up["items_unlocked"]} == {("headwear", "headset")}


def test_total_is_deterministic():  # AC-6
    records = [rec(d, n=n) for d in range(1, 5) for n in range(2)]
    assert g.total_xp(records) == g.total_xp(list(reversed(records)))


def test_summary_lists_badges_with_progress_and_items():  # AC-4
    records = [rec(1), rec(2)]
    body = g.summary(records, date(2026, 11, 2), MODES)
    assert len(body["levels"]) == 10 and body["streak_days"] == 2
    badge = {b["id"]: b for b in body["badges"]}
    assert badge["streak_3"]["progress"] == 2 and badge["streak_3"]["target"] == 3
    assert badge["first_session"]["unlocked"] and not badge["first_sale"]["unlocked"]
    assert badge["all_modes"]["target"] == len(MODES)
    items = {i["id"]: i for i in body["items"]}
    assert items["headset"]["unlock_level"] == 2 and items["coroa"]["unlock_level"] == 9
    assert all({"slot", "label", "hex", "unlocked"} <= set(i) for i in body["items"])


def test_mascot_options_mark_locked_items():  # AC-5
    opts = mascot.options(level=1)["options"]
    headwear = {o["id"]: o for o in opts["headwear"]}
    assert headwear["gorro"]["locked"] is False and headwear["gorro"]["unlock_level"] == 0
    assert headwear["coroa"]["locked"] is True and headwear["coroa"]["unlock_level"] == 9
    assert all(not o["locked"] for o in opts["skin"] + opts["figure"])
    assert mascot.locked_item({"headwear": "coroa", "shirt": "petroleo"}, level=3) == (
        "headwear",
        "coroa",
        9,
    )
    assert mascot.locked_item({"headwear": "coroa"}, level=9) is None
