"""Sign in with Microsoft (Entra ID, OpenID Connect authorization code flow).

How it works:
- POST /auth/microsoft stores a random state, nonce and PKCE verifier in the
  signed session cookie and sends the browser to Microsoft.
- GET /auth/callback checks the state, swaps the code for tokens at
  Microsoft's token endpoint (server to server, with the client secret and
  the PKCE verifier), then checks the ID token's signature against the
  tenant's published keys and its issuer, audience, tenant, expiry and nonce.
- The person is matched to an account by their Entra object ID. A first
  sign-in links only to an unlinked account that an administrator has set
  to sign in with Microsoft, by sign-in name (see match_user); otherwise it
  gets a new account with the entra_default_role setting (no_access by
  default).

Passwords never reach QRS Helper. Configuration comes from the environment
(.env), so the secret stays out of the database and its backups:

  ENTRA_TENANT_ID      Directory (tenant) ID, a GUID
  ENTRA_CLIENT_ID      Application (client) ID of the app registration
  ENTRA_CLIENT_SECRET  Client secret value of that app
  PUBLIC_BASE_URL      https://your-host — the redirect URI registered in
                       Entra is PUBLIC_BASE_URL + /auth/callback
  ENTRA_AUTHORITY      Optional: https://login.microsoftonline.com (default)
                       or https://login.microsoftonline.us (US Government
                       clouds). Any other value turns Microsoft sign-in off,
                       because the authority decides where the secret goes
                       and which signing keys are trusted.

State and nonce live in Flask's signed session cookie and are removed as
soon as the callback uses them. That stops replay in this browser and
cross-site sign-in, and Microsoft's code is single use.
"""
import base64
import hashlib
import os
import re
import secrets
import threading
import time
from urllib.parse import urlencode

import jwt
import requests

GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SCOPES = "openid profile email"
TIMEOUT = 10
LEEWAY = 120  # seconds of clock skew allowed on exp/iat/nbf
STATE_MAX_AGE = 600  # a sign-in has 10 minutes to come back from Microsoft
AUTHORITIES = ("https://login.microsoftonline.com", "https://login.microsoftonline.us")
NEW_USER_ROLES = ("no_access", "user", "reporter")  # never admin


class EntraError(Exception):
    """A sign-in that must not go ahead. The message is safe to show."""


# ── Configuration ─────────────────────────────────────────────────────────
def _authority_setting():
    return (os.environ.get("ENTRA_AUTHORITY") or AUTHORITIES[0]).strip().rstrip("/").lower()


def _authority():
    a = _authority_setting()
    if a not in AUTHORITIES:  # config() already refuses this; belt and braces
        raise EntraError("Sign in with Microsoft isn't set up yet.")
    return a


def _base_url():
    return (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")


def _callback_ok():
    """The callback must be HTTPS, except when testing or developing locally."""
    from flask import current_app, has_app_context

    base = _base_url()
    if not base.lower().startswith(("https://", "http://")):
        return False
    if base.lower().startswith("https://"):
        return True
    return has_app_context() and (current_app.testing or current_app.debug)


def config():
    """The .env values, or None when Entra sign-in isn't set up."""
    tenant = (os.environ.get("ENTRA_TENANT_ID") or "").strip()
    client = (os.environ.get("ENTRA_CLIENT_ID") or "").strip()
    secret = os.environ.get("ENTRA_CLIENT_SECRET") or ""
    # A tenant GUID, never "common" or "organizations": one organization only.
    if not (GUID.match(tenant) and GUID.match(client) and secret):
        return None
    if _authority_setting() not in AUTHORITIES or not _callback_ok():
        return None
    return {"tenant": tenant.lower(), "client_id": client.lower(), "secret": secret}


def is_enabled():
    return config() is not None


def config_problem():
    """Plain words on what's missing, for the App Settings page."""
    tenant = (os.environ.get("ENTRA_TENANT_ID") or "").strip()
    client = (os.environ.get("ENTRA_CLIENT_ID") or "").strip()
    missing = []
    if not tenant:
        missing.append("ENTRA_TENANT_ID")
    elif not GUID.match(tenant):
        missing.append("ENTRA_TENANT_ID (must be the tenant's GUID)")
    if not client:
        missing.append("ENTRA_CLIENT_ID")
    elif not GUID.match(client):
        missing.append("ENTRA_CLIENT_ID (must be the app's GUID)")
    if not os.environ.get("ENTRA_CLIENT_SECRET"):
        missing.append("ENTRA_CLIENT_SECRET")
    if _authority_setting() not in AUTHORITIES:
        missing.append("ENTRA_AUTHORITY (must be " + " or ".join(AUTHORITIES) + ")")
    if not _callback_ok():
        missing.append("PUBLIC_BASE_URL (must start with https://)")
    return missing


def redirect_uri():
    """Built from PUBLIC_BASE_URL so it always matches the app registration,
    whichever host name the browser used."""
    return _base_url() + "/auth/callback"


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


# ── The flow ──────────────────────────────────────────────────────────────
def begin():
    """Return (pending, url): pending goes in the session, url is Microsoft's."""
    cfg = config()
    if not cfg:
        raise EntraError("Sign in with Microsoft isn't set up yet.")
    verifier = _b64url(secrets.token_bytes(48))
    pending = {
        "state": secrets.token_urlsafe(32),
        "nonce": secrets.token_urlsafe(32),
        "verifier": verifier,
        "ts": int(time.time()),
    }
    params = {
        "client_id": cfg["client_id"],
        "response_type": "code",
        "redirect_uri": redirect_uri(),
        "response_mode": "query",
        "scope": SCOPES,
        "state": pending["state"],
        "nonce": pending["nonce"],
        "code_challenge": _b64url(hashlib.sha256(verifier.encode("ascii")).digest()),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    url = f"{_authority()}/{cfg['tenant']}/oauth2/v2.0/authorize?{urlencode(params)}"
    return pending, url


def check_state(pending, state):
    if not pending or not state:
        raise EntraError("That sign-in link has expired. Start again.")
    if not secrets.compare_digest(str(pending.get("state", "")), str(state)):
        raise EntraError("That sign-in link has expired. Start again.")
    if int(time.time()) - int(pending.get("ts", 0)) > STATE_MAX_AGE:
        raise EntraError("That sign-in took too long. Start again.")


def exchange_code(code, verifier):
    cfg = config()
    if not cfg:
        raise EntraError("Sign in with Microsoft isn't set up yet.")
    try:
        r = requests.post(
            f"{_authority()}/{cfg['tenant']}/oauth2/v2.0/token",
            data={
                "client_id": cfg["client_id"],
                "client_secret": cfg["secret"],
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri(),
                "code_verifier": verifier,
                "scope": SCOPES,
            },
            timeout=TIMEOUT,
            allow_redirects=False,  # the secret goes to this address and nowhere else
        )
    except requests.RequestException as e:
        raise EntraError("Couldn't reach Microsoft to finish signing in. Try again.") from e
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200 or "id_token" not in body:
        # error_description can name the cause (an expired secret, a wrong
        # redirect URI); it goes to the log, not the browser.
        from flask import current_app

        current_app.logger.warning("Entra token request failed: %s %s %s", r.status_code,
                                   body.get("error"), (body.get("error_description") or "")[:300])
        raise EntraError("Microsoft didn't accept the sign-in. Try again, or ask an administrator.")
    return body["id_token"]


# ── Signing keys (JWKS), cached ───────────────────────────────────────────
_jwks = {"at": 0.0, "url": None, "keys": {}}
_jwks_lock = threading.Lock()
JWKS_TTL = 6 * 3600


def _fetch_jwks(url):
    try:
        r = requests.get(url, timeout=TIMEOUT, allow_redirects=False)
        if r.status_code != 200:
            raise requests.HTTPError(f"keys request returned {r.status_code}")
        keys = r.json().get("keys", [])
    except (requests.RequestException, ValueError) as e:
        raise EntraError("Couldn't reach Microsoft to check the sign-in. Try again.") from e
    return {k["kid"]: k for k in keys if k.get("kid") and k.get("kty") == "RSA"}


def _signing_key(kid, tenant):
    url = f"{_authority()}/{tenant}/discovery/v2.0/keys"
    with _jwks_lock:
        fresh = _jwks["url"] == url and time.time() - _jwks["at"] < JWKS_TTL
        if not fresh or kid not in _jwks["keys"]:
            # Microsoft rotates keys; refetch on an unknown kid, at most once a minute.
            if not fresh or time.time() - _jwks["at"] > 60:
                _jwks.update(at=time.time(), url=url, keys=_fetch_jwks(url))
        jwk = _jwks["keys"].get(kid)
    if jwk is None:
        raise EntraError("Microsoft's sign-in couldn't be verified. Try again.")
    return jwt.PyJWK(jwk, algorithm="RS256").key


def validate_id_token(id_token, nonce):
    """Return the ID token's claims, or raise EntraError."""
    cfg = config()
    if not cfg:
        raise EntraError("Sign in with Microsoft isn't set up yet.")
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as e:
        raise EntraError("Microsoft's sign-in couldn't be verified. Try again.") from e
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise EntraError("Microsoft's sign-in couldn't be verified. Try again.")
    key = _signing_key(header["kid"], cfg["tenant"])
    try:
        claims = jwt.decode(
            id_token,
            key=key,
            algorithms=["RS256"],
            audience=cfg["client_id"],
            issuer=f"{_authority()}/{cfg['tenant']}/v2.0",
            leeway=LEEWAY,
            options={"require": ["exp", "iat", "aud", "iss", "sub", "nonce"]},
        )
    except jwt.PyJWTError as e:
        raise EntraError("Microsoft's sign-in couldn't be verified. Try again.") from e
    if not secrets.compare_digest(str(claims.get("nonce", "")), str(nonce or "")):
        raise EntraError("That sign-in link has expired. Start again.")
    if str(claims.get("tid", "")).lower() != cfg["tenant"]:
        raise EntraError("Only accounts from this organization's Microsoft tenant can sign in.")
    if not claims.get("oid"):
        raise EntraError("Microsoft's sign-in didn't include an account ID. Ask an administrator.")
    return claims


# ── Matching a Microsoft account to a QRS Helper account ──────────────────
def _domains():
    from ..models import get_setting

    raw = get_setting("entra_link_domains") or ""
    return {d.strip().lower().lstrip("@") for d in raw.replace(";", ",").split(",") if d.strip()}


def _in_domains(addr, domains):
    return bool(addr) and "@" in addr and addr.rsplit("@", 1)[1] in domains


def breakglass_username():
    return (os.environ.get("ADMIN_USERNAME") or "qrsadmin").strip().lower()


def identity(claims):
    """The fields QRS Helper uses from the ID token."""
    upn = (claims.get("preferred_username") or "").strip().lower()
    email = (claims.get("email") or "").strip().lower()
    # A guest (B2B) account: its sign-in name has #EXT#, or the token names
    # another identity provider. Guests never link by name or auto-create.
    guest = "#ext#" in upn or bool(claims.get("idp") and claims.get("idp") != claims.get("iss"))
    if guest:
        upn = ""
    return {
        "guest": guest,
        "oid": str(claims["oid"]).lower(),
        "upn": upn,
        "email": email,
        "name": (claims.get("name") or "").strip(),
    }


def has_access(u):
    """True when an account carries anything a stranger shouldn't inherit."""
    return u.role != "no_access" or bool(u.can_custom_backhalves)


def clean_oid(value):
    """An Entra object ID as an admin pasted it, lower-cased, or None if it
    isn't a GUID."""
    value = (value or "").strip()
    return value.lower() if GUID.match(value) else None


def new_user_role():
    from ..models import get_setting

    role = (get_setting("entra_default_role") or "no_access").strip()
    return role if role in NEW_USER_ROLES else "no_access"


def match_user(ident):
    """Return (user, how) where how is "linked", "matched" or "new".

    1. The Entra object ID saved on an earlier sign-in, or pasted on the
       account by an admin ahead of time ("linked"). That's the only way an
       account with access links when "entra_require_oid" is on (default).
    2. A first sign-in links only to an account an admin has set to sign in
       with Microsoft and that isn't linked yet, by the full sign-in name
       (UPN), which only the tenant's admins can set. The UPN's domain must
       be in "entra_link_domains" and the UPN must equal the account's
       username or email. The email claim is never used: Microsoft doesn't
       verify it. Password and directory accounts never link by themselves.
       With "entra_require_oid" on, only accounts with no access link this
       way, because a UPN can be reassigned to someone else.
    3. Otherwise a new account ("new"), if "entra_auto_create" is on.

    The local break-glass admin (ADMIN_USERNAME) never links, by any route.
    Raises EntraError when the sign-in should stop.
    """
    from .. import db
    from ..models import User, get_setting_bool

    bg = breakglass_username()
    u = User.query.filter_by(entra_oid=ident["oid"]).first()
    if u is not None:
        if (u.username or "").lower() == bg:
            raise EntraError("This account can't use Sign in with Microsoft. Ask an administrator.")
        return u, "linked"

    domains = _domains()
    upn = ident["upn"] if not ident.get("guest") and _in_domains(ident["upn"], domains) else ""
    found = {}
    if upn:
        cand = User.query.filter(User.auth_type == "entra", User.entra_oid.is_(None))
        for x in cand.filter(db.or_(db.func.lower(User.email) == upn,
                                    db.func.lower(User.username) == upn)).all():
            if (x.username or "").lower() != bg:
                found[x.id] = x
    if len(found) > 1:
        raise EntraError("More than one account matches your Microsoft account. "
                         "Ask an administrator to fix the duplicate.")
    if found:
        u = next(iter(found.values()))
        if get_setting_bool("entra_require_oid") and has_access(u):
            raise EntraError("Your account already has access, so an administrator must add your "
                             "Microsoft Object ID to it before your first Microsoft sign-in.")
        return u, "matched"

    if not get_setting_bool("entra_auto_create") or not upn:
        raise EntraError("You don't have an account yet. Ask an administrator to add you.")
    taken = User.query.filter(db.or_(db.func.lower(User.username) == upn,
                                     db.func.lower(User.email) == upn)).first()
    if taken:
        # A password or directory account (or one linked to someone else)
        # uses this address: an admin decides, the app doesn't guess.
        raise EntraError("An account already uses your sign-in address. Ask an administrator to "
                         "switch it to Sign in with Microsoft.")
    u = User(username=upn, display_name=ident["name"] or upn, email=upn,
             auth_type="entra", role=new_user_role(), entra_oid=ident["oid"], is_active=True)
    db.session.add(u)
    return u, "new"


def apply_sign_in(u, ident):
    """Link the account and fill in what's missing. Returns a list of
    human-readable changes for the log."""
    from .. import db
    from ..models import User

    changes = []
    if not u.entra_oid:
        if u.id is not None:
            # Bind once: if two sign-ins race for the same row, only one wins.
            n = db.session.execute(
                db.update(User).where(User.id == u.id, User.entra_oid.is_(None))
                .values(entra_oid=ident["oid"]).execution_options(synchronize_session=False))
            if n.rowcount != 1:
                raise EntraError("This account was just linked to another Microsoft sign-in. "
                                 "Ask an administrator.")
        u.entra_oid = ident["oid"]
        changes.append(f"linked to Microsoft account {ident['upn'] or ident['oid']}")
    if u.auth_type != "entra":
        changes.append(f"sign-in method {u.auth_type} -> entra")
        u.auth_type = "entra"
    if u.password_hash:
        # Once someone signs in with Microsoft their local password is retired.
        u.password_hash = None
        changes.append("local password removed")
    u.force_password_reset = False
    if not u.email and _in_domains(ident["upn"], _domains()):
        u.email = ident["upn"]
    if (not u.display_name or u.display_name == u.username) and ident["name"]:
        u.display_name = ident["name"]
    return changes
