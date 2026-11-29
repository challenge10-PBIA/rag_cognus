"""Rotas /v1/auth/* e o token exigido nas rotas de dados (spec 042)."""

from __future__ import annotations

import json
from contextvars import ContextVar

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, Response

from rag_cognus import privacy, trace_owner
from rag_cognus.api import schemas as s
from rag_cognus.auth import tokens
from rag_cognus.auth.service import AuthError, AuthService

CURRENT_USER: ContextVar[str | None] = ContextVar("cognus_user", default=None)

# Rotas sem token. `/v1/privacy` (GET) é o texto público; com token, mostra a escolha do usuário.
PUBLIC_PATHS = {"/v1/health", "/v1/meta", "/metrics", "/docs", "/redoc", "/openapi.json"}
PUBLIC_GET = {"/v1/privacy"}
OPEN_AUTH = {"/v1/auth/register", "/v1/auth/login", "/v1/auth/refresh", "/v1/auth/logout"}
CHALLENGE = {"WWW-Authenticate": "Bearer"}
MESSAGES = {
    "not_authenticated": "Entre na sua conta para continuar.",
    "token_expired": "Sua sessão expirou. Renove o token.",
    "token_invalid": "Token inválido. Entre de novo.",
}


def is_public(method: str, path: str) -> bool:
    if path in PUBLIC_PATHS or path in OPEN_AUTH or path.startswith("/docs"):
        return True
    if method == "GET" and path in PUBLIC_GET:
        return True
    return not path.startswith("/v1/")


class UserStore:
    """Store do usuário do token da requisição: toda leitura e escrita tem dono."""

    def __init__(self, base):
        self._base = base

    def current(self):
        user_id = CURRENT_USER.get()
        if user_id is None:
            raise RuntimeError("Rota de dados chamada sem usuário autenticado.")
        return self._base.for_user(user_id)

    def __getattr__(self, name):
        return getattr(self.current(), name)


class AuthMiddleware:
    """Valida o Bearer antes da rota e guarda o usuário no contexto (ASGI puro)."""

    def __init__(self, app, auth: AuthService):
        self.app = app
        self.auth = auth

    def _user(self, scope) -> tuple[str | None, str | None]:
        header = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None, "not_authenticated"
        try:
            user_id = tokens.read_access(self.auth.secret, token.strip())
        except tokens.TokenExpired:
            return None, "token_expired"
        except tokens.TokenInvalid:
            return None, "token_invalid"
        if self.auth.user(user_id) is None:  # conta excluída: o token morre junto
            return None, "token_invalid"
        return user_id, None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] == "OPTIONS":
            return await self.app(scope, receive, send)
        public = is_public(scope["method"], scope["path"])
        has_header = any(k == b"authorization" for k, _ in scope.get("headers") or [])
        user_id, problem = (None, None) if public and not has_header else self._user(scope)
        if problem and not public:
            body = {"detail": MESSAGES[problem], "code": problem}
            response = JSONResponse(body, status_code=401, headers=CHALLENGE)
            return await response(scope, receive, send)
        token = CURRENT_USER.set(user_id)
        owner = trace_owner.OWNER.set(user_id)  # spec 043 AC-4: traces com dono
        try:
            await self.app(scope, receive, send)
        finally:
            trace_owner.OWNER.reset(owner)
            CURRENT_USER.reset(token)


def _error(exc: AuthError) -> JSONResponse:
    body = {"detail": exc.detail, "code": exc.code} | exc.extra
    headers = dict(CHALLENGE) if exc.status == 401 else {}
    if "retry_after" in exc.extra:
        headers["Retry-After"] = str(exc.extra["retry_after"])
    return JSONResponse(body, status_code=exc.status, headers=headers)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def add_auth(app: FastAPI, services) -> AuthService:
    """Liga login, middleware e OpenAPI com Bearer. Sem AUTH_JWT_SECRET válido, levanta."""
    auth = AuthService(services.store, services.settings.auth_jwt_secret)
    app.add_middleware(AuthMiddleware, auth=auth)
    errors = {401: {"model": s.AuthErrorOut}, 422: {"model": s.AuthErrorOut}}

    @app.exception_handler(AuthError)
    async def auth_error(_request: Request, exc: AuthError):
        return _error(exc)

    default_validation = app.exception_handlers.get(RequestValidationError)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if not request.url.path.startswith("/v1/auth/"):
            if default_validation is not None:
                return await default_validation(request, exc)
            from fastapi.exception_handlers import request_validation_exception_handler

            return await request_validation_exception_handler(request, exc)
        # AC-9: o 422 do login nunca devolve o que foi digitado (senha, token).
        safe = [{k: v for k, v in e.items() if k in {"type", "loc", "msg"}} for e in exc.errors()]
        return JSONResponse({"detail": json.loads(json.dumps(safe, default=str))}, 422)

    def me() -> str:
        user_id = CURRENT_USER.get()
        if user_id is None:  # o middleware já barra; defesa extra
            raise AuthError(401, MESSAGES["not_authenticated"], "not_authenticated")
        return user_id

    @app.post(
        "/v1/auth/register",
        response_model=s.AuthTokens,
        status_code=201,
        responses={409: {"model": s.AuthErrorOut}, **errors},
        tags=["auth"],
    )
    def register(body: s.RegisterIn):
        from rag_cognus.api.app import PRIVACY_POLICY_VERSION

        if body.privacy_version != PRIVACY_POLICY_VERSION:
            raise AuthError(
                422, "Leia e aceite a versão atual da política de privacidade.", "privacy"
            )
        return auth.register(
            body.name,
            body.email,
            body.password.get_secret_value(),
            accept_privacy=body.accept_privacy,
            privacy_version=body.privacy_version,
        )

    @app.post(
        "/v1/auth/login",
        response_model=s.AuthTokens,
        responses={429: {"model": s.AuthErrorOut}, **errors},
        tags=["auth"],
    )
    def login(body: s.LoginIn, request: Request):
        return auth.login(body.email, body.password.get_secret_value(), ip=_client_ip(request))

    @app.post("/v1/auth/refresh", response_model=s.AuthTokens, responses=errors, tags=["auth"])
    def refresh(body: s.RefreshIn):
        return auth.refresh(body.refresh_token.get_secret_value())

    @app.post("/v1/auth/logout", status_code=204, tags=["auth"])
    def logout(body: s.RefreshIn):
        auth.logout(body.refresh_token.get_secret_value())
        return Response(status_code=204)

    @app.get("/v1/auth/me", response_model=s.Me, responses=errors, tags=["auth"])
    def get_me():
        user = auth.user(me())
        return {"user": {k: user[k] for k in ("id", "name", "email", "created_at")}}

    @app.put(
        "/v1/auth/password",
        status_code=204,
        responses={403: {"model": s.AuthErrorOut}, **errors},
        tags=["auth"],
    )
    def change_password(body: s.PasswordIn):
        keep = body.refresh_token.get_secret_value() if body.refresh_token else None
        auth.change_password(
            me(),
            body.current_password.get_secret_value(),
            body.new_password.get_secret_value(),
            keep_refresh=keep,
        )
        return Response(status_code=204)

    @app.delete(
        "/v1/auth/me",
        response_model=s.DeletionOut,
        responses={403: {"model": s.AuthErrorOut}, **errors},
        tags=["auth"],
    )
    def delete_me(body: s.DeleteAccountIn):
        """Spec 043 AC-3: exclui a conta e tudo o que é do usuário, sem deixar cópias."""
        user_id = me()
        auth.verify_password(user_id, body.password.get_secret_value())
        return privacy.delete(services, user_id, account=True)

    @app.delete(
        "/v1/me/data",
        response_model=s.DeletionOut,
        responses={403: {"model": s.AuthErrorOut}, **errors},
        tags=["privacidade"],
    )
    def delete_my_data(body: s.DeleteAccountIn):
        """Spec 043 AC-2: apaga os dados e mantém a conta."""
        user_id = me()
        auth.verify_password(user_id, body.password.get_secret_value())
        return privacy.delete(services, user_id, account=False)

    @app.get("/v1/me/export", responses=errors, tags=["privacidade"])
    def export_my_data() -> dict:
        """Spec 043 AC-1: todos os dados do usuário em JSON (acesso e portabilidade)."""
        from rag_cognus.api.app import MODES

        user = services.store.user_by_id(me())
        return privacy.export(services, user, list(MODES))

    def openapi():
        if app.openapi_schema:
            return app.openapi_schema
        spec = get_openapi(
            title=app.title, version=app.version, description=app.description, routes=app.routes
        )
        spec.setdefault("components", {})["securitySchemes"] = {
            "bearer": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
        }
        for path, operations in spec["paths"].items():
            for method, operation in operations.items():
                if not is_public(method.upper(), path):
                    operation["security"] = [{"bearer": []}]
        app.openapi_schema = spec
        return spec

    app.openapi = openapi
    return auth
