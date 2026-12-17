"""Database backups: copy, check, rotate, schedule settings, admin pages, CLI."""
import gzip
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FLASK_ENV", "development")
os.environ["ENABLE_SCHEDULER"] = "0"


@pytest.fixture()
def app(monkeypatch, tmp_path):
    db_file = tmp_path / "app.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "backups"))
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


def _login(app, client, username="boss", role="admin"):
    from app import bcrypt, db
    from app.models import User

    with app.app_context():
        user = User(username=username, display_name=username.title(), auth_type="local",
                    role=role,
                    password_hash=bcrypt.generate_password_hash("password123").decode())
        db.session.add(user)
        db.session.commit()
    client.post("/auth/login", data={"username": username, "password": "password123",
                                     "auth_method": "local"})


def _unpack(path):
    out = tempfile.mktemp(suffix=".db")
    with gzip.open(path, "rb") as fin, open(out, "wb") as fout:
        fout.write(fin.read())
    return sqlite3.connect(out)


def test_backup_is_a_checked_copy_of_the_database(app):
    from app import db
    from app.models import set_setting
    from app.services.backup import create_backup, list_backups

    with app.app_context():
        set_setting("site_title", "Backed Up")
    made = create_backup(app, kind="manual")
    assert made.name.endswith("-manual.sqlite3.gz")
    assert [b.name for b in list_backups(app)] == [made.name]

    con = _unpack(made.path)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert con.execute("SELECT value FROM app_settings WHERE key='site_title'").fetchone()[0] == "Backed Up"
    # No temp files left behind
    assert sorted(os.listdir(os.path.dirname(made.path))) == [".backup.lock", made.name]


def test_non_sqlite_database_is_refused_clearly(app, monkeypatch):
    from app.services import backup

    monkeypatch.setattr(backup, "sqlite_path", lambda _app: None)
    with pytest.raises(backup.BackupError, match="SQLite database only"):
        backup.create_backup(app)


def _fake(name_time, kind="scheduled"):
    from app.services.backup import BackupFile

    return BackupFile(name=f"qrs-helper-{name_time:%Y%m%d-%H%M%S}Z-{kind}.sqlite3.gz",
                      path="/x", created_at=name_time, kind=kind, size=1)


def test_rotation_keeps_newest_per_day_week_and_month():
    from app.services.backup import plan_rotation

    start = datetime(2026, 12, 16, 7, 0)
    # One scheduled backup a day for 400 days, plus an extra manual one today
    files = [_fake(start - timedelta(days=i)) for i in range(400)]
    files.append(_fake(start + timedelta(hours=5), kind="manual"))

    keep, drop = plan_rotation(files, keep_daily=7, keep_weekly=4, keep_monthly=6)
    kept_times = sorted((b.created_at for b in keep), reverse=True)

    assert len(keep) + len(drop) == len(files)
    # Today's newest (the manual one) is kept; today's earlier one isn't
    assert kept_times[0] == start + timedelta(hours=5)
    assert start not in kept_times
    # One per day for the last 7 days
    days = {t.date() for t in kept_times if t >= start - timedelta(days=6)}
    assert len(days) == 7
    # Nothing older than 6 months' worth of month buckets
    months = {(t.year, t.month) for t in kept_times}
    assert len(months) == 6
    assert min(kept_times) >= datetime(2026, 7, 1)
    assert len(keep) <= 7 + 4 + 6


def test_rotation_all_zero_keeps_everything():
    from app.services.backup import plan_rotation

    files = [_fake(datetime(2026, 1, 1) + timedelta(days=i)) for i in range(30)]
    keep, drop = plan_rotation(files, 0, 0, 0)
    assert drop == [] and len(keep) == 30


def test_rotate_deletes_only_backup_files(app):
    from app.services.backup import backup_dir, create_backup, list_backups, rotate_backups

    folder = backup_dir(app)
    base = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
    for i in range(20):
        create_backup(app, kind="scheduled", now=base - timedelta(days=i))
    for stray in ("cron.log", "app.db.before-restore", "qrs-helper-notes.txt"):
        open(os.path.join(folder, stray), "w").close()

    deleted = rotate_backups(app, keep_daily=3, keep_weekly=0, keep_monthly=0)
    assert len(deleted) == 17
    assert len(list_backups(app)) == 3
    for stray in ("cron.log", "app.db.before-restore", "qrs-helper-notes.txt"):
        assert os.path.exists(os.path.join(folder, stray))


def test_schedule_validation():
    from app.services.backup import validate_schedule

    assert validate_schedule("0 2 * * *", "America/Chicago") is None
    assert validate_schedule("30 1 * * 0", "UTC") is None
    assert "cron" in validate_schedule("every night", "UTC")
    assert "time zone" in validate_schedule("0 2 * * *", "Central")


def test_scheduler_job_follows_settings(app):
    from apscheduler.schedulers.background import BackgroundScheduler

    from app.models import set_setting
    from app.services.backup import sync_backup_job

    sched = BackgroundScheduler(timezone="UTC")
    sync_backup_job(app, sched)
    job = sched.get_job("db_backup")
    assert job is not None
    assert str(job.trigger.timezone) == "America/Chicago"
    assert "hour='2'" in str(job.trigger)

    with app.app_context():
        set_setting("backup_schedule", "15 3 * * 1")
    sync_backup_job(app, sched)
    assert "hour='3'" in str(sched.get_job("db_backup").trigger)

    with app.app_context():
        set_setting("backup_enabled", "false")
    sync_backup_job(app, sched)
    assert sched.get_job("db_backup") is None


def test_scheduled_run_records_result_and_rotates(app):
    from app.models import get_setting
    from app.services.backup import run_backup_and_rotate

    made, deleted = run_backup_and_rotate(app, kind="scheduled")
    assert made is not None and deleted == []
    with app.app_context():
        assert get_setting("backup_last_result").split(": ", 1)[1].startswith("OK ")


def test_admin_backups_page_run_and_download(app, client):
    _login(app, client)
    page = client.get("/admin/backups")
    assert page.status_code == 200
    assert b"No backups yet" in page.data and b"Back up now" in page.data

    resp = client.post("/admin/backups/run", follow_redirects=True)
    assert b"Backup written" in resp.data
    from app.services.backup import list_backups

    [b] = list_backups(app)
    assert b.name.encode() in resp.data

    dl = client.get(f"/admin/backups/{b.name}/download")
    assert dl.status_code == 200
    assert dl.headers["Content-Type"] == "application/gzip"
    assert gzip.decompress(dl.data)[:16] == b"SQLite format 3\x00"

    assert client.get("/admin/backups/..%2Fapp.db/download").status_code == 404
    assert client.get("/admin/backups/cron.log/download").status_code == 404


def test_backup_settings_are_validated(app, client):
    from app.models import get_setting

    _login(app, client)
    good = {"backup_enabled": "true", "backup_schedule": "0 4 * * *",
            "backup_timezone": "UTC", "backup_keep_daily": "10",
            "backup_keep_weekly": "0", "backup_keep_monthly": "12"}
    resp = client.post("/admin/backups/settings", data=good, follow_redirects=True)
    assert b"Backup settings saved" in resp.data
    with app.app_context():
        assert get_setting("backup_schedule") == "0 4 * * *"
        assert get_setting("backup_keep_daily") == "10"

    bad = dict(good, backup_schedule="nightly", backup_keep_daily="-1")
    resp = client.post("/admin/backups/settings", data=bad, follow_redirects=True)
    assert b"weren&#39;t changed" in resp.data or b"weren't changed" in resp.data
    with app.app_context():
        assert get_setting("backup_schedule") == "0 4 * * *"

    # Backup keys aren't duplicated on the general settings page
    assert b"backup_schedule" not in client.get("/admin/settings").data


def test_non_admin_cannot_see_or_download_backups(app, client):
    from app.services.backup import create_backup

    made = create_backup(app)
    _login(app, client, username="plain", role="user")
    assert client.get("/admin/backups").status_code == 403
    assert client.post("/admin/backups/run").status_code == 403
    assert client.get(f"/admin/backups/{made.name}/download").status_code == 403


def test_cli_backup_db(app):
    from app.services.backup import list_backups

    runner = app.test_cli_runner()
    result = runner.invoke(args=["backup-db"])
    assert result.exit_code == 0, result.output
    assert "Backup written" in result.output
    [b] = list_backups(app)
    assert b.kind == "cli"

    result = runner.invoke(args=["rotate-backups"])
    assert result.exit_code == 0 and "0 old backup(s) removed" in result.output


def test_communications_role_cannot_see_backups(app, client):
    from app.services.backup import create_backup

    made = create_backup(app)
    _login(app, client, username="pio", role="comms")
    assert client.get("/admin/backups").status_code == 403
    assert client.post("/admin/backups/run").status_code == 403
    assert client.get(f"/admin/backups/{made.name}/download").status_code == 403
    html = client.get("/admin/logos").get_data(as_text=True)
    assert "/admin/backups" not in html


def test_admin_sees_backups_tab_and_menu(app, client):
    _login(app, client)
    html = client.get("/admin/backups").get_data(as_text=True)
    assert html.count('href="/admin/backups"') >= 2  # admin tab and top menu
