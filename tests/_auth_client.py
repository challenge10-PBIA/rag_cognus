"""Spec 042: TestClient já autenticado como o dono dos dados (o primeiro cadastro)."""

from fastapi.testclient import TestClient as _TestClient

OWNER = {
    "name": "Dono",
    "email": "dono@exemplo.com",
    "password": "senha-do-dono-1",
    "accept_privacy": True,
    "privacy_version": 1,
}


class TestClient(_TestClient):
    """Cadastra (ou entra, se o banco já tem o dono) e manda o Bearer em toda chamada."""

    __test__ = False

    def __init__(self, app, *args, email: str | None = None, **kwargs):
        super().__init__(app, *args, **kwargs)
        account = OWNER | ({"email": email} if email else {})  # outro usuário (spec 044)
        self.password = account["password"]
        out = self.post("/v1/auth/register", json=account)
        if out.status_code == 409:
            login = {"email": account["email"], "password": account["password"]}
            out = self.post("/v1/auth/login", json=login)
        assert out.status_code in (200, 201), out.text
        self.user_id = out.json()["user"]["id"]
        self.headers["Authorization"] = f"Bearer {out.json()['access_token']}"

    def store(self):
        """O Store do dono, para os testes que leem o banco direto."""
        return self.app.state.services.store.for_user(self.user_id)
