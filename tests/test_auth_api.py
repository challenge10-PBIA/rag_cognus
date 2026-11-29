"""Spec 042: rotas /v1/auth/*, token em todas as rotas e isolamento por usuário na API."""

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from rag_cognus.api.app import Services, create_app
from rag_cognus.auth import tokens
from rag_cognus.config import Settings

SECRET = "t" * 48
GOOD = "senha-boa-123"


def app_for(tmp_path, secret=SECRET):
    return create_app(Services(replace(Settings(), auth_jwt_secret=secret), data_dir=tmp_path))


@pytest.fixture
def client(tmp_path):
    return TestClient(app_for(tmp_path))


def register(client, email="ana@exemplo.com", password=GOOD, name="Ana"):
    body = {
        "name": name,
        "email": email,
        "password": password,
        "accept_privacy": True,
        "privacy_version": 1,
    }
    return client.post("/v1/auth/register", json=body)


def bearer(out) -> dict:
    return {"Authorization": f"Bearer {out['access_token']}"}


def test_register_login_me(client):  # AC-1, AC-2
    created = register(client)
    assert created.status_code == 201
    out = created.json()
    assert out["user"]["email"] == "ana@exemplo.com" and out["expires_in"] == 900
    assert set(out["user"]) == {"id", "name", "email", "created_at"}
    me = client.get("/v1/auth/me", headers=bearer(out))
    assert me.json()["user"]["id"] == out["user"]["id"]
    logged = client.post("/v1/auth/login", json={"email": "ANA@exemplo.com", "password": GOOD})
    assert logged.status_code == 200 and logged.json()["refresh_token"]


def test_register_errors(client):  # AC-1
    register(client)
    assert register(client).status_code == 409
    weak = register(client, email="b@x.com", password="somenteletras")
    assert weak.status_code == 422 and "número" in weak.json()["detail"]
    body = {"name": "B", "email": "c@x.com", "password": GOOD, "accept_privacy": False}
    assert client.post("/v1/auth/register", json=body | {"privacy_version": 1}).status_code == 422


def test_login_errors_are_generic_and_rate_limited(client):  # AC-2, AC-3
    register(client)
    unknown = client.post("/v1/auth/login", json={"email": "x@x.com", "password": GOOD})
    wrong = client.post("/v1/auth/login", json={"email": "ana@exemplo.com", "password": "x1x1x1x1"})
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json()["detail"] == wrong.json()["detail"]
    for _ in range(4):
        client.post("/v1/auth/login", json={"email": "ana@exemplo.com", "password": "x1x1x1x1"})
    limited = client.post("/v1/auth/login", json={"email": "ana@exemplo.com", "password": GOOD})
    assert limited.status_code == 429
    assert limited.json()["retry_after"] > 0 and limited.headers["Retry-After"]


def test_refresh_rotation_and_reuse(client):  # AC-4
    first = register(client).json()
    second = client.post("/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert second.status_code == 200
    reused = client.post("/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert reused.status_code == 401
    again = client.post("/v1/auth/refresh", json={"refresh_token": second.json()["refresh_token"]})
    assert again.status_code == 401


PROTECTED = [
    ("get", "/v1/profile"),
    ("get", "/v1/sessions"),
    ("get", "/v1/sessions/x/audio"),
    ("get", "/v1/home"),
    ("get", "/v1/progress"),
    ("get", "/v1/habits"),
    ("get", "/v1/gamification"),
    ("get", "/v1/mascot/settings"),
    ("get", "/v1/onboarding"),
    ("put", "/v1/privacy"),
    ("get", "/v1/ask/x/evaluation"),
    ("get", "/v1/auth/me"),
]


@pytest.mark.parametrize(("method", "path"), PROTECTED)
def test_protected_routes_need_a_token(client, method, path):  # AC-5
    response = getattr(client, method)(path)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_public_routes_stay_open(client):  # AC-5
    for path in ["/v1/health", "/v1/meta", "/v1/privacy", "/openapi.json"]:
        assert client.get(path).status_code == 200, path


def test_expired_token_has_code(client):  # AC-5
    uid = register(client).json()["user"]["id"]
    old = tokens.issue_access(SECRET, uid, now=datetime.now(UTC) - timedelta(minutes=20))
    response = client.get("/v1/profile", headers={"Authorization": f"Bearer {old}"})
    assert response.status_code == 401 and response.json()["code"] == "token_expired"
    bad = client.get("/v1/profile", headers={"Authorization": "Bearer lixo"})
    assert bad.status_code == 401 and bad.json()["code"] == "token_invalid"


def test_user_a_never_sees_user_b(tmp_path):  # AC-6
    client = TestClient(app_for(tmp_path))
    a, b = register(client).json(), register(client, email="bia@x.com", name="Bia").json()
    store = client.app.state.services.store
    mine = store.for_user(a["user"]["id"])
    mine.save_session(
        {"session_id": "sa", "created_at": "2026-11-01T10:00:00"}, {"words": 1}, b"RIFF"
    )
    mine.create_evaluation("ask-a", "2026-11-01T10:00:00", "disabled", None)
    client.post("/v1/habits", json={"text": "Respirar"}, headers=bearer(a))
    client.put("/v1/profile", json={"name": "Ana A", "daily_goal_minutes": 20}, headers=bearer(a))
    client.put("/v1/mascot/settings", json={"tips_enabled": False}, headers=bearer(a))
    hb = bearer(b)
    assert client.get("/v1/sessions/sa", headers=hb).status_code == 404
    assert client.get("/v1/sessions/sa/audio", headers=hb).status_code == 404
    assert client.get("/v1/ask/ask-a/evaluation", headers=hb).status_code == 404
    assert client.get("/v1/habits", headers=hb).json() == []
    assert client.get("/v1/profile", headers=hb).json()["name"] == "Bia"
    assert client.get("/v1/mascot/settings", headers=hb).json()["tips_enabled"] is True
    assert client.get("/v1/gamification", headers=hb).json()["total_xp"] == 0
    ha = bearer(a)
    assert client.get("/v1/sessions/sa/audio", headers=ha).status_code == 200
    assert client.get("/v1/ask/ask-a/evaluation", headers=ha).status_code == 200
    assert len(client.get("/v1/habits", headers=ha).json()) == 1


def test_first_register_sees_old_data(tmp_path):  # AC-7
    from rag_cognus.api.store import SqliteStore

    legacy = SqliteStore(tmp_path)
    legacy.save_profile("Estevão", 15)
    legacy.add_habit("2026-11-02T10:00:00", "Respirar", None)
    client = TestClient(app_for(tmp_path))
    owner = register(client).json()
    assert client.get("/v1/profile", headers=bearer(owner)).json()["name"] == "Estevão"
    assert len(client.get("/v1/habits", headers=bearer(owner)).json()) == 1


def test_logout_password_and_delete(client):  # AC-8
    out = register(client).json()
    assert client.post("/v1/auth/logout", json={"refresh_token": out["refresh_token"]}).status_code
    gone = client.post("/v1/auth/refresh", json={"refresh_token": out["refresh_token"]})
    assert gone.status_code == 401
    changed = client.put(
        "/v1/auth/password",
        json={"current_password": GOOD, "new_password": "nova-senha-456"},
        headers=bearer(out),
    )
    assert changed.status_code == 204
    wrong = client.request("DELETE", "/v1/auth/me", json={"password": GOOD}, headers=bearer(out))
    assert wrong.status_code == 403
    deleted = client.request(
        "DELETE", "/v1/auth/me", json={"password": "nova-senha-456"}, headers=bearer(out)
    )
    assert deleted.status_code == 200 and deleted.json()["account"] is True  # spec 043
    assert client.get("/v1/profile", headers=bearer(out)).status_code == 401


def test_secrets_never_leak(client, caplog):  # AC-9
    caplog.set_level(logging.DEBUG)
    bodies = [register(client, password="curta1").text]
    out = register(client).json()
    bodies.append(client.post("/v1/auth/login", json={"email": "a@b.c", "password": GOOD}).text)
    bodies.append(client.post("/v1/auth/register", json={"password": GOOD}).text)  # 422
    bodies.append(client.post("/v1/auth/refresh", json={"refresh_token": "x" * 50}).text)
    for body in bodies:
        assert GOOD not in body and "curta1" not in body and "x" * 50 not in body
    assert GOOD not in caplog.text and out["refresh_token"] not in caplog.text
    assert out["access_token"] not in caplog.text


@pytest.mark.parametrize("secret", ["", "curto"])
def test_api_refuses_to_start_without_secret(tmp_path, secret):  # AC-10
    with pytest.raises(RuntimeError, match="AUTH_JWT_SECRET"):
        app_for(tmp_path, secret=secret)


def test_openapi_declares_bearer(client):  # passo 4: o app gera os tipos
    spec = client.get("/openapi.json").json()
    assert "bearer" in spec["components"]["securitySchemes"]
    assert spec["paths"]["/v1/profile"]["get"]["security"] == [{"bearer": []}]
    assert "security" not in spec["paths"]["/v1/health"]["get"]
    assert "/v1/auth/register" in spec["paths"]
