"""Communications role, deleting history items, Analytics over every
Library link, and the sort-header icons."""
import os
import re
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


def _user(app, username, role="user"):
    from app import bcrypt, db
    from app.models import User

    with app.app_context():
        u = User(username=username, display_name=username.title(), role=role, auth_type="local",
                 password_hash=bcrypt.generate_password_hash("password123").decode())
        db.session.add(u)
        db.session.commit()
        return u.id


def _login(client, username):
    client.post("/auth/login", data={"username": username, "password": "password123",
                                     "auth_method": "local"})


def _item(app, user_id, title, slug=None, clicks=0):
    """A history item, with files on disk and harvested clicks."""
    from app import db
    from app.models import LinkClick, QRCode

    with app.app_context():
        r = QRCode(user_id=user_id, generation_mode="full_card" if slug else "qr_only",
                   title=title, long_url=f"https://example.org/{title}",
                   bitly_id=f"go.example.org/{slug}" if slug else None,
                   short_url=f"https://go.example.org/{slug}" if slug else None)
        db.session.add(r)
        db.session.flush()
        folder = os.path.join(app.config["OUTPUT_FOLDER"], f"qr_{r.id}")
        os.makedirs(folder)
        r.zip_path = os.path.join(folder, "package.zip")
        open(r.zip_path, "w").write("zip")
        for _ in range(clicks):
            db.session.add(LinkClick(qr_code_id=r.id, clicked_at=_now(), device_type="Mobile"))
        db.session.commit()
        return r.id


def _library(app, slug, title, clicks=0, daily=()):
    from app import db
    from app.models import BitlyLink, BitlyLinkDaily

    with app.app_context():
        l = BitlyLink(bitly_id=f"go.example.org/{slug}", link=f"https://go.example.org/{slug}",
                      long_url=f"https://example.org/{title}", title=title, total_clicks=clicks,
                      bitly_created_at=_now() - timedelta(days=400), stats_refreshed_at=_now(),
                      is_active=True)
        db.session.add(l)
        db.session.flush()
        for days_ago, n in daily:
            db.session.add(BitlyLinkDaily(bitly_link_id=l.id,
                                          day=(_now() - timedelta(days=days_ago)).date(), clicks=n))
        db.session.commit()
        return l.id


# ── Roles ────────────────────────────────────────────────────────────────
def test_communications_role_pages(app, client):
    _user(app, "pio", role="comms")
    _login(client, "pio")
    for url in ("/admin/logos", "/admin/templates", "/admin/qr-design",
                "/admin/library-settings", "/history/all"):
        assert client.get(url).status_code == 200, url
    for url in ("/admin/users", "/admin/settings", "/admin/domains"):
        assert client.get(url).status_code == 403, url
    assert client.get("/admin/").headers["Location"].endswith("/admin/logos")
    html = client.get("/admin/logos").get_data(as_text=True)
    assert "Library Settings" in html and "App Settings" not in html
    assert "/admin/users" not in html


def test_users_and_reporters_stay_out_of_admin_pages(app, client):
    _user(app, "rep", role="reporter")
    _login(client, "rep")
    for url in ("/admin/logos", "/admin/library-settings", "/admin/qr-design"):
        assert client.get(url).status_code == 403, url
    assert client.get("/history/all").status_code == 200
    assert b">Admin<" not in client.get("/").data


def test_library_settings_save_and_check(app, client):
    from app.models import get_setting

    _user(app, "pio", role="comms")
    _login(client, "pio")
    client.post("/admin/library-settings", data={
        "stale_link_min_age_days": "120", "stale_link_no_click_days": "60",
        "retired_link_url": "https://example.org/retired"})
    with app.app_context():
        assert get_setting("stale_link_min_age_days") == "120"
        assert get_setting("stale_link_no_click_days") == "60"
        assert get_setting("retired_link_url") == "https://example.org/retired"
    resp = client.post("/admin/library-settings", data={
        "stale_link_min_age_days": "0", "stale_link_no_click_days": "60",
        "retired_link_url": ""}, follow_redirects=True)
    assert b"Nothing was changed" in resp.data
    client.post("/admin/library-settings", data={
        "stale_link_min_age_days": "30", "stale_link_no_click_days": "60",
        "retired_link_url": "not a link"})
    with app.app_context():
        assert get_setting("stale_link_min_age_days") == "120"


def test_users_page_shows_role_names_and_guide(app, client):
    _user(app, "boss", role="admin")
    _login(client, "boss")
    html = client.get("/admin/users").get_data(as_text=True)
    assert '<option value="comms"' in html and ">Communications</option>" in html
    assert "What each role can do" in html


# ── Deleting history items ───────────────────────────────────────────────
def _gone(app, qr_id):
    from app import db
    from app.models import LinkClick, QRCode

    with app.app_context():
        return (db.session.get(QRCode, qr_id) is None
                and LinkClick.query.filter_by(qr_code_id=qr_id).count() == 0
                and not os.path.exists(os.path.join(app.config["OUTPUT_FOLDER"], f"qr_{qr_id}")))


def test_delete_several_own_items(app, client, monkeypatch):
    from app.services import bitly

    monkeypatch.setattr(bitly, "archive_bitlink", lambda b: pytest.fail("no Bitly call"))
    uid = _user(app, "amy")
    a = _item(app, uid, "test-one", clicks=3)
    b = _item(app, uid, "test-two", slug="two", clicks=2)
    keep = _item(app, uid, "real")
    _login(client, "amy")
    page = client.get(f"/history/delete?ids={a}&ids={b}").get_data(as_text=True)
    assert "Delete 2 items" in page and "Also retire the short link" in page
    resp = client.post("/history/delete", data={"ids": [a, b], "confirm": "yes"},
                       follow_redirects=True)
    assert b"Deleted 2 items." in resp.data
    assert _gone(app, a) and _gone(app, b) and not _gone(app, keep)
    html = client.get("/history/").get_data(as_text=True)
    assert "test-one" not in html and "real" in html


def test_delete_needs_the_confirm_box(app, client):
    uid = _user(app, "amy")
    a = _item(app, uid, "x")
    _login(client, "amy")
    client.post("/history/delete", data={"ids": [a]})
    assert not _gone(app, a)


def test_users_cannot_delete_others_items_but_comms_can(app, client):
    owner = _user(app, "amy")
    _user(app, "bob")
    _user(app, "pio", role="comms")
    a = _item(app, owner, "amy-item")
    _login(client, "bob")
    assert client.get(f"/history/delete?ids={a}").status_code == 403
    assert client.post("/history/delete", data={"ids": [a], "confirm": "yes"}).status_code == 403
    assert not _gone(app, a)
    client.get("/auth/logout")
    _login(client, "pio")
    client.post("/history/delete", data={"ids": [a], "confirm": "yes", "back": "all"})
    assert _gone(app, a)


def test_delete_with_retire_archives_the_short_link(app, client, monkeypatch):
    from app import db
    from app.models import BitlyLink
    from app.services import bitly

    calls = []
    monkeypatch.setattr(bitly, "redirect_bitlink", lambda b, u: calls.append(("redirect", b, u)))
    monkeypatch.setattr(bitly, "archive_bitlink", lambda b: calls.append(("archive", b)))
    uid = _user(app, "amy")
    lid = _library(app, "test1", "test1")
    a = _item(app, uid, "test1", slug="test1")
    shared_a = _item(app, uid, "shared", slug="shared")
    _item(app, uid, "shared-too", slug="shared")  # same short link, not deleted
    _login(client, "amy")
    resp = client.post("/history/delete", data={
        "ids": [a, shared_a], "confirm": "yes", "retire_links": "yes",
        "retired_url": "https://example.org/retired"}, follow_redirects=True)
    assert b"Retired and archived 1 short link" in resp.data
    assert b"another item still uses it" in resp.data
    assert calls == [("redirect", "go.example.org/test1", "https://example.org/retired"),
                     ("archive", "go.example.org/test1")]
    assert _gone(app, a) and _gone(app, shared_a)
    with app.app_context():
        link = db.session.get(BitlyLink, lid)
        assert not link.is_active and link.retired_from_url == "https://example.org/test1"


def test_retire_needs_an_address_and_failure_keeps_the_item(app, client, monkeypatch):
    from app.services import bitly

    uid = _user(app, "amy")
    a = _item(app, uid, "t", slug="t")
    _login(client, "amy")
    client.post("/history/delete", data={"ids": [a], "confirm": "yes", "retire_links": "yes",
                                         "retired_url": ""})
    assert not _gone(app, a)

    def fail(b, u):
        raise bitly.BitlyError("no redirects left")
    monkeypatch.setattr(bitly, "redirect_bitlink", fail)
    resp = client.post("/history/delete", data={
        "ids": [a], "confirm": "yes", "retire_links": "yes",
        "retired_url": "https://example.org/retired"}, follow_redirects=True)
    assert b"no redirects left" in resp.data
    assert not _gone(app, a)


# ── Analytics ────────────────────────────────────────────────────────────
def _link_titles(html):
    return re.findall(r'class="fw-semibold">([^<]+)</a>', html)


def test_analytics_shows_every_library_link_and_filters(app, client):
    from app import db
    from app.models import BitlyLink, Favorite

    uid = _user(app, "amy")
    _library(app, "mine", "Mine", clicks=10, daily=[(1, 4), (40, 6)])
    fav = _library(app, "fav", "Fav", clicks=5, daily=[(2, 5)])
    _library(app, "other", "Other", clicks=7)
    _item(app, uid, "Mine", slug="mine", clicks=2)
    with app.app_context():
        db.session.add(Favorite(user_id=uid, bitly_link_id=fav))
        db.session.add(BitlyLink(bitly_id="go.example.org/gone", link="x", title="Gone",
                                 is_active=False))
        db.session.commit()
    _login(client, "amy")

    html = client.get("/stats/").get_data(as_text=True)
    assert sorted(_link_titles(html)) == ["Fav", "Mine", "Other"]
    assert "3 links · 22 lifetime clicks · 9 in the last 30 days" in html
    html = client.get("/stats/?show=mine").get_data(as_text=True)
    assert _link_titles(html) == ["Mine"]
    assert "1 link · 10 lifetime clicks · 4 in the last 30 days" in html
    assert '"devices": [["Mobile", 2]]' in html
    assert _link_titles(client.get("/stats/?show=favorites").get_data(as_text=True)) == ["Fav"]
    assert _link_titles(client.get("/stats/?q=oth").get_data(as_text=True)) == ["Other"]
    # Sorted on the server, with header links like the Library
    html = client.get("/stats/?sort=clicks&dir=asc").get_data(as_text=True)
    assert _link_titles(html) == ["Fav", "Other", "Mine"]


# ── Sort headers and static files ────────────────────────────────────────
def test_sort_headers_use_icons_and_static_urls_are_versioned(app, client):
    _user(app, "amy")
    _login(client, "amy")
    html = client.get("/library/").get_data(as_text=True)
    assert 'class="sort-icon"' in html and "▲" not in html and "↕" not in html
    assert re.search(r'css/app\.css\?v=\d+', html)
    assert re.search(r'js/table-sort\.js\?v=\d+', html)
