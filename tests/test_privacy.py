"""Spec 043 (LGPD): baixar dados, apagar dados, excluir conta e auditoria mínima."""

import hashlib
import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from rag_cognus.api.app import Services, create_app
from rag_cognus.config import Settings

SECRET = "p" * 48
GOOD = "senha-boa-123"


class PrivacyServices(Services):
    """Ganchos de purga externos (MLflow e base legada) trocados por gravadores."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.purged = []

    def purge_ml(self, user_id):
        self.purged.append(("ml", user_id))
        return {"asks": 2, "mlflow_traces": 2, "mlflow_records": 2}

    def purge_legacy(self, user_id):
        self.purged.append(("legacy", user_id))
        return {"files": 0}


@pytest.fixture
def setup(tmp_path):
    services = PrivacyServices(replace(Settings(), auth_jwt_secret=SECRET), data_dir=tmp_path)
    return TestClient(create_app(services)), services


def register(client, email):
    body = {"name": email[:3], "email": email, "password": GOOD, "accept_privacy": True}
    out = client.post("/v1/auth/register", json=body | {"privacy_version": 1}).json()
    return out, {"Authorization": f"Bearer {out['access_token']}"}


def seed(services, user_id, tag):
    mine = services.store.for_user(user_id)
    result = {
        "session_id": f"s-{tag}",
        "created_at": "2026-11-29T10:00:00",
        "mode": "espontanea",
        "mode_label": "Prática Espontânea",
        "duration_seconds": 30.0,
        "index": 70,
        "headline": "Sessão em evolução",
        "pillars": {},
        "transcript": [{"word": tag}],
    }
    record = {
        "session_id": f"s-{tag}",
        "created_at": "2026-11-29T10:00:00",
        "duration_seconds": 30.0,
        "index": 70,
        "mode": "espontanea",
        "words": 40,
        "pillars": {"pace": 70, "pauses": 70, "fillers": 70, "clarity": 70},
    }
    mine.save_session(result, record, b"RIFF-audio")
    mine.add_habit("2026-11-29T10:00:00", f"hábito {tag}", None)
    mine.set_state("onboarding", {"completed_version": 2})


def test_export_has_only_my_data_and_no_secrets(setup):  # AC-1
    client, services = setup
    a, ha = register(client, "ana@exemplo.com")
    b, _ = register(client, "bia@exemplo.com")
    seed(services, a["user"]["id"], "ana")
    seed(services, b["user"]["id"], "bia")
    out = client.get("/v1/me/export", headers=ha)
    assert out.status_code == 200
    body = out.json()
    assert body["user"]["email"] == "ana@exemplo.com" and body["exported_at"]
    assert [s["session_id"] for s in body["sessions"]] == ["s-ana"]
    assert body["sessions"][0]["audio"] == "s-ana.wav"
    assert [h["text"] for h in body["habits"]] == ["hábito ana"]
    assert body["gamification"]["total_xp"] > 0
    dumped = json.dumps(body)
    assert "bia" not in dumped and "password" not in dumped and "argon2" not in dumped


def test_delete_data_keeps_account_and_resets_progress(setup):  # AC-2, AC-6
    client, services = setup
    a, ha = register(client, "ana@exemplo.com")
    uid = a["user"]["id"]
    seed(services, uid, "ana")
    wrong = client.request("DELETE", "/v1/me/data", headers=ha, json={"password": "errada-123"})
    assert wrong.status_code == 403 and len(client.get("/v1/sessions", headers=ha).json()) == 1
    out = client.request("DELETE", "/v1/me/data", headers=ha, json={"password": GOOD})
    assert out.status_code == 200
    deleted = out.json()["deleted"]
    assert (deleted["sessions"], deleted["audios"], deleted["habits"]) == (1, 1, 1)
    assert deleted["asks"] == 2 and deleted["mlflow_traces"] == 2 and out.json()["deleted_at"]
    assert ("ml", uid) in services.purged and ("legacy", uid) in services.purged
    assert client.get("/v1/sessions", headers=ha).json() == []
    assert client.get("/v1/gamification", headers=ha).json()["total_xp"] == 0
    assert client.get("/v1/auth/me", headers=ha).status_code == 200  # a conta continua
    assert client.get("/v1/onboarding", headers=ha).json()["needed"] is False  # preferências ficam
    logged = services.store.deletion_log()
    assert logged[-1]["scope"] == "data" and logged[-1]["counts"]["sessions"] == 1
    assert logged[-1]["user_hash"] == hashlib.sha256(uid.encode()).hexdigest()
    assert "ana@exemplo.com" not in json.dumps(logged)


def test_delete_account_removes_everything_and_frees_the_email(setup):  # AC-3, AC-6, AC-7
    client, services = setup
    a, ha = register(client, "ana@exemplo.com")
    uid = a["user"]["id"]
    seed(services, uid, "ana")
    assert client.request("DELETE", "/v1/auth/me", json={"password": GOOD}).status_code == 401
    out = client.request("DELETE", "/v1/auth/me", headers=ha, json={"password": GOOD})
    assert out.status_code == 200
    assert out.json()["account"] is True and out.json()["deleted"]["sessions"] == 1
    assert not (services.store.folder / "sessions" / uid).exists()
    relog = client.post("/v1/auth/login", json={"email": "ana@exemplo.com", "password": GOOD})
    assert relog.status_code == 401
    refresh = client.post("/v1/auth/refresh", json={"refresh_token": a["refresh_token"]})
    assert refresh.status_code == 401
    again, _ = register(client, "ana@exemplo.com")
    assert again["user"]["id"] != uid
    assert services.store.deletion_log()[-1]["scope"] == "account"


@pytest.mark.postgres
def test_postgres_delete_data_export_and_log(tmp_path, pg_url):  # AC-1, AC-2, AC-6 no Postgres
    from rag_cognus.api.store import PostgresStore

    store = PostgresStore(tmp_path, pg_url)
    try:
        uid = "0b7a2f6e-1111-4222-8333-944455556666"
        store.create_user(
            {
                "id": uid,
                "email": "pg@exemplo.com",
                "name": "Pg",
                "password_hash": "hash",
                "created_at": "2026-11-29T10:00:00",
                "privacy_version": 1,
            }
        )
        services = PrivacyServices.__new__(PrivacyServices)
        services.store, services.purged = store, []
        seed(services, uid, "pg")
        from rag_cognus import privacy

        assert [
            s["session_id"] for s in privacy.export(services, store.user_by_id(uid), [])["sessions"]
        ] == ["s-pg"]
        out = privacy.delete(services, uid, account=False)
        assert out["deleted"]["sessions"] == 1 and out["deleted"]["habits"] == 1
        assert store.for_user(uid).sessions() == [] and store.user_by_id(uid) is not None
        assert store.for_user(uid).state("onboarding") == {"completed_version": 2}
        assert store.deletion_log()[-1]["scope"] == "data"
    finally:
        store.close()


# ---------- spec 043 AC-4: traces do MLflow com dono (pseudônimo) ----------
def test_trace_owner_tags_follow_the_request_user(monkeypatch):
    from langchain_core.runnables import RunnableLambda

    from rag_cognus import trace_owner
    from rag_cognus.chain import RagPipeline
    from rag_cognus.privacy_purge import trace_user_tags

    assert trace_owner.tags() == {}  # fora de requisição: sem dono, sem tag
    seen = []
    monkeypatch.setattr(
        "rag_cognus.chain.mlflow.update_current_trace", lambda **kw: seen.append(kw)
    )
    with trace_owner.owned("u-123"):
        assert trace_owner.tags() == trace_user_tags("u-123")
        RagPipeline(None, Settings(), small_talk_chat=RunnableLambda(lambda _: "x")).predict("oi")
    merged = {k: v for call in seen for k, v in (call.get("tags") or {}).items()}
    assert trace_user_tags("u-123").items() <= merged.items()
    assert trace_owner.tags() == {}


def test_auth_middleware_sets_the_trace_owner(setup):
    from rag_cognus import trace_owner

    client, services = setup
    out, headers = register(client, "ana@exemplo.com")
    seen = {}

    @client.app.get("/v1/_teste_dono")
    def probe():
        seen["tags"] = trace_owner.tags()
        return {}

    client.get("/v1/_teste_dono", headers=headers)
    from rag_cognus.privacy_purge import trace_user_tags

    assert seen["tags"] == trace_user_tags(out["user"]["id"])
