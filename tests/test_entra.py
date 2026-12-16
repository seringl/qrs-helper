"""Sign in with Microsoft (Entra ID). Microsoft is faked: a local RSA key
signs the ID tokens and requests.post/get are replaced, so no network."""
import os
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FLASK_ENV", "development")
os.environ["ENABLE_SCHEDULER"] = "0"

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OID = "99999999-8888-7777-6666-555555555555"
AUTH = "https://login.microsoftonline.com"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(key, kid):
    d = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    d.update(kid=kid, use="sig", alg="RS256")
    return d


class FakeMicrosoft:
    def __init__(self):
        self.claims = {}
        self.sign_with = _KEY
        self.token_status = 200
        self.posts = []

    def token(self, nonce, **over):
        now = int(time.time())
        claims = {
            "iss": f"{AUTH}/{TENANT}/v2.0", "aud": CLIENT, "tid": TENANT,
            "sub": "sub-1", "oid": OID, "nonce": nonce, "iat": now, "nbf": now,
            "exp": now + 3600, "preferred_username": "pat.lee@example.org",
            "name": "Pat Lee",
        }
        claims.update(self.claims)
        claims.update(over)
        return jwt.encode({k: v for k, v in claims.items() if v is not None},
                          self.sign_with, algorithm="RS256", headers={"kid": "k1"})

    def install(self, monkeypatch):
        from app.services import entra

        fake = self

        class Resp:
            def __init__(self, status, body):
                self.status_code, self._body = status, body

            def json(self):
                return self._body

        def post(url, data=None, **kw):
            assert url == f"{AUTH}/{TENANT}/oauth2/v2.0/token"
            assert kw.get("allow_redirects") is False
            fake.posts.append(data)
            if fake.token_status != 200:
                return Resp(fake.token_status, {"error": "invalid_client"})
            return Resp(200, {"id_token": fake.token(fake.nonce)})

        def get(url, **kw):
            assert url == f"{AUTH}/{TENANT}/discovery/v2.0/keys"
            return Resp(200, {"keys": [_jwk(_KEY, "k1")]})

        monkeypatch.setattr(entra.requests, "post", post)
        monkeypatch.setattr(entra.requests, "get", get)
        entra._jwks.update(at=0.0, url=None, keys={})


@pytest.fixture()
def app(monkeypatch):
    os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
    monkeypatch.setenv("ENTRA_TENANT_ID", TENANT)
    monkeypatch.setenv("ENTRA_CLIENT_ID", CLIENT)
    monkeypatch.setenv("ENTRA_CLIENT_SECRET", "s3cret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://qrs.example.org")
    monkeypatch.delenv("ENTRA_AUTHORITY", raising=False)
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    from app import create_app, db
    from app.admin import routes as admin_routes
    from app.models import set_setting
    from app.services import setup_service

    monkeypatch.setattr(setup_service, "_dinopass_password", lambda: "x")
    monkeypatch.setattr(admin_routes, "_dinopass_password", lambda: "temp-pass-123")
    application = create_app()
    application.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    application.instance_path = tempfile.mkdtemp()
    with application.app_context():
        db.create_all()
        set_setting("entra_link_domains", "example.org")
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def ms(monkeypatch):
    fake = FakeMicrosoft()
    fake.install(monkeypatch)
    return fake


def _user(app, username, **kw):
    from app import bcrypt, db
    from app.models import User

    kw.setdefault("auth_type", "local")
    kw.setdefault("role", "user")
    if kw["auth_type"] == "local" and "password_hash" not in kw:
        kw["password_hash"] = bcrypt.generate_password_hash("password123").decode()
    with app.app_context():
        u = User(username=username, display_name=kw.pop("display_name", username), **kw)
        db.session.add(u)
        db.session.commit()
        return u.id


def _get(app, uid):
    from app import db
    from app.models import User

    with app.app_context():
        u = db.session.get(User, uid)
        db.session.expunge(u)
        return u


def _sign_in(client, ms, **query):
    """Run the whole flow; returns the callback response (not followed)."""
    r = client.post("/auth/microsoft")
    assert r.status_code == 302
    q = parse_qs(urlsplit(r.headers["Location"]).query)
    ms.nonce = q["nonce"][0]
    params = {"code": "abc", "state": q["state"][0]}
    params.update(query)
    return client.get("/auth/callback", query_string={k: v for k, v in params.items() if v is not None})


def _signed_in_as(client):
    with client.session_transaction() as s:
        return s.get("_user_id")


# ── Configuration and the start of the flow ──────────────────────────────
def test_off_until_configured(app, client, monkeypatch):
    monkeypatch.delenv("ENTRA_CLIENT_SECRET")
    page = client.get("/auth/login")
    assert b"Sign in with Microsoft" not in page.data
    r = client.post("/auth/microsoft", follow_redirects=True)
    assert b"isn&#39;t set up yet" in r.data or b"isn't set up yet" in r.data


def test_needs_https_base_url_and_known_authority(app, monkeypatch):
    from app.services import entra

    with app.app_context():
        assert entra.is_enabled()
        monkeypatch.setenv("ENTRA_AUTHORITY", "https://evil.example.com")
        assert not entra.is_enabled()
        assert any("ENTRA_AUTHORITY" in m for m in entra.config_problem())
        monkeypatch.delenv("ENTRA_AUTHORITY")
        monkeypatch.setenv("PUBLIC_BASE_URL", "http://qrs.example.org")
        app.config["TESTING"] = False
        app.debug = False
        assert not entra.is_enabled()
        monkeypatch.setenv("ENTRA_TENANT_ID", "common")
        assert any("ENTRA_TENANT_ID" in m for m in entra.config_problem())


def test_start_sends_browser_to_tenant_with_pkce(client):
    page = client.get("/auth/login")
    assert b"Sign in with Microsoft" in page.data
    r = client.post("/auth/microsoft")
    loc = urlsplit(r.headers["Location"])
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == f"{AUTH}/{TENANT}/oauth2/v2.0/authorize"
    q = parse_qs(loc.query)
    assert q["client_id"] == [CLIENT]
    assert q["redirect_uri"] == ["https://qrs.example.org/auth/callback"]
    assert q["code_challenge_method"] == ["S256"] and q["code_challenge"][0]
    with client.session_transaction() as s:
        assert s["entra"]["state"] == q["state"][0]


# ── New accounts ─────────────────────────────────────────────────────────
def test_first_sign_in_makes_a_no_access_account(app, client, ms):
    from app.models import User

    r = _sign_in(client, ms)
    assert r.status_code == 302 and r.headers["Location"].endswith("/")
    assert ms.posts[0]["code_verifier"] and ms.posts[0]["client_secret"] == "s3cret"
    with app.app_context():
        u = User.query.filter_by(entra_oid=OID).one()
        assert (u.username, u.auth_type, u.role, u.display_name, u.password_hash) == (
            "pat.lee@example.org", "entra", "no_access", "Pat Lee", None)
        uid = u.id
    assert _signed_in_as(client) == str(uid)
    with client.session_transaction() as s:
        assert "entra" not in s  # single use

    # Second sign-in finds the same account by object ID, even with a new name
    client.get("/auth/logout")
    ms.claims = {"preferred_username": "pat.renamed@example.org"}
    _sign_in(client, ms)
    assert _signed_in_as(client) == str(uid)


def test_default_role_setting_and_auto_create_off(app, client, ms):
    from app.models import User, set_setting

    with app.app_context():
        set_setting("entra_default_role", "user")
    _sign_in(client, ms)
    with app.app_context():
        assert User.query.filter_by(entra_oid=OID).one().role == "user"

    client.get("/auth/logout")
    with app.app_context():
        set_setting("entra_auto_create", "false")
    ms.claims = {"oid": "12345678-1234-1234-1234-123456789012",
                 "preferred_username": "new.person@example.org"}
    r = _sign_in(client, ms)
    assert _signed_in_as(client) is None
    assert b"don" in client.get(r.headers["Location"]).data  # "You don't have an account yet"


def test_no_link_domains_means_no_one_gets_in(app, client, ms):
    from app.models import set_setting

    with app.app_context():
        set_setting("entra_link_domains", "")
    r = _sign_in(client, ms)
    assert _signed_in_as(client) is None
    assert b"Ask an administrator to add you" in client.get(r.headers["Location"]).data


def test_guest_account_never_gets_in_by_name(app, client, ms):
    ms.claims = {"preferred_username": "someone_gmail.com#EXT#@example.org"}
    _sign_in(client, ms)
    assert _signed_in_as(client) is None


# ── Linking existing accounts ────────────────────────────────────────────
def test_unlinked_microsoft_account_without_access_links_by_upn(app, client, ms):
    uid = _user(app, "pat.lee@example.org", auth_type="entra", role="no_access")
    _sign_in(client, ms)
    assert _signed_in_as(client) == str(uid)
    assert _get(app, uid).entra_oid == OID


def test_account_with_access_needs_object_id_first(app, client, ms):
    uid = _user(app, "plee", email="pat.lee@example.org", auth_type="entra", role="reporter")
    r = _sign_in(client, ms)
    assert _signed_in_as(client) is None
    assert b"Object ID" in client.get(r.headers["Location"]).data

    from app import db
    from app.models import User

    with app.app_context():
        db.session.get(User, uid).entra_oid = OID
        db.session.commit()
    _sign_in(client, ms)
    assert _signed_in_as(client) == str(uid)
    assert _get(app, uid).role == "reporter"


def test_password_account_never_links_by_itself(app, client, ms):
    uid = _user(app, "pat.lee@example.org", auth_type="local", role="no_access")
    r = _sign_in(client, ms)
    assert _signed_in_as(client) is None
    assert b"already uses your sign-in address" in client.get(r.headers["Location"]).data
    assert _get(app, uid).entra_oid is None


def test_linking_retires_the_local_password(app, client, ms):
    from app import bcrypt

    uid = _user(app, "pat.lee@example.org", auth_type="entra", role="no_access",
                password_hash=bcrypt.generate_password_hash("old-password").decode())
    _sign_in(client, ms)
    assert _get(app, uid).password_hash is None


def test_breakglass_admin_never_links(app, client, ms):
    _user(app, "qrsadmin", role="admin", entra_oid=OID)
    r = _sign_in(client, ms)
    assert _signed_in_as(client) is None
    assert b"can&#39;t use Sign in with Microsoft" in client.get(r.headers["Location"]).data


def test_disabled_account_is_refused(app, client, ms):
    _user(app, "pat.lee@example.org", auth_type="entra", role="user", entra_oid=OID, is_active=False)
    _sign_in(client, ms)
    assert _signed_in_as(client) is None


# ── Token checks ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("over", [
    {"tid": "00000000-0000-0000-0000-000000000000"},
    {"aud": "00000000-0000-0000-0000-000000000000"},
    {"iss": f"{AUTH}/00000000-0000-0000-0000-000000000000/v2.0"},
    {"nonce": "wrong"},
    {"exp": int(time.time()) - 3600},
    {"oid": None},
])
def test_bad_tokens_are_refused(app, client, ms, over):
    ms.claims = over
    _sign_in(client, ms)
    assert _signed_in_as(client) is None


def test_token_signed_by_another_key_is_refused(app, client, ms):
    ms.sign_with = _OTHER_KEY
    _sign_in(client, ms)
    assert _signed_in_as(client) is None


def test_state_mismatch_and_replay_are_refused(app, client, ms):
    r = _sign_in(client, ms, state="forged")
    assert _signed_in_as(client) is None
    assert b"expired" in client.get(r.headers["Location"]).data
    # The pending sign-in survives a forged reply, then works once
    with client.session_transaction() as s:
        state = s["entra"]["state"]
    client.get("/auth/callback", query_string={"code": "abc", "state": state})
    uid = _signed_in_as(client)
    assert uid
    client.get("/auth/logout")
    client.get("/auth/callback", query_string={"code": "abc", "state": state})
    assert _signed_in_as(client) is None


def test_microsoft_refusal_and_token_error(app, client, ms):
    r = _sign_in(client, ms, code=None, error="access_denied")
    assert b"isn&#39;t allowed to use this app" in client.get(r.headers["Location"]).data
    ms.token_status = 401
    r = _sign_in(client, ms)
    assert _signed_in_as(client) is None
    assert b"didn&#39;t accept the sign-in" in client.get(r.headers["Location"]).data


# ── Passwords and admin controls ─────────────────────────────────────────
def _password_login(client, username):
    client.post("/auth/login", data={"username": username, "password": "password123",
                                     "auth_method": "local"})
    return _signed_in_as(client)


def test_password_sign_in_can_be_turned_off_except_breakglass(app, client):
    from app.models import set_setting

    _user(app, "local.person", role="user")
    admin_id = _user(app, "qrsadmin", role="admin")
    with app.app_context():
        set_setting("allow_password_signin", "false")
    assert _password_login(client, "local.person") is None
    assert b"Administrator password sign-in" in client.get("/auth/login").data
    assert _password_login(client, "qrsadmin") == str(admin_id)


def test_admin_sets_method_and_object_id(app, client):
    _user(app, "boss", role="admin")
    target = _user(app, "pat", role="user")
    other = _user(app, "other", role="user", auth_type="entra", entra_oid=OID)
    _password_login(client, "boss")

    base = {"role": "user", "is_active": "on"}
    r = client.post(f"/admin/users/{target}", data=dict(base, auth_type="entra", entra_oid="nope"),
                    follow_redirects=True)
    assert b"must be a GUID" in r.data and _get(app, target).auth_type == "local"
    r = client.post(f"/admin/users/{target}", data=dict(base, auth_type="entra", entra_oid=OID.upper()),
                    follow_redirects=True)
    assert b"already has that Entra Object ID" in r.data
    new_oid = "abcdefab-1234-1234-1234-abcdefabcdef"
    client.post(f"/admin/users/{target}", data=dict(base, auth_type="entra", entra_oid=new_oid.upper()))
    u = _get(app, target)
    assert (u.auth_type, u.entra_oid) == ("entra", new_oid)
    assert other

    bg = _user(app, "qrsadmin", role="admin")
    r = client.post(f"/admin/users/{bg}", data={"role": "admin", "is_active": "on", "auth_type": "entra",
                                                 "entra_oid": ""}, follow_redirects=True)
    assert b"keeps its password" in r.data and _get(app, bg).auth_type == "local"


def test_admin_adds_a_microsoft_user(app, client):
    from app.models import User

    _user(app, "boss", role="admin")
    _password_login(client, "boss")
    r = client.post("/admin/users/new", data={"username": "jo@example.org", "display_name": "Jo",
                                              "role": "user", "auth_type": "entra", "entra_oid": ""},
                    follow_redirects=True)
    assert b"for Sign in with Microsoft" in r.data and b"temp-pass-123" not in r.data
    with app.app_context():
        u = User.query.filter_by(username="jo@example.org").one()
        assert (u.auth_type, u.password_hash, u.entra_oid) == ("entra", None, None)


def test_default_role_setting_rejects_admin(app, client):
    from app.models import get_setting

    _user(app, "boss", role="admin")
    _password_login(client, "boss")
    r = client.post("/admin/settings", data={"entra_default_role": "admin"}, follow_redirects=True)
    assert b"wasn&#39;t changed" in r.data
    with app.app_context():
        assert get_setting("entra_default_role") == "no_access"
    page = client.get("/admin/settings")
    assert b"https://qrs.example.org/auth/callback" in page.data


def test_existing_users_table_gets_entra_column_and_unique_index(monkeypatch, tmp_path):
    import sqlite3

    db_path = tmp_path / "old.db"
    con = sqlite3.connect(db_path)
    con.execute("""CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(120) NOT NULL UNIQUE,
        email VARCHAR(255), display_name VARCHAR(120), password_hash VARCHAR(255),
        auth_type VARCHAR(10) NOT NULL, role VARCHAR(20) NOT NULL,
        can_custom_backhalves BOOLEAN NOT NULL DEFAULT 0, default_logo_id INTEGER,
        default_card_template_id INTEGER, is_active BOOLEAN NOT NULL DEFAULT 1,
        force_password_reset BOOLEAN NOT NULL DEFAULT 0, session_expiry_days INTEGER,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, last_login DATETIME)""")
    con.execute("INSERT INTO users (username, auth_type, role) VALUES ('a','local','user'), ('b','local','user')")
    con.commit()
    con.close()

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    from app import create_app, db
    from app.services import setup_service

    application = create_app()
    with application.app_context():
        setup_service._ensure_columns()
    con = sqlite3.connect(db_path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(users)")}
    assert "entra_oid" in cols
    con.execute("UPDATE users SET entra_oid='x' WHERE username='a'")
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("UPDATE users SET entra_oid='x' WHERE username='b'")
    con.close()
