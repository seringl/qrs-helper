"""Sortable column headers and the admin page for editing a user's details."""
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
    application.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    application.instance_path = tempfile.mkdtemp()
    with application.app_context():
        db.create_all()
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def _user(app, username, role="user", **kw):
    from app import bcrypt, db
    from app.models import User

    kw.setdefault("auth_type", "local")
    if kw["auth_type"] == "local":
        kw.setdefault("password_hash", bcrypt.generate_password_hash("password123").decode())
    with app.app_context():
        u = User(username=username, display_name=kw.pop("display_name", username.title()),
                 role=role, **kw)
        db.session.add(u)
        db.session.commit()
        return u.id


def _login(client, username):
    client.post("/auth/login", data={"username": username, "password": "password123",
                                     "auth_method": "local"})


def _links(app, owner_id):
    """Five links whose order differs by every column."""
    from app import db
    from app.models import BitlyLink, QRCode

    now = _now()
    rows = [
        # title, created_by, created (days ago), clicks, last click (days ago or None)
        ("Bravo", "zed", 400, 50, 200),
        ("alpha", "mike", 300, 5, None),
        ("Charlie", None, 500, 0, None),
        ("delta", "amy", 200, 900, 150),
        ("Echo", "bob", 600, 20, 120),
    ]
    with app.app_context():
        for title, by, created, clicks, last in rows:
            db.session.add(BitlyLink(
                bitly_id=f"go.example.org/{title.lower()}", link=f"https://go.example.org/{title.lower()}",
                long_url="https://example.org/", title=title, created_by=by,
                bitly_created_at=now - timedelta(days=created), total_clicks=clicks,
                last_clicked_at=now - timedelta(days=last) if last is not None else None,
                stats_refreshed_at=now, is_active=True))
        # Charlie was made in QRS Helper by "Owner", who sorts as its creator
        db.session.add(QRCode(user_id=owner_id, generation_mode="shorten", title="Charlie",
                              long_url="https://example.org/", bitly_id="go.example.org/charlie",
                              short_url="https://go.example.org/charlie"))
        db.session.commit()


def _titles(html):
    return re.findall(r'class="fw-semibold">([^<]+)</a>', html)


# ── Library and Stale headers ────────────────────────────────────────────
@pytest.mark.parametrize("query, expected", [
    ("", ["delta", "Bravo", "Echo", "alpha", "Charlie"]),                    # most clicks
    ("?sort=clicks&dir=asc", ["Charlie", "alpha", "Echo", "Bravo", "delta"]),
    ("?sort=title", ["alpha", "Bravo", "Charlie", "delta", "Echo"]),
    ("?sort=title&dir=desc", ["Echo", "delta", "Charlie", "Bravo", "alpha"]),
    ("?sort=created", ["delta", "alpha", "Bravo", "Charlie", "Echo"]),       # newest first
    ("?sort=newest", ["delta", "alpha", "Bravo", "Charlie", "Echo"]),        # old bookmark
    ("?sort=oldest", ["Echo", "Charlie", "Bravo", "alpha", "delta"]),
    ("?sort=created_by", ["delta", "Echo", "alpha", "Charlie", "Bravo"]),    # amy bob mike Owner zed
    ("?sort=last_click", ["Echo", "delta", "Bravo", "Charlie", "alpha"]),    # never-clicked last
    ("?sort=last_click&dir=asc", ["alpha", "Charlie", "Bravo", "delta", "Echo"]),
    ("?sort=bogus&dir=sideways", ["delta", "Bravo", "Echo", "alpha", "Charlie"]),
])
def test_library_sorts_by_column(app, client, query, expected):
    uid = _user(app, "owner")
    _links(app, uid)
    _login(client, "owner")
    assert _titles(client.get("/library/" + query).get_data(as_text=True)) == expected


def test_library_headers_link_and_flip(app, client):
    uid = _user(app, "owner")
    _links(app, uid)
    _login(client, "owner")
    html = client.get("/library/?q=e&sort=title&page=1").get_data(as_text=True)
    # The current column flips direction and keeps the search; page resets
    assert re.search(r'aria-sort="ascending">\s*<a class="sort-link sorted-asc" href="[^"]*dir=desc', html)
    title_href = re.search(r'href="([^"]*sort=title[^"]*)"', html).group(1)
    assert "q=e" in title_href and "page=" not in title_href
    # Another column starts in its own direction (no dir in the link)
    clicks_href = re.search(r'href="([^"]*sort=clicks[^"]*)"', html).group(1)
    assert "dir=" not in clicks_href
    # The search form keeps the sort
    assert 'name="sort" value="title"' in html and 'name="dir" value="asc"' in html


def test_stale_sorts_by_days_quiet_and_other_columns(app, client):
    from app.models import set_setting

    uid = _user(app, "owner")
    _links(app, uid)
    with app.app_context():
        set_setting("stale_link_min_age_days", "90")
        set_setting("stale_link_no_click_days", "90")
    _login(client, "owner")
    # All five are stale. Days quiet (since the last click, or since creation
    # if never clicked): Charlie 500, alpha 300, Bravo 200, delta 150, Echo 120
    assert _titles(client.get("/library/stale").get_data(as_text=True)) == \
        ["Charlie", "alpha", "Bravo", "delta", "Echo"]
    assert _titles(client.get("/library/stale?sort=quiet&dir=asc").get_data(as_text=True)) == \
        ["Echo", "delta", "Bravo", "alpha", "Charlie"]
    assert _titles(client.get("/library/stale?sort=clicks").get_data(as_text=True))[0] == "delta"
    html = client.get("/library/stale").get_data(as_text=True)
    assert 'aria-sort="descending"' in html and "Days quiet" in html
    csv_body = client.get("/library/stale.csv").get_data(as_text=True)
    assert csv_body.index("charlie") < csv_body.index("echo")


def test_in_page_sorting_is_on_the_right_tables(app, client):
    _user(app, "boss", role="admin")
    _login(client, "boss")
    for url in ("/admin/users", "/history/all", "/history/", "/library/mine"):
        assert b"data-sortable" in client.get(url).data, url
    assert b"js/table-sort.js" in client.get("/admin/users").data
    assert client.get("/static/js/table-sort.js").status_code == 200


def test_users_rows_still_save_after_restructure(app, client):
    from app import db
    from app.models import User

    _user(app, "boss", role="admin")
    target = _user(app, "pat")
    _login(client, "boss")
    html = client.get("/admin/users").get_data(as_text=True)
    # Every control in a row points at that row's form, so sorting rows can't
    # separate them from it
    assert f'id="user-{target}"' in html
    assert f'name="role" form="user-{target}"' in html
    client.post(f"/admin/users/{target}", data={"role": "reporter", "auth_type": "local",
                                                "is_active": "on"})
    with app.app_context():
        assert db.session.get(User, target).role == "reporter"


# ── Editing a user's details ─────────────────────────────────────────────
def _edit(client, uid, **data):
    return client.post(f"/admin/users/{uid}/edit", data=data, follow_redirects=True)


def test_admin_renames_another_user(app, client):
    from app import db
    from app.models import User

    _user(app, "boss", role="admin")
    target = _user(app, "joke-name", role="admin", display_name="Joke Name")
    _login(client, "boss")
    page = client.get(f"/admin/users/{target}/edit")
    assert page.status_code == 200 and b"Joke Name" in page.data
    r = _edit(client, target, username="jdoe", display_name="Jane Doe", email="jdoe@example.org")
    assert b"Updated jdoe" in r.data
    with app.app_context():
        u = db.session.get(User, target)
        assert (u.username, u.display_name, u.email) == ("jdoe", "Jane Doe", "jdoe@example.org")
    # The renamed person signs in with the new username
    client.get("/auth/logout")
    _login(client, "jdoe")
    with client.session_transaction() as s:
        assert s.get("_user_id") == str(target)


def test_edit_checks(app, client):
    from app import db
    from app.models import User

    _user(app, "boss", role="admin")
    _user(app, "taken")
    target = _user(app, "pat")
    _login(client, "boss")
    for data, message in [
        ({"username": "Taken", "display_name": "Pat"}, b"Another account already has that username"),
        ({"username": "pat", "display_name": ""}, b"Display name is required"),
        ({"username": "", "display_name": "Pat"}, b"Username is required"),
        ({"username": "pat smith", "display_name": "Pat"}, b"can&#39;t contain spaces"),
        ({"username": "QRSadmin", "display_name": "Pat"}, b"reserved for the built-in admin"),
        ({"username": "pat", "display_name": "Pat", "email": "nope"}, b"doesn&#39;t look right"),
    ]:
        assert message in _edit(client, target, **data).data
    with app.app_context():
        assert db.session.get(User, target).username == "pat"
    assert b"Nothing changed" in _edit(client, target, username="pat", display_name="Pat").data


def test_directory_and_breakglass_usernames_are_locked(app, client):
    from app import db
    from app.models import User

    admin = _user(app, "qrsadmin", role="admin")
    ldap = _user(app, "dirperson", auth_type="ldap")
    _login(client, "qrsadmin")
    assert b"readonly" in client.get(f"/admin/users/{ldap}/edit").data
    _edit(client, ldap, username="renamed", display_name="Dir Person")
    _edit(client, admin, username="renamed-admin", display_name="Break Glass")
    with app.app_context():
        assert db.session.get(User, ldap).username == "dirperson"
        assert db.session.get(User, ldap).display_name == "Dir Person"
        assert db.session.get(User, admin).username == "qrsadmin"
        assert db.session.get(User, admin).display_name == "Break Glass"


def test_only_admins_can_edit(app, client):
    target = _user(app, "pat")
    _user(app, "rita", role="reporter")
    _login(client, "rita")
    assert client.get(f"/admin/users/{target}/edit").status_code in (302, 403)
    assert client.post(f"/admin/users/{target}/edit",
                       data={"username": "x", "display_name": "x"}).status_code in (302, 403)


def test_microsoft_sign_in_keeps_an_admin_edited_name(app):
    """apply_sign_in fills in a name only when it's empty or just the username."""
    from app import db
    from app.models import User
    from app.services import entra

    uid = _user(app, "pat@example.org", auth_type="entra", display_name="Pat (edited)")
    with app.app_context():
        u = db.session.get(User, uid)
        entra.apply_sign_in(u, {"oid": "11111111-2222-3333-4444-555555555555",
                                "upn": "pat@example.org", "name": "Patricia Lee"})
        assert u.display_name == "Pat (edited)"
