"""Spec 044: ofensivas "Chama da Voz" (estágios, estados, foguinhos, missões, baús)."""

import json
from datetime import date, datetime, timedelta

import pytest
from _auth_client import TestClient
from test_api import FakeServices, post_session

from rag_cognus import clock, gamification, mascot, progress, streak
from rag_cognus.api.app import create_app

D = date(2026, 12, 10)  # depois do lançamento (STREAK_VALID_SINCE)


def rec(day: date, words=60, minutes=1.0, pace=70, fillers=70, n=0, sid=None):
    return {
        "session_id": sid or f"s{day.isoformat()}-{n}",
        "created_at": f"{day.isoformat()}T10:{n:02d}:00",
        "duration_seconds": minutes * 60,
        "index": 70,
        "words": words,
        "mode": "espontanea",
        "pillars": {"pace": pace, "pauses": 70, "fillers": fillers, "clarity": 70},
    }


def run(end: date, length: int, **kw):
    return [rec(end - timedelta(days=i), **kw) for i in range(length)]


def at(day: date, hour=12, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute)


# ---------- AC-2: dia válido (D4: só a partir do lançamento) ----------
def test_short_speech_counts_only_before_launch():
    old_short = rec(date(2026, 11, 29), words=5)
    new_short = rec(date(2026, 12, 5), words=5)
    assert progress.counts_for_streak(old_short) and not progress.counts_for_streak(new_short)
    assert progress.counts_for_streak(rec(date(2026, 12, 5), words=15))
    legacy = rec(date(2026, 12, 5), minutes=0.5)
    del legacy["words"]
    assert progress.counts_for_streak(legacy)  # sem contagem: 10+ s


def test_sixth_session_of_the_day_still_counts():
    records = [rec(D, n=i) for i in range(6)]
    assert progress.streak(records[5:], D) == 1


def test_progress_streak_ignores_short_new_sessions():
    assert progress.streak([rec(D, words=5)], D) == 0


# ---------- AC-3: estágios ----------
@pytest.mark.parametrize(
    ("days", "stage"),
    [
        (1, "fagulha"),
        (2, "fagulha"),
        (3, "faisca"),
        (6, "faisca"),
        (7, "chama"),
        (14, "fogueira"),
        (30, "azul"),
        (99, "azul"),
        (100, "dourada"),
    ],
)
def test_stages(days, stage):
    assert streak.stage_for(days)["id"] == stage


# ---------- AC-4: estados nas fronteiras ----------
def test_active_and_at_risk():
    records = run(D, 3)
    assert streak.status(records, set(), at(D))["state"] == "ativa"
    nxt = D + timedelta(days=1)
    s = streak.status(records, set(), at(nxt, 23, 59))
    assert (s["state"], s["days"]) == ("em_risco", 3)


def test_frozen_after_one_missed_day_then_out_after_second():
    records = run(D, 5)  # último treino D; dia perdido M = D+1
    frozen = streak.status(records, set(), at(D + timedelta(days=2), 0, 0))
    assert frozen["state"] == "congelada" and frozen["days"] == 5
    assert frozen["unfreeze"]["missed_day"] == (D + timedelta(days=1)).isoformat()
    # D1: sem treino em M+1, o prazo acaba às 00:00 de M+2
    assert frozen["unfreeze"]["deadline"] == at(D + timedelta(days=3), 0).isoformat()
    out = streak.status(records, set(), at(D + timedelta(days=3), 0, 0))
    assert (out["state"], out["days"]) == ("apagada", 0)


def test_training_on_the_day_after_the_gap_keeps_48h():
    records = run(D, 5) + [rec(D + timedelta(days=2))]  # M = D+1 perdido, M+1 treinado
    s = streak.status(records, set(), at(D + timedelta(days=3), 23, 59))
    assert s["state"] == "congelada" and s["days"] == 5
    assert s["unfreeze"]["deadline"] == at(D + timedelta(days=4), 0).isoformat()
    # Prazo do primeiro dia passou; M+2 também ficou sem treino: novo congelamento, 1 dia.
    late = streak.status(records, set(), at(D + timedelta(days=4), 0, 0))
    assert (late["state"], late["days"]) == ("congelada", 1)
    assert late["unfreeze"]["missed_day"] == (D + timedelta(days=3)).isoformat()


def test_unfrozen_day_joins_the_run():
    records = run(D, 5) + [rec(D + timedelta(days=2))]
    s = streak.status(records, {D + timedelta(days=1)}, at(D + timedelta(days=2), 20))
    assert (s["state"], s["days"]) == ("ativa", 7)
    assert progress.streak(records, D + timedelta(days=2), {D + timedelta(days=1)}) == 7


def test_never_trained_is_off():
    s = streak.status([], set(), at(D))
    assert (s["state"], s["days"], s["foguinhos"]) == ("apagada", 0, 0)


# ---------- AC-7/AC-8: foguinhos e missões ----------
def test_foguinhos_per_session_capped_at_three_a_day():
    records = [rec(D, n=i, minutes=0.5) for i in range(5)]  # 2,5 min: sem a missão
    assert streak.balance(records, [], []) == 30


def test_missions_and_perfect_day_pay_once():
    plain = [rec(D, minutes=1.0)]
    assert streak.balance(plain, [], []) == 10
    perfect = [rec(D, minutes=2.0, pace=85, n=0), rec(D, minutes=1.5, fillers=90, n=1)]
    # 2 sessões (+20) + 3 missões (+15) + dia perfeito (+20)
    assert streak.balance(perfect, [], []) == 55
    assert streak.balance(perfect + [rec(D, pace=90, fillers=90, n=2)], [], []) == 65
    missions = streak.missions(perfect, D)
    assert [m["id"] for m in missions] == ["minutos", "ritmo", "vicios"]
    assert all(m["done"] for m in missions)


def test_short_sessions_earn_nothing():
    assert streak.balance([rec(D, words=5)], [], []) == 0


def test_balance_subtracts_unfreezes_and_adds_chests():
    records = run(D, 10)  # 10 dias × 10
    assert streak.balance(records, [{"cost": 50}], [{"foguinhos": 45}]) == 95


def test_balance_is_deterministic():
    records = [rec(D - timedelta(days=i % 4), n=i, pace=80 + i) for i in range(12)]
    assert streak.balance(records, [], []) == streak.balance(list(reversed(records)), [], [])


def test_session_foguinhos_gained():
    records = [rec(D, minutes=3.0, pace=85, fillers=85, sid="a")]
    assert streak.foguinhos_for(records, "a") == 10 + 15 + 20


# ---------- AC-9: baús ----------
def test_chest_draw_is_deterministic_and_in_range():
    a = streak.chest_reward("u-1", 7)
    assert a == streak.chest_reward("u-1", 7) and 40 <= a["foguinhos"] <= 60
    assert a["item"]["id"] == "cachecol_chamas"
    assert streak.chest_reward("u-1", 365)["foguinhos"] == 200


def test_pending_chests_once_in_a_lifetime():
    records = run(D, 8)
    s = streak.status(records, set(), at(D), opened=[])
    assert s["pending_chests"] == [7]
    s = streak.status(records, set(), at(D), opened=[{"milestone": 7}])
    assert s["pending_chests"] == [] and s["next_milestone"]["days"] == 14
    # D6: a chama apagou, voltou a 1 dia: o baú de 7 já aberto não volta
    later = run(D + timedelta(days=30), 1)
    s = streak.status(records + later, set(), at(D + timedelta(days=30)), opened=[{"milestone": 7}])
    assert s["pending_chests"] == []


# ---------- AC-10: itens do mascote por baú ----------
def test_streak_items_lock_until_chest_opened():
    opts = mascot.options(level=10, opened=[])["options"]
    acc = {o["id"]: o for o in opts["accessory"]}
    assert acc["cachecol_chamas"]["locked"] and acc["cachecol_chamas"]["unlock_streak"] == 7
    assert not acc["nenhum"]["locked"]
    opts = mascot.options(level=10, opened=[7])["options"]
    assert not {o["id"]: o for o in opts["accessory"]}["cachecol_chamas"]["locked"]
    assert mascot.locked_item({"accessory": "aura_azul"}, 10, opened=[7]) == (
        "accessory",
        "aura_azul",
        "Abra o baú de 30 dias.",
    )


def test_gamification_items_include_streak_items():
    items = {i["id"]: i for i in gamification.items(10, opened=[])}
    assert items["coroa_chamas"]["unlock_streak"] == 100 and not items["coroa_chamas"]["unlocked"]


# ---------- API (AC-1, 5, 6, 9, 10, 11, 12, 13, 14) ----------
@pytest.fixture
def frozen_clock(monkeypatch):
    now = [at(D, 12)]
    monkeypatch.setattr(clock, "now", lambda: now[0])
    return now


@pytest.fixture
def client(tmp_path, documents, frozen_clock):
    return TestClient(create_app(FakeServices(tmp_path, documents)))


def seed_days(client, now, days):
    """Grava uma sessão (140 palavras do FakeWhisper) em cada um dos `days` dias até hoje."""
    today = now[0]
    for i in reversed(range(days)):
        now[0] = today - timedelta(days=i)
        assert post_session(client).status_code == 201
    now[0] = today


def test_session_created_at_uses_cognus_timezone(monkeypatch):  # AC-1
    from zoneinfo import ZoneInfo

    monkeypatch.undo()
    monkeypatch.setenv("COGNUS_TZ", "America/Sao_Paulo")
    real = datetime.now(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)
    assert abs((clock.now() - real).total_seconds()) < 5
    assert clock.now().tzinfo is None


def test_compose_sets_timezone():  # AC-1
    from pathlib import Path

    import yaml

    api = yaml.safe_load((Path(__file__).parents[1] / "compose.yaml").read_text())["services"][
        "api"
    ]
    assert api["environment"]["TZ"] == "America/Sao_Paulo"


def test_gamification_streak_block(client, frozen_clock):  # AC-12
    empty = client.get("/v1/gamification").json()["streak"]
    assert (empty["state"], empty["days"], empty["foguinhos"]) == ("apagada", 0, 0)
    seed_days(client, frozen_clock, 3)
    block = client.get("/v1/gamification").json()["streak"]
    assert block["state"] == "ativa" and block["days"] == 3 and block["stage"]["id"] == "faisca"
    assert block["foguinhos"] >= 30 and len(block["missions"]) == 3
    assert block["next_milestone"]["days"] == 7 and block["next_milestone"]["chest"] is True


def test_session_reward_has_foguinhos(client):
    reward = post_session(client).json()["reward"]
    assert reward["foguinhos_gained"] >= 10


def test_unfreeze_flow(client, frozen_clock):  # AC-5, AC-6
    seed_days(client, frozen_clock, 6)  # ~60+ foguinhos
    nothing = client.post("/v1/streak/unfreeze")
    assert nothing.status_code == 422 and nothing.json()["code"] == "nothing_frozen"
    frozen_clock[0] += timedelta(days=2)  # perdeu ontem
    assert client.get("/v1/gamification").json()["streak"]["state"] == "congelada"
    before = client.get("/v1/gamification").json()["streak"]["foguinhos"]
    ok = client.post("/v1/streak/unfreeze")
    assert ok.status_code == 200, ok.text
    s = ok.json()["streak"]
    assert s["state"] == "em_risco" and s["days"] == 7 and s["foguinhos"] == before - 50
    again = client.post("/v1/streak/unfreeze")
    assert again.json()["code"] == "nothing_frozen"


def test_unfreeze_errors(client, frozen_clock):  # AC-6
    seed_days(client, frozen_clock, 2)  # ~20 foguinhos
    frozen_clock[0] += timedelta(days=2)
    poor = client.post("/v1/streak/unfreeze")
    assert poor.status_code == 422 and poor.json()["code"] == "insufficient_balance"
    assert "foguinhos" in poor.json()["detail"]
    frozen_clock[0] += timedelta(days=5)
    late = client.post("/v1/streak/unfreeze")
    assert late.json()["code"] in {"deadline_passed", "nothing_frozen"}


def test_chest_open_flow(client, frozen_clock):  # AC-9, AC-10
    seed_days(client, frozen_clock, 7)
    assert client.get("/v1/gamification").json()["streak"]["pending_chests"] == [7]
    assert client.post("/v1/streak/chests/14/open").status_code == 422
    assert client.post("/v1/streak/chests/8/open").status_code == 404
    before = client.get("/v1/gamification").json()["streak"]["foguinhos"]
    out = client.post("/v1/streak/chests/7/open")
    assert out.status_code == 200, out.text
    body = out.json()
    assert 40 <= body["foguinhos"] <= 60 and body["item"]["id"] == "cachecol_chamas"
    assert body["streak"]["foguinhos"] == before + body["foguinhos"]
    assert client.post("/v1/streak/chests/7/open").status_code == 409
    opts = client.get("/v1/profile/mascot/options").json()["options"]
    assert not {o["id"]: o for o in opts["accessory"]}["cachecol_chamas"]["locked"]
    profile = {"name": "Ana", "daily_goal_minutes": 10}
    locked = {
        "figure": "masculino",
        "skin": "pele_3",
        "headwear": "gorro",
        "headwear_color": "petroleo",
        "shirt": "menta",
        "accessory": "aura_azul",
    }
    bad = client.put("/v1/profile", json=profile | {"mascot": locked})
    assert bad.status_code == 422 and "baú de 30 dias" in bad.json()["detail"]
    good = client.put(
        "/v1/profile", json=profile | {"mascot": locked | {"accessory": "cachecol_chamas"}}
    )
    assert good.status_code == 200 and good.json()["mascot"]["accessory"] == "cachecol_chamas"


def test_old_mascot_body_without_accessory_still_works(client):
    body = {
        "name": "Ana",
        "daily_goal_minutes": 10,
        "mascot": {
            "skin": "pele_3",
            "headwear": "gorro",
            "headwear_color": "petroleo",
            "shirt": "menta",
        },
    }
    out = client.put("/v1/profile", json=body)
    assert out.status_code == 200 and out.json()["mascot"]["accessory"] == "nenhum"


def test_calendar(client, frozen_clock):  # AC-11
    seed_days(client, frozen_clock, 2)
    month = client.get("/v1/streak/calendar", params={"month": "2026-12"}).json()
    days = {d["date"]: d for d in month["days"]}
    assert len(days) == 31 and days["2026-12-10"]["trained"] and days["2026-12-09"]["trained"]
    assert not days["2026-12-08"]["trained"] and not days["2026-12-10"]["unfrozen"]
    assert client.get("/v1/streak/calendar", params={"month": "dez"}).status_code == 422


def test_users_are_isolated(tmp_path, documents, frozen_clock):  # AC-13
    services = FakeServices(tmp_path, documents)
    a = TestClient(create_app(services))
    seed_days(a, frozen_clock, 7)
    b = TestClient(create_app(services), email="bia@exemplo.com")
    block = b.get("/v1/gamification").json()["streak"]
    assert (block["days"], block["foguinhos"], block["pending_chests"]) == (0, 0, [])


def test_lgpd_export_and_delete(client, frozen_clock):  # AC-14
    seed_days(client, frozen_clock, 7)
    client.post("/v1/streak/chests/7/open")
    export = client.get("/v1/me/export").json()
    assert [c["milestone"] for c in export["streak"]["chests"]] == [7]
    assert "unfreezes" in export["streak"]
    deleted = client.request("DELETE", "/v1/me/data", json={"password": client.password})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"]["chests"] == 1
    block = client.get("/v1/gamification").json()["streak"]
    assert block["foguinhos"] == 0 and block["pending_chests"] == []
    assert json.dumps(block)  # sem erro de serialização


@pytest.mark.postgres
def test_postgres_streak_tables(tmp_path, pg_url):  # AC-13, AC-14 no Postgres real
    from rag_cognus.api.store import PostgresStore

    store = PostgresStore(tmp_path, pg_url)
    try:
        ids = []
        for n in range(2):
            uid = f"0b7a2f6e-1111-4222-8333-94445555666{n}"
            store.create_user(
                {
                    "id": uid,
                    "email": f"u{n}@x.com",
                    "name": "U",
                    "password_hash": "h",
                    "created_at": "2026-12-01T10:00:00",
                    "privacy_version": 1,
                }
            )
            ids.append(uid)
        a, b = store.for_user(ids[0]), store.for_user(ids[1])
        assert a.add_unfreeze("2026-12-05", "2026-12-06T10:00:00", 50)
        assert not a.add_unfreeze("2026-12-05", "2026-12-06T11:00:00", 50)
        assert a.add_chest(7, "2026-12-07T10:00:00", 45, "cachecol_chamas")
        assert not a.add_chest(7, "2026-12-07T10:01:00", 45, "cachecol_chamas")
        assert [u["day"] for u in a.unfreezes()] == ["2026-12-05"]
        assert b.unfreezes() == [] and b.chests_opened() == []
        counts = store.delete_user_data(ids[0])
        assert (counts["unfreezes"], counts["chests"]) == (1, 1)
        assert a.unfreezes() == [] and a.chests_opened() == []
    finally:
        store.close()
