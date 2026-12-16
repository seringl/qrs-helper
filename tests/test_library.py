"""Link Library: Bitly import, lifetime stats, favorites, My links, stale links.

All Bitly calls are faked; no network access.
"""
import os
import tempfile
from datetime import date, datetime, timedelta, timezone

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FLASK_ENV", "development")
os.environ["ENABLE_SCHEDULER"] = "0"
os.environ["BITLY_REQUEST_INTERVAL_SEC"] = "0"


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _bitly_ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S+0000")


@pytest.fixture()
def app(monkeypatch):
    os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")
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


def _login(app, client, username="alice", role="user"):
    from app import bcrypt, db
    from app.models import User

    with app.app_context():
        user = User(username=username, display_name=username.title(), auth_type="local",
                    role=role,
                    password_hash=bcrypt.generate_password_hash("password123").decode())
        db.session.add(user)
        db.session.commit()
        uid = user.id
    client.post("/auth/login", data={"username": username, "password": "password123",
                                     "auth_method": "local"})
    return uid


class FakeBitly:
    """Stands in for the read-only Bitly helpers used by library_sync."""

    def __init__(self):
        now = _now()
        self.groups = [{"guid": "G1", "name": "City", "is_active": True},
                       {"guid": "G2", "name": "Parks", "is_active": True}]
        self.links = {
            "G1": [
                {"id": "go.example.org/busy", "link": "https://go.example.org/busy",
                 "long_url": "https://example.org/busy", "title": "Busy page",
                 "created_at": _bitly_ts(now - timedelta(days=400)),
                 "created_by": "cityweb", "archived": False, "tags": ["events"],
                 "custom_bitlinks": ["https://go.example.org/events"]},
                {"id": "go.example.org/quiet", "link": "https://go.example.org/quiet",
                 "long_url": "https://example.org/quiet", "title": "Quiet page",
                 "created_at": _bitly_ts(now - timedelta(days=300)),
                 "created_by": "cityweb", "archived": False, "tags": [],
                 "custom_bitlinks": []},
            ],
            "G2": [
                {"id": "bit.ly/parks", "link": "https://bit.ly/parks",
                 "long_url": "https://example.org/parks", "title": "Parks",
                 "created_at": _bitly_ts(now - timedelta(days=10)),
                 "created_by": "parksdept", "archived": False, "tags": [],
                 "custom_bitlinks": []},
            ],
        }
        today = now.date()
        self.daily = {
            "go.example.org/busy": [(today - timedelta(days=2), 5),
                              (today - timedelta(days=200), 40)],
            "go.example.org/quiet": [(today - timedelta(days=250), 3)],
            "bit.ly/parks": [],
        }
        # Lifetime totals can exceed the daily history Bitly returns.
        self.totals = {"go.example.org/busy": 120, "go.example.org/quiet": 3, "bit.ly/parks": 0}
        self.calls = {"summary": 0, "daily": 0}
        self.rate_limit_after = None

    def install(self, monkeypatch):
        from app.services import bitly

        monkeypatch.setattr(bitly, "list_groups", lambda: self.groups)
        monkeypatch.setattr(bitly, "iter_group_bitlinks",
                            lambda guid, page_size=100: iter(list(self.links.get(guid, []))))

        def summary(bid):
            self.calls["summary"] += 1
            if self.rate_limit_after is not None and self.calls["summary"] > self.rate_limit_after:
                raise bitly.BitlyRateLimited("429")
            return self.totals[bid]

        def daily(bid):
            self.calls["daily"] += 1
            return list(self.daily[bid])

        monkeypatch.setattr(bitly, "get_clicks_summary", summary)
        monkeypatch.setattr(bitly, "get_daily_clicks", daily)
        return self


def test_sync_imports_all_groups_with_lifetime_stats(app, monkeypatch):
    from app.models import BitlyLink
    from app.services.library_sync import sync_library

    fake = FakeBitly().install(monkeypatch)
    summary = sync_library(app)
    assert summary["imported"] == 3 and summary["new"] == 3
    assert summary["refreshed"] == 3
    with app.app_context():
        busy = BitlyLink.query.filter_by(bitly_id="go.example.org/busy").one()
        assert busy.total_clicks == 120               # summary total, not history sum
        assert busy.display_link == "https://go.example.org/events"
        assert busy.last_clicked_at.date() == _now().date() - timedelta(days=2)
        assert busy.tags == ["events"]
        parks = BitlyLink.query.filter_by(bitly_id="bit.ly/parks").one()
        assert parks.total_clicks == 0 and parks.last_clicked_at is None
    assert fake.calls == {"summary": 3, "daily": 3}


def test_unchanged_links_cost_one_call(app, monkeypatch):
    from app.models import BitlyLink
    from app import db
    from app.services.library_sync import sync_library

    fake = FakeBitly().install(monkeypatch)
    sync_library(app)
    fake.calls = {"summary": 0, "daily": 0}
    fake.totals["go.example.org/quiet"] = 4               # one new click
    fake.daily["go.example.org/quiet"].append((_now().date(), 1))
    sync_library(app)
    assert fake.calls["summary"] == 3
    assert fake.calls["daily"] == 1                  # only the changed link
    with app.app_context():
        quiet = BitlyLink.query.filter_by(bitly_id="go.example.org/quiet").one()
        assert quiet.total_clicks == 4
        assert quiet.last_clicked_at.date() == _now().date()


def test_archived_or_missing_links_become_inactive_and_return(app, monkeypatch):
    from app.models import BitlyLink
    from app.services.library_sync import sync_library

    fake = FakeBitly().install(monkeypatch)
    sync_library(app)
    removed = fake.links["G2"].pop()
    summary = sync_library(app)
    assert summary["deactivated"] == 1
    with app.app_context():
        assert BitlyLink.query.filter_by(bitly_id="bit.ly/parks").one().is_active is False
    fake.links["G2"].append(removed)
    sync_library(app)
    with app.app_context():
        assert BitlyLink.query.filter_by(bitly_id="bit.ly/parks").one().is_active is True


def test_rate_limit_stops_run_and_resumes(app, monkeypatch):
    from app.models import BitlyLink
    from app.services.library_sync import sync_library

    fake = FakeBitly().install(monkeypatch)
    fake.rate_limit_after = 1
    summary = sync_library(app)
    assert summary["rate_limited"] is True and summary["refreshed"] == 1
    fake.rate_limit_after = None
    sync_library(app)
    with app.app_context():
        assert BitlyLink.query.filter(BitlyLink.stats_refreshed_at.is_(None)).count() == 0


def test_group_filter_env(app, monkeypatch):
    from app.models import BitlyLink
    from app.services.library_sync import sync_library

    FakeBitly().install(monkeypatch)
    monkeypatch.setenv("BITLY_LIBRARY_GROUP_GUIDS", "G2")
    sync_library(app)
    with app.app_context():
        assert [l.bitly_id for l in BitlyLink.query.all()] == ["bit.ly/parks"]


def test_library_pages_visible_to_any_user(app, client, monkeypatch):
    from app.services.library_sync import sync_library

    FakeBitly().install(monkeypatch)
    sync_library(app)
    _login(app, client, "bob", role="user")
    resp = client.get("/library/")
    assert resp.status_code == 200
    assert b"Busy page" in resp.data and b"Parks" in resp.data
    assert client.get("/library/?q=parks").data.count(b"Quiet page") == 0
    assert client.get("/library/?domain=bit.ly&sort=newest").status_code == 200

    from app.models import BitlyLink
    with app.app_context():
        busy_id = BitlyLink.query.filter_by(bitly_id="go.example.org/busy").one().id
    detail = client.get(f"/library/{busy_id}")
    assert detail.status_code == 200
    assert b"120" in detail.data                       # lifetime total
    assert b"cityweb" in detail.data                   # made directly in Bitly


def test_detail_charts_cover_whole_life_and_load_zoom(app, client, monkeypatch):
    """The daily chart gets every day from creation to today (zeros filled),
    so the page can zoom from 90 days out to the lifetime."""
    import json
    import re

    from app.services.library_sync import sync_library

    fake = FakeBitly().install(monkeypatch)
    sync_library(app)
    _login(app, client, "bob", role="user")

    from app.models import BitlyLink
    with app.app_context():
        busy = BitlyLink.query.filter_by(bitly_id="go.example.org/busy").one()
        busy_id, created = busy.id, busy.bitly_created_at.date()
    html = client.get(f"/library/{busy_id}").get_data(as_text=True)
    assert "vendor/chartjs-plugin-zoom.min.js" in html
    assert "js/library-charts.js" in html
    chart = json.loads(re.search(
        r'<script type="application/json" id="library-chart-data">(.*?)</script>', html, re.S
    ).group(1))
    labels, values = chart["daily_labels"], chart["daily_values"]
    assert labels[0] == created.isoformat()
    assert labels[-1] == _now().date().isoformat()
    assert len(labels) == len(values) == (_now().date() - created).days + 1
    assert sum(values) == sum(c for _, c in fake.daily["go.example.org/busy"]) == 45
    assert sum(chart["monthly_values"]) == 45
    assert 0 in values                                  # gaps are filled with zeros


def test_no_access_user_cannot_browse(app, client):
    _login(app, client, "pending", role="no_access")
    assert client.get("/library/").status_code == 403


def test_favorites_add_remove_and_my_links(app, client, monkeypatch):
    from app import db
    from app.models import BitlyLink, Favorite, QRCode
    from app.services.library_sync import sync_library

    FakeBitly().install(monkeypatch)
    uid = _login(app, client, "carol", role="user")
    with app.app_context():
        db.session.add(QRCode(user_id=uid, generation_mode="shortlink_only",
                              title="Carol's quiet link", long_url="https://example.org/quiet",
                              short_url="https://go.example.org/quiet", bitly_id="go.example.org/quiet"))
        db.session.commit()
    sync_library(app)
    with app.app_context():
        busy_id = BitlyLink.query.filter_by(bitly_id="go.example.org/busy").one().id

    resp = client.post(f"/library/{busy_id}/favorite", data={"action": "add", "next": "/library/"})
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/library/")
    client.post(f"/library/{busy_id}/favorite", data={"action": "add"})   # idempotent
    with app.app_context():
        assert Favorite.query.filter_by(user_id=uid).count() == 1

    mine = client.get("/library/mine")
    assert b"Busy page" in mine.data                      # favorite
    assert b"Carol&#39;s quiet link" in mine.data         # created in the app
    assert b"(QRS Helper)" in client.get("/library/").data

    assert b"Busy page" in client.get("/library/?favorites=1").data
    assert b"Quiet page" not in client.get("/library/?favorites=1").data

    client.post(f"/library/{busy_id}/favorite", data={"action": "remove"})
    with app.app_context():
        assert Favorite.query.filter_by(user_id=uid).count() == 0


def test_favorite_redirect_rejects_other_sites(app, client, monkeypatch):
    from app.models import BitlyLink
    from app.services.library_sync import sync_library

    FakeBitly().install(monkeypatch)
    sync_library(app)
    _login(app, client, "dave")
    with app.app_context():
        lid = BitlyLink.query.first().id
    for bad in ("https://evil.example/", "//evil.example/", "/\\evil.example"):
        resp = client.post(f"/library/{lid}/favorite", data={"next": bad})
        assert "evil" not in resp.headers["Location"]


def test_stale_links_default_thresholds(app, client, monkeypatch):
    from app.services.library_sync import sync_library

    FakeBitly().install(monkeypatch)
    sync_library(app)
    _login(app, client, "erin")
    page = client.get("/library/stale")
    assert page.status_code == 200
    # quiet: 300 days old, last click 250 days ago → stale
    # busy: clicked 2 days ago → not stale; parks: only 10 days old → not stale
    assert b"Quiet page" in page.data
    assert b"Busy page" not in page.data
    assert b"Parks" not in page.data
    csv_body = client.get("/library/stale.csv").data.decode()
    assert "https://go.example.org/quiet" in csv_body and "go.example.org/busy" not in csv_body


def test_stale_thresholds_are_configurable(app, client, monkeypatch):
    from app.models import set_setting
    from app.services.library_sync import sync_library

    FakeBitly().install(monkeypatch)
    sync_library(app)
    with app.app_context():
        set_setting("stale_link_min_age_days", "5")
        set_setting("stale_link_no_click_days", "1")
    _login(app, client, "frank")
    page = client.get("/library/stale").data
    assert b"Busy page" in page and b"Parks" in page and b"Quiet page" in page


RETIRED = "https://www.example.org/retired-link"


def _install_bitly_writes(monkeypatch, fake, fail_redirect=False, fail_archive=False):
    """Fake bitly.redirect_bitlink / archive_bitlink. Archived links stop
    coming back from the group listing, as with the real archived=off query."""
    from app.services import bitly

    calls = []

    def redirect_(bid, url):
        calls.append(("redirect", bid, url))
        if fail_redirect:
            raise bitly.BitlyError("Bitly redirect failed (402): UPGRADE_REQUIRED")
        for links in fake.links.values():
            for raw in links:
                if raw["id"] == bid:
                    raw["long_url"] = url
        return {"id": bid, "long_url": url}

    def archive(bid):
        calls.append(("archive", bid))
        if fail_archive:
            raise bitly.BitlyError("Bitly archive failed (500): oops")
        for links in fake.links.values():
            links[:] = [raw for raw in links if raw["id"] != bid]
        return {"id": bid, "archived": True}

    monkeypatch.setattr(bitly, "redirect_bitlink", redirect_)
    monkeypatch.setattr(bitly, "archive_bitlink", archive)
    return calls


def _ids(app):
    from app.models import BitlyLink
    with app.app_context():
        return (BitlyLink.query.filter_by(bitly_id="go.example.org/quiet").one().id,
                BitlyLink.query.filter_by(bitly_id="go.example.org/busy").one().id)


def test_stale_link_is_retired_then_archived(app, client, monkeypatch):
    from app.models import BitlyLink, set_setting
    from app.services.library_sync import sync_library

    fake = FakeBitly().install(monkeypatch)
    calls = _install_bitly_writes(monkeypatch, fake)
    sync_library(app)
    uid = _login(app, client, "fran")
    quiet_id, busy_id = _ids(app)
    with app.app_context():
        set_setting("retired_link_url", RETIRED)

    page = client.get(f"/library/{quiet_id}").data
    assert b"Delete link" in page and RETIRED.encode() in page      # prefilled default
    assert b"Delete link" not in client.get(f"/library/{busy_id}").data

    # Refused: no confirmation, not stale, missing or bad retired address
    client.post(f"/library/{quiet_id}/delete", data={"retired_url": RETIRED})
    client.post(f"/library/{busy_id}/delete", data={"confirm": "yes", "retired_url": RETIRED})
    client.post(f"/library/{quiet_id}/delete", data={"confirm": "yes", "retired_url": ""})
    client.post(f"/library/{quiet_id}/delete",
                data={"confirm": "yes", "retired_url": "javascript:alert(1)"})
    assert calls == []

    # A per-link address overrides the default
    custom = "https://example.org/moved"
    resp = client.post(f"/library/{quiet_id}/delete",
                       data={"confirm": "yes", "retired_url": custom})
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/library/stale")
    assert calls == [("redirect", "go.example.org/quiet", custom), ("archive", "go.example.org/quiet")]
    with app.app_context():
        quiet = db_get(BitlyLink, quiet_id)
        assert not quiet.is_active and quiet.removed_by_id == uid and quiet.removed_at
        assert quiet.long_url == custom
        assert quiet.retired_from_url == "https://example.org/quiet"
    assert b"Quiet page" not in client.get("/library/stale").data
    assert b"Quiet page" not in client.get("/library/").data
    detail = client.get(f"/library/{quiet_id}").data
    assert b"archived in Bitly" in detail and b"https://example.org/quiet" in detail

    # Next sync: Bitly no longer lists it, so it stays deleted
    sync_library(app)
    with app.app_context():
        assert not db_get(BitlyLink, quiet_id).is_active

    # Unarchived in Bitly later → back in the Library, deletion note cleared
    fake.links["G1"].append({"id": "go.example.org/quiet", "link": "https://go.example.org/quiet",
                             "long_url": custom, "title": "Quiet page",
                             "created_at": _bitly_ts(_now() - timedelta(days=300)),
                             "created_by": "cityweb", "archived": False, "tags": [],
                             "custom_bitlinks": []})
    sync_library(app)
    with app.app_context():
        quiet = db_get(BitlyLink, quiet_id)
        assert quiet.is_active and quiet.removed_at is None and quiet.removed_by_id is None


def test_failed_redirect_changes_nothing(app, client, monkeypatch):
    from app.models import BitlyLink
    from app.services.library_sync import sync_library

    fake = FakeBitly().install(monkeypatch)
    calls = _install_bitly_writes(monkeypatch, fake, fail_redirect=True)
    sync_library(app)
    _login(app, client, "gil")
    quiet_id, _ = _ids(app)
    resp = client.post(f"/library/{quiet_id}/delete",
                       data={"confirm": "yes", "retired_url": RETIRED}, follow_redirects=True)
    assert b"wasn&#39;t archived" in resp.data and b"UPGRADE_REQUIRED" in resp.data
    assert [c[0] for c in calls] == ["redirect"]                       # never archived
    with app.app_context():
        quiet = db_get(BitlyLink, quiet_id)
        assert quiet.is_active and quiet.removed_at is None
        assert quiet.long_url == "https://example.org/quiet" and quiet.retired_from_url is None


def test_failed_archive_keeps_link_and_retry_skips_redirect(app, client, monkeypatch):
    from app.models import BitlyLink
    from app.services.library_sync import sync_library

    fake = FakeBitly().install(monkeypatch)
    calls = _install_bitly_writes(monkeypatch, fake, fail_archive=True)
    sync_library(app)
    _login(app, client, "ivy")
    quiet_id, _ = _ids(app)
    resp = client.post(f"/library/{quiet_id}/delete",
                       data={"confirm": "yes", "retired_url": RETIRED}, follow_redirects=True)
    assert b"still in the Library" in resp.data
    with app.app_context():
        quiet = db_get(BitlyLink, quiet_id)
        assert quiet.is_active and quiet.long_url == RETIRED

    # Retry once Bitly works: no second redirect (saves a monthly redirect)
    calls.clear()
    _install_bitly_writes(monkeypatch, fake)
    from app.services import bitly
    seen = []
    orig_redirect, orig_archive = bitly.redirect_bitlink, bitly.archive_bitlink
    monkeypatch.setattr(bitly, "redirect_bitlink", lambda b, u: seen.append("redirect") or orig_redirect(b, u))
    monkeypatch.setattr(bitly, "archive_bitlink", lambda b: seen.append("archive") or orig_archive(b))
    client.post(f"/library/{quiet_id}/delete", data={"confirm": "yes", "retired_url": RETIRED})
    assert seen == ["archive"]
    with app.app_context():
        assert not db_get(BitlyLink, quiet_id).is_active


def test_no_access_user_cannot_delete(app, client, monkeypatch):
    from app.services.library_sync import sync_library

    fake = FakeBitly().install(monkeypatch)
    calls = _install_bitly_writes(monkeypatch, fake)
    sync_library(app)
    _login(app, client, "hal", role="no_access")
    quiet_id, _ = _ids(app)
    resp = client.post(f"/library/{quiet_id}/delete",
                       data={"confirm": "yes", "retired_url": RETIRED})
    assert resp.status_code == 403 and calls == []


def test_retired_link_setting_must_be_a_url(app, client):
    from app.models import get_setting

    _login(app, client, "root", role="admin")
    client.post("/admin/settings", data={"retired_link_url": "not a url"})
    with app.app_context():
        assert get_setting("retired_link_url") == ""
    client.post("/admin/settings", data={"retired_link_url": RETIRED})
    with app.app_context():
        assert get_setting("retired_link_url") == RETIRED


def test_redirect_bitlink_checks_bitly_changed_destination(monkeypatch):
    from app.services import bitly

    class Resp:
        def __init__(self, status, body):
            self.status_code, self._body, self.text = status, body, str(body)

        def json(self):
            return self._body

    monkeypatch.setenv("BITLY_API_TOKEN", "t")
    sent = []
    monkeypatch.setattr(bitly.requests, "patch", lambda url, json, headers, timeout:
                        sent.append((url, json)) or Resp(200, {"long_url": RETIRED + "/"}))
    bitly.redirect_bitlink("go.example.org/x", RETIRED)            # trailing slash is fine
    assert sent == [(bitly.BASE + "/bitlinks/go.example.org/x", {"long_url": RETIRED})]

    monkeypatch.setattr(bitly.requests, "patch", lambda *a, **k: Resp(200, {"long_url": "https://old"}))
    with pytest.raises(bitly.BitlyError, match="didn't change"):
        bitly.redirect_bitlink("go.example.org/x", RETIRED)
    monkeypatch.setattr(bitly.requests, "patch", lambda *a, **k: Resp(402, {"message": "UPGRADE_REQUIRED"}))
    with pytest.raises(bitly.BitlyError, match="paid Bitly plan"):
        bitly.redirect_bitlink("go.example.org/x", RETIRED)


def db_get(model, pk):
    from app import db
    return db.session.get(model, pk)


def test_admin_manual_sync_and_settings(app, client, monkeypatch):
    FakeBitly().install(monkeypatch)
    _login(app, client, "gina", role="admin")
    resp = client.post("/admin/troubleshoot/library-sync", follow_redirects=True)
    assert resp.status_code == 200 and b"Library sync complete" in resp.data
    settings = client.get("/admin/settings").data
    assert b"stale_link_no_click_days" in settings and b"Run Library sync now" in settings


def test_bitly_pagination_follows_search_after(monkeypatch):
    from app.services import bitly

    monkeypatch.setenv("BITLY_API_TOKEN", "tok")
    pages = [
        {"links": [{"id": "a"}], "pagination": {"search_after": "s1"}},
        {"links": [{"id": "b"}], "pagination": {"next": "https://evil.example/x?page=3&size=100&archived=off"}},
        {"links": [{"id": "c"}], "pagination": {}},
    ]
    seen = []

    class R:
        status_code = 200
        def __init__(self, body):
            self.body = body
        def json(self):
            return self.body

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.append((url, dict(params or {})))
        return R(pages[len(seen) - 1])

    monkeypatch.setattr(bitly.requests, "get", fake_get)
    ids = [l["id"] for l in bitly.iter_group_bitlinks("G1")]
    assert ids == ["a", "b", "c"]
    assert all(u.startswith("https://api-ssl.bitly.com/v4/groups/G1/bitlinks") for u, _ in seen)
    assert seen[1][1]["search_after"] == "s1"
    assert seen[2][1]["page"] == "3"


def test_bitly_429_raises_rate_limited(monkeypatch):
    from app.services import bitly

    monkeypatch.setenv("BITLY_API_TOKEN", "tok")

    class R:
        status_code = 429
        text = "slow down"

    monkeypatch.setattr(bitly.requests, "get", lambda *a, **k: R())
    with pytest.raises(bitly.BitlyRateLimited):
        bitly.get_clicks_summary("bit.ly/x")


def test_init_app_adds_library_tables_to_existing_db(tmp_path, monkeypatch):
    """An older database (no Library tables) upgrades in place, data kept."""
    import sqlite3

    db_path = tmp_path / "old.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE app_settings (key VARCHAR(120) PRIMARY KEY, value TEXT)")
    con.execute("INSERT INTO app_settings VALUES ('site_title', 'Kept')")
    # bitly_links as first shipped (before the removal columns)
    con.execute("CREATE TABLE bitly_links (id INTEGER PRIMARY KEY, bitly_id VARCHAR(255) "
                "NOT NULL UNIQUE, link VARCHAR(255) NOT NULL, is_active BOOLEAN NOT NULL, "
                "total_clicks INTEGER NOT NULL, first_seen_at DATETIME NOT NULL, "
                "last_seen_at DATETIME NOT NULL)")
    con.execute("INSERT INTO bitly_links VALUES (1, 'go.example.org/x', 'https://go.example.org/x', 1, 7, "
                "'2026-01-01', '2026-01-01')")
    con.commit()
    con.close()

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    from app import create_app
    from app.services import setup_service
    monkeypatch.setattr(setup_service, "_dinopass_password", lambda: "x")
    application = create_app()
    application.instance_path = str(tmp_path)
    setup_service.initialize(application)

    con = sqlite3.connect(db_path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"bitly_links", "bitly_link_daily", "favorites"} <= tables
    assert con.execute("SELECT value FROM app_settings WHERE key='site_title'").fetchone()[0] == "Kept"
    cols = {r[1] for r in con.execute("PRAGMA table_info(bitly_links)")}
    assert {"removed_at", "removed_by_id", "retired_from_url"} <= cols
    assert con.execute("SELECT total_clicks FROM bitly_links WHERE id=1").fetchone()[0] == 7
    con.close()


def test_scheduler_lock_is_exclusive(tmp_path):
    """Only one process (Gunicorn worker) may hold the scheduler lock."""
    import subprocess
    import sys

    from app import _acquire_scheduler_lock

    class FakeApp:
        instance_path = str(tmp_path)
        extensions = {}

    assert _acquire_scheduler_lock(FakeApp) is True
    code = (
        "import fcntl,sys; f=open(sys.argv[1],'w');\n"
        "try:\n fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB); print('got')\n"
        "except OSError:\n print('busy')"
    )
    out = subprocess.run([sys.executable, "-c", code, str(tmp_path / "scheduler.lock")],
                         capture_output=True, text=True).stdout.strip()
    assert out == "busy"
