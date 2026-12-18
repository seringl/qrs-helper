"""Who made each short link is kept apart from history items, so the
Library, Analytics and My links keep the name after a history item is
deleted, and older names can be brought back from a database copy."""
import gzip
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FLASK_ENV", "development")
os.environ["ENABLE_SCHEDULER"] = "0"


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture()
def app(monkeypatch):
    os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    from app import create_app, db
    from app.admin import routes as admin_routes
    from app.services import setup_service

    monkeypatch.setattr(setup_service, "_dinopass_password", lambda: "x")
    monkeypatch.setattr(admin_routes, "_dinopass_password", lambda: "x")
    application = create_app()
    application.config.update(TESTING=True, WTF_CSRF_ENABLED=False,
                              OUTPUT_FOLDER=tempfile.mkdtemp())
    with application.app_context():
        db.create_all()
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def _user(app, username, role="user", display=None):
    from app import bcrypt, db
    from app.models import User

    with app.app_context():
        u = User(username=username, display_name=display or username.title(), role=role,
                 auth_type="local",
                 password_hash=bcrypt.generate_password_hash("password123").decode())
        db.session.add(u)
        db.session.commit()
        return u.id


def _login(client, username):
    client.post("/auth/login", data={"username": username, "password": "password123",
                                     "auth_method": "local"})


def _item(app, user_id, title, slug):
    from app import db
    from app.models import QRCode

    with app.app_context():
        r = QRCode(user_id=user_id, generation_mode="shortlink_only", title=title,
                   long_url=f"https://example.org/{title}",
                   bitly_id=f"go.example.org/{slug}", short_url=f"https://go.example.org/{slug}")
        db.session.add(r)
        db.session.commit()
        return r.id


def _library(app, slug, title, created_by="api-token-login"):
    from app import db
    from app.models import BitlyLink

    with app.app_context():
        l = BitlyLink(bitly_id=f"go.example.org/{slug}", link=f"https://go.example.org/{slug}",
                      long_url=f"https://example.org/{title}", title=title, total_clicks=5,
                      created_by=created_by, bitly_created_at=_now() - timedelta(days=10),
                      stats_refreshed_at=_now(), is_active=True)
        db.session.add(l)
        db.session.commit()
        return l.id


def _backfill(app):
    from app.services import link_creators

    with app.app_context():
        return link_creators.backfill()


def _delete_history(client, qr_id):
    resp = client.post("/history/delete", data={"ids": [qr_id], "confirm": "yes"},
                       follow_redirects=True)
    assert b"Deleted 1 item" in resp.data


# ── Creating a link records its creator ──────────────────────────────────
def test_creating_a_short_link_records_the_creator(app, client, monkeypatch):
    from app import db
    from app.models import BitlyDomain, LinkCreator, QRCode
    from app.services import bitly

    monkeypatch.setattr(bitly, "shorten", lambda *a, **k: {
        "link": "https://go.example.org/new1", "id": "go.example.org/new1", "raw": {}})
    with app.app_context():
        d = BitlyDomain(domain="go.example.org", is_active=True)
        db.session.add(d)
        db.session.commit()
        domain_id = d.id
    _user(app, "amy", display="Amy Adams")
    _login(client, "amy")
    resp = client.post("/create", data={"mode": "shortlink_only", "title": "New one",
                                        "long_url": "https://example.org/new",
                                        "bitly_domain_id": str(domain_id)})
    assert resp.status_code in (200, 302), resp.get_data(as_text=True)[:500]
    with app.app_context():
        qr = QRCode.query.filter_by(bitly_id="go.example.org/new1").one()
        lc = LinkCreator.query.filter_by(bitly_id="go.example.org/new1").one()
        assert lc.user_id == qr.user_id and lc.qr_code_id == qr.id
        assert lc.creator_name == "Amy Adams" and lc.creator_username == "amy"
        assert lc.source == "app"


# ── Deleting history keeps the name ──────────────────────────────────────
def test_library_keeps_the_name_after_the_history_item_is_deleted(app, client):
    uid = _user(app, "amy", display="Amy Adams")
    qr = _item(app, uid, "flyer", "flyer")
    link_id = _library(app, "flyer", "flyer")
    assert _backfill(app) == 1
    _login(client, "amy")
    _delete_history(client, qr)

    html = client.get("/library/").get_data(as_text=True)
    assert 'Amy Adams <span class="text-muted">(QRS Helper)</span>' in html
    assert "api-token-login" not in html

    detail = client.get(f"/library/{link_id}").get_data(as_text=True)
    assert "Amy Adams in QRS Helper" in detail and "history item deleted" in detail
    assert "open record" not in detail

    # search by the creator's name still finds it
    assert 'Amy Adams <span class="text-muted">(QRS Helper)</span>' in client.get("/library/?q=adams").get_data(as_text=True)

    # My links and Analytics "Made by me" still list it
    mine = client.get("/library/mine").get_data(as_text=True)
    assert "flyer" in mine and "haven&#39;t created any" not in mine
    stats = client.get("/stats/?show=mine").get_data(as_text=True)
    assert "flyer" in stats and 'Amy Adams <span class="text-muted">(QRS Helper)</span>' in stats


def test_stale_csv_keeps_the_username(app, client):
    from app import db
    from app.models import BitlyLink

    uid = _user(app, "amy")
    qr = _item(app, uid, "old", "old")
    _library(app, "old", "old")
    with app.app_context():
        l = BitlyLink.query.one()
        l.total_clicks, l.bitly_created_at = 0, _now() - timedelta(days=900)
        db.session.commit()
    _backfill(app)
    _login(client, "amy")
    _delete_history(client, qr)
    csv_text = client.get("/library/stale.csv").get_data(as_text=True)
    assert "go.example.org/old" in csv_text and ",amy," in csv_text


def test_link_never_made_here_shows_bitlys_creator(app, client):
    _user(app, "amy")
    link_id = _library(app, "direct", "direct", created_by="someone-in-bitly")
    _login(client, "amy")
    detail = client.get(f"/library/{link_id}").get_data(as_text=True)
    assert "someone-in-bitly (made directly in Bitly)" in detail


# ── Backfill and import ──────────────────────────────────────────────────
def test_backfill_uses_the_oldest_item_and_is_idempotent(app):
    from app.models import LinkCreator

    a = _user(app, "amy")
    b = _user(app, "bob")
    _item(app, a, "first", "shared")
    _item(app, b, "second", "shared")
    _item(app, b, "other", "other")
    assert _backfill(app) == 2
    assert _backfill(app) == 0
    with app.app_context():
        assert LinkCreator.query.filter_by(bitly_id="go.example.org/shared").one().user_id == a
        assert LinkCreator.query.filter_by(bitly_id="go.example.org/other").one().source == "backfill"


def test_init_app_backfills(app):
    from app.models import LinkCreator
    from app.services import setup_service

    uid = _user(app, "amy")
    _item(app, uid, "flyer", "flyer")
    setup_service.initialize(app)
    with app.app_context():
        assert LinkCreator.query.count() == 1


def _old_copy(app, gz=False):
    """A copy of the database as it is now (stands in for a backup)."""
    from app import db

    with app.app_context():
        src = db.engine.url.database
    fd, dst = tempfile.mkstemp(suffix=".sqlite3")
    os.close(fd)
    s = sqlite3.connect(src)
    d = sqlite3.connect(dst)
    s.backup(d)
    s.close()
    d.close()
    if gz:
        with open(dst, "rb") as f, gzip.open(dst + ".gz", "wb") as out:
            shutil.copyfileobj(f, out)
        return dst + ".gz"
    return dst


@pytest.mark.parametrize("gz", [False, True])
def test_import_brings_back_names_from_an_older_copy(app, client, gz):
    from app import db
    from app.models import LinkCreator

    uid = _user(app, "amy", display="Amy Adams")
    qr = _item(app, uid, "flyer", "flyer")
    link_id = _library(app, "flyer", "flyer")
    backup = _old_copy(app, gz=gz)
    # The history item is deleted before link_creators existed
    _login(client, "amy")
    _delete_history(client, qr)
    with app.app_context():
        LinkCreator.query.delete()
        db.session.commit()
    assert "Amy Adams in QRS Helper" not in client.get(f"/library/{link_id}").get_data(as_text=True)

    result = app.test_cli_runner().invoke(args=["import-link-creators", backup])
    assert result.exit_code == 0, result.output
    assert "Added the creator for 1 link(s); 0 already had one." in result.output
    assert "Amy Adams in QRS Helper" in client.get(f"/library/{link_id}").get_data(as_text=True)

    again = app.test_cli_runner().invoke(args=["import-link-creators", backup])
    assert "Added the creator for 0 link(s); 1 already had one." in again.output


def test_import_keeps_a_saved_name_for_a_user_no_longer_here(app):
    from app import db
    from app.models import LinkCreator, QRCode, User
    from app.services import link_creators

    uid = _user(app, "gone", display="Gone Person")
    _item(app, uid, "flyer", "flyer")
    backup = _old_copy(app)
    with app.app_context():
        QRCode.query.delete()
        db.session.delete(db.session.get(User, uid))
        db.session.commit()
        assert link_creators.import_from_db(backup) == (1, 0)
        row = LinkCreator.query.one()
        assert row.user_id is None and row.label == "Gone Person" and row.username == "gone"
