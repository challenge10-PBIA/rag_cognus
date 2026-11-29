"""Spec 042: senhas (Argon2id), tokens (JWT + refresh opaco) e serviço de login no SqliteStore."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from rag_cognus.api.store import SqliteStore
from rag_cognus.auth import PENDING_OWNER, passwords, tokens
from rag_cognus.auth.service import AuthError, AuthService

SECRET = "s" * 48
GOOD = "senha-boa-123"


def service(tmp_path, clock=None):
    return AuthService(SqliteStore(tmp_path), SECRET, clock=clock)


def register(auth, email="ana@exemplo.com", password=GOOD, name="Ana"):
    return auth.register(name, email, password, accept_privacy=True, privacy_version=1)


def test_password_is_argon2id_and_verifies():  # AC-1
    hashed = passwords.hash_password(GOOD)
    assert hashed.startswith("$argon2id$")
    assert passwords.verify_password(hashed, GOOD)
    assert not passwords.verify_password(hashed, "outra-123")
    assert not passwords.verify_password("lixo", GOOD)


@pytest.mark.parametrize(
    ("password", "rule"),
    [("a1", "8 caracteres"), ("somenteletras", "número"), ("12345678", "letra")],
)
def test_weak_password_names_the_missing_rule(password, rule):  # AC-1
    assert any(rule in p for p in passwords.password_problems(password))


def test_access_token_lasts_15_minutes_and_expired_is_detected():  # AC-2, AC-5
    token = tokens.issue_access(SECRET, "u-1")
    assert tokens.read_access(SECRET, token) == "u-1"
    old = tokens.issue_access(SECRET, "u-1", now=datetime.now(UTC) - timedelta(minutes=16))
    with pytest.raises(tokens.TokenExpired):
        tokens.read_access(SECRET, old)
    with pytest.raises(tokens.TokenInvalid):
        tokens.read_access("x" * 48, token)
    with pytest.raises(tokens.TokenInvalid):
        tokens.read_access(SECRET, "nao-e-jwt")


def test_refresh_token_is_256_bits_and_stored_only_as_hash(tmp_path):  # AC-2
    auth = service(tmp_path)
    out = register(auth)
    assert len(out["refresh_token"]) >= 43  # 32 bytes em base64url
    raw = (tmp_path / "cognus.db").read_bytes()
    assert out["refresh_token"].encode() not in raw
    assert tokens.refresh_hash(out["refresh_token"]).encode() in raw
    assert GOOD.encode() not in raw


@pytest.mark.parametrize("secret", ["", "curto"])
def test_short_or_missing_secret_is_refused_in_portuguese(secret):  # AC-10
    with pytest.raises(RuntimeError, match="AUTH_JWT_SECRET"):
        tokens.check_secret(secret)


def test_duplicate_email_is_409_and_email_is_normalized(tmp_path):  # AC-1
    auth = service(tmp_path)
    register(auth, email="  Ana@Exemplo.COM ")
    with pytest.raises(AuthError) as err:
        register(auth, email="ana@exemplo.com")
    assert err.value.status == 409


def test_wrong_login_is_the_same_401_for_unknown_email(tmp_path):  # AC-2
    auth = service(tmp_path)
    register(auth)
    errors = []
    for email, password in [("ana@exemplo.com", "errada-123"), ("ninguem@x.com", GOOD)]:
        with pytest.raises(AuthError) as err:
            auth.login(email, password, ip="1.1.1.1")
        errors.append((err.value.status, err.value.detail))
    assert errors[0] == errors[1] == (401, "E-mail ou senha inválidos.")


def test_sixth_wrong_attempt_in_15_minutes_is_429(tmp_path):  # AC-3
    now = [datetime(2026, 11, 29, 12, 0, tzinfo=UTC)]
    auth = service(tmp_path, clock=lambda: now[0])
    register(auth)
    for _ in range(5):
        with pytest.raises(AuthError) as err:
            auth.login("ana@exemplo.com", "errada-123", ip="1.1.1.1")
        assert err.value.status == 401
    with pytest.raises(AuthError) as err:
        auth.login("ana@exemplo.com", GOOD, ip="1.1.1.1")
    assert err.value.status == 429
    assert 0 < err.value.extra["retry_after"] <= 15 * 60
    auth.login("ana@exemplo.com", GOOD, ip="2.2.2.2")  # outro IP não é bloqueado
    now[0] += timedelta(minutes=16)
    assert auth.login("ana@exemplo.com", GOOD, ip="1.1.1.1")["access_token"]


def test_refresh_rotates_and_reuse_revokes_the_family(tmp_path):  # AC-4
    auth = service(tmp_path)
    first = register(auth)
    second = auth.refresh(first["refresh_token"])
    assert second["refresh_token"] != first["refresh_token"]
    third = auth.refresh(second["refresh_token"])
    with pytest.raises(AuthError) as err:
        auth.refresh(first["refresh_token"])  # reutilizado: roubo
    assert err.value.status == 401
    with pytest.raises(AuthError):
        auth.refresh(third["refresh_token"])  # a família inteira caiu


def test_expired_refresh_is_401(tmp_path):  # AC-4
    now = [datetime(2026, 11, 29, 12, 0, tzinfo=UTC)]
    auth = service(tmp_path, clock=lambda: now[0])
    out = register(auth)
    now[0] += timedelta(days=31)
    with pytest.raises(AuthError) as err:
        auth.refresh(out["refresh_token"])
    assert err.value.status == 401


def test_logout_and_password_change_revoke_refresh_tokens(tmp_path):  # AC-8
    auth = service(tmp_path)
    a = register(auth)
    b = auth.login("ana@exemplo.com", GOOD, ip="1.1.1.1")
    auth.logout(a["refresh_token"])
    with pytest.raises(AuthError):
        auth.refresh(a["refresh_token"])
    c = auth.login("ana@exemplo.com", GOOD, ip="1.1.1.1")
    uid = a["user"]["id"]
    auth.change_password(uid, GOOD, "nova-senha-456", keep_refresh=c["refresh_token"])
    with pytest.raises(AuthError):
        auth.refresh(b["refresh_token"])
    assert auth.refresh(c["refresh_token"])  # a sessão de quem trocou continua
    with pytest.raises(AuthError):
        auth.login("ana@exemplo.com", GOOD, ip="1.1.1.1")
    assert auth.login("ana@exemplo.com", "nova-senha-456", ip="1.1.1.1")


def old_database(folder):
    """Banco de antes da spec 042: perfil id = 1, nada com dono, áudio em sessions/<id>.wav."""
    from rag_cognus.api.store import SCHEMA

    (folder / "sessions").mkdir(parents=True)
    db = sqlite3.connect(folder / "cognus.db")
    db.executescript(SCHEMA)
    db.execute("ALTER TABLE habits ADD COLUMN exercise_id TEXT")
    db.execute("ALTER TABLE profile ADD COLUMN mascot_json TEXT")
    db.execute("INSERT INTO profile VALUES (1, 'Estevão', 15, NULL)")
    for n in range(5):
        record = {"session_id": f"s{n}", "words": 3, "xp": 10}
        db.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?)",
            (f"s{n}", f"2026-11-0{n + 1}T10:00:00", "{}", json.dumps(record)),
        )
        (folder / "sessions" / f"s{n}.wav").write_bytes(b"RIFF" + bytes(n))
    db.execute("INSERT INTO habits (created_at, text) VALUES ('2026-11-02T10:00:00', 'Respirar')")
    db.execute("INSERT INTO app_state VALUES ('onboarding', '{\"completed_version\": 2}')")
    db.commit()
    db.close()


def test_first_register_claims_existing_data(tmp_path):  # AC-7
    old_database(tmp_path)
    SqliteStore(tmp_path)
    auth = AuthService(SqliteStore(tmp_path), SECRET)  # reabre: a migração é idempotente
    owner = register(auth)
    mine = auth.store.for_user(owner["user"]["id"])
    assert len(mine.sessions()) == 5 and len(mine.records()) == 5
    assert mine.audio_path("s4").read_bytes() == b"RIFF" + bytes(4)
    assert mine.profile()["name"] == "Estevão"
    assert len(mine.habits()) == 1 and mine.state("onboarding") == {"completed_version": 2}
    other = register(auth, email="bia@exemplo.com", name="Bia")
    theirs = auth.store.for_user(other["user"]["id"])
    assert theirs.sessions() == [] and theirs.profile()["name"] == "Bia"
    assert auth.store.sessions() == []  # nada ficou pendente
    assert (tmp_path / "cognus.pre-042.db").exists()  # o SQLite original fica guardado


def test_delete_account_removes_data_and_audio(tmp_path):  # AC-8
    auth = service(tmp_path)
    out = register(auth)
    uid = out["user"]["id"]
    mine = auth.store.for_user(uid)
    mine.save_session({"session_id": "s1", "created_at": "2026-11-01"}, {"words": 1}, b"RIFF")
    audio = mine.audio_path("s1")
    with pytest.raises(AuthError) as err:
        auth.delete_account(uid, "errada-123")
    assert err.value.status == 403
    auth.delete_account(uid, GOOD)
    assert not audio.exists()
    assert auth.store.user_by_id(uid) is None
    assert auth.store.for_user(uid).sessions() == []
    with pytest.raises(AuthError):
        auth.refresh(out["refresh_token"])


def test_secrets_never_in_repr():  # AC-9
    from rag_cognus.api import schemas as s

    body = s.LoginIn(email="a@b.com", password=GOOD)
    assert GOOD not in repr(body) and GOOD not in str(body)
    assert PENDING_OWNER not in repr(body)


def isolation_script(store_factory, folder):  # AC-6, AC-7, AC-8 no mesmo roteiro
    base = store_factory()
    base.save_profile("Antigo", 12)
    base.save_session({"session_id": "velha", "created_at": "2026-10-01"}, {"words": 1}, b"RIFF")
    auth = AuthService(base, SECRET)
    a = register(auth)["user"]["id"]
    b = register(auth, email="bia@exemplo.com", name="Bia")["user"]["id"]
    sa, sb = base.for_user(a), base.for_user(b)
    assert sa.profile()["name"] == "Antigo" and sa.session("velha") is not None
    assert sa.audio_path("velha") == folder / "sessions" / a / "velha.wav"
    sb.save_session({"session_id": "sb", "created_at": "2026-11-01"}, {"words": 2}, b"RIFF")
    sb.add_habit("2026-11-01", "Pausar", "sb")
    sb.set_state("coach", {"b": 1})
    sb.create_evaluation("ask-b", "2026-11-01", "pending", None)
    sa.update_session("sb", {"invadido": True})  # A não altera a sessão de B
    sa.update_record("sb", {"xp": 999})
    sa.finish_evaluation("ask-b", "2026-11-01", "done")
    assert sa.session("sb") is None and sa.audio_path("sb") is None
    assert sa.habits() == [] and sa.state("coach") is None and sa.evaluation("ask-b") is None
    assert [r["session_id"] for r in sa.sessions()] == ["velha"]
    assert "invadido" not in sb.session("sb") and sb.records() == [{"words": 2}]
    assert sb.evaluation("ask-b")["status"] == "pending"
    auth.delete_account(b, GOOD)
    assert base.for_user(b).sessions() == [] and not (folder / "sessions" / b).exists()
    assert len(sa.sessions()) == 1


def test_isolation_sqlite(tmp_path):  # AC-6
    isolation_script(lambda: SqliteStore(tmp_path), tmp_path)


@pytest.mark.postgres
def test_isolation_postgres(tmp_path, pg_url):  # AC-6 no Postgres real
    from rag_cognus.api.store import PostgresStore

    store = PostgresStore(tmp_path, pg_url)
    try:
        isolation_script(lambda: store, tmp_path)
        again = PostgresStore(tmp_path, pg_url)  # migração idempotente
        again.close()
    finally:
        store.close()


# ---------- revisão do BD Vector Cognus (spec 042, ponto d) ----------
def reserve_script(store):
    t = "2026-11-29T12:{:02d}:00+00:00"
    assert store.reserve_login_attempt("k", t.format(0), t.format(0)) == 1
    assert store.reserve_login_attempt("k", t.format(1), t.format(0)) == 2
    assert store.reserve_login_attempt("outra", t.format(1), t.format(0)) == 1
    # Janela andou: as tentativas antigas da chave saem da tabela.
    assert store.reserve_login_attempt("k", t.format(30), t.format(20)) == 1
    assert store.login_attempts("k", "2000-01-01T00:00:00+00:00") == [t.format(30)]


def test_login_attempts_are_reserved_atomically_and_pruned(tmp_path):  # AC-3
    reserve_script(SqliteStore(tmp_path))


def test_parallel_wrong_logins_never_pass_the_limit(tmp_path):  # AC-3
    from concurrent.futures import ThreadPoolExecutor

    auth = service(tmp_path)
    register(auth)

    def attempt(_):
        try:
            auth.login("ana@exemplo.com", "errada-123", ip="9.9.9.9")
        except AuthError as err:
            return err.status

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(attempt, range(12)))
    assert statuses.count(401) == 5 and statuses.count(429) == 7


@pytest.mark.postgres
def test_postgres_reserve_and_delete_purges_eval_results(tmp_path, pg_url):  # AC-3, AC-8
    import psycopg

    from rag_cognus.api.store import PostgresStore

    store = PostgresStore(tmp_path, pg_url)
    try:
        reserve_script(store)
        auth = AuthService(store, SECRET)
        uid = register(auth)["user"]["id"]
        with psycopg.connect(pg_url) as conn:
            conn.execute(
                "INSERT INTO ml.eval_cases (case_id, dataset, source, inputs, expectations, "
                "user_id) VALUES ('ask-x', 'cognus-online-asks', 'online_ask', '{}', '{}', %s)",
                (uid,),
            )
            conn.execute(
                "INSERT INTO ml.eval_results (case_id, dataset, config_fingerprint, metrics) "
                "VALUES ('ask-x', 'cognus-online-asks', 'fp', '{}')"
            )
        auth.delete_account(uid, GOOD)
        with psycopg.connect(pg_url) as conn:
            left = conn.execute("SELECT count(*) FROM ml.eval_results WHERE case_id = 'ask-x'")
            assert left.fetchone()[0] == 0
    finally:
        store.close()
