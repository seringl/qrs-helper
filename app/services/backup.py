"""Database backups: make a copy, check it, and rotate old copies.

Backups are gzip-compressed copies of the SQLite database, written to
instance/backups/ (or BACKUP_DIR). The copy uses SQLite's online backup API,
so it is consistent even while the app is writing, and every copy is checked
with PRAGMA integrity_check before it is kept.

Rotation keeps the newest backup of each of the last N days, N ISO weeks and
N months (daily/weekly/monthly settings) and deletes every other backup file.
Only files whose names match BACKUP_NAME_RE are ever deleted.

Run it three ways:
  * on a schedule from the app's own scheduler (backup_schedule setting),
  * from Admin -> Backups -> "Back up now",
  * from the command line or host cron: `flask backup-db`.
"""
import gzip
import logging
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger(__name__)

BACKUP_NAME_RE = re.compile(
    r"^qrs-helper-(?P<stamp>\d{8}-\d{6})Z-(?P<kind>manual|scheduled|cli)\.sqlite3\.gz$"
)
_STAMP_FMT = "%Y%m%d-%H%M%S"


class BackupError(Exception):
    """A backup couldn't be made (the message is safe to show an admin)."""


@dataclass(frozen=True)
class BackupFile:
    name: str
    path: str
    created_at: datetime  # UTC, naive
    kind: str
    size: int


# ── Locations ────────────────────────────────────────────────────────────

def backup_dir(app):
    path = os.environ.get("BACKUP_DIR") or os.path.join(app.instance_path, "backups")
    os.makedirs(path, exist_ok=True)
    return path


def sqlite_path(app):
    """The SQLite database file, or None when DATABASE_URL isn't SQLite."""
    from .. import db

    with app.app_context():
        url = db.engine.url
    if url.get_backend_name() != "sqlite":
        return None
    if not url.database or url.database == ":memory:":
        return None
    return os.path.abspath(url.database)


def list_backups(app):
    """Backup files, newest first."""
    folder = backup_dir(app)
    out = []
    for name in os.listdir(folder):
        m = BACKUP_NAME_RE.match(name)
        if not m:
            continue
        path = os.path.join(folder, name)
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        out.append(BackupFile(
            name=name, path=path,
            created_at=datetime.strptime(m.group("stamp"), _STAMP_FMT),
            kind=m.group("kind"), size=size,
        ))
    out.sort(key=lambda b: b.name, reverse=True)
    return out


def get_backup(app, name):
    """The BackupFile called *name*, or None (also None for any odd name)."""
    if not BACKUP_NAME_RE.match(name or ""):
        return None
    for b in list_backups(app):
        if b.name == name:
            return b
    return None


# ── Making a backup ──────────────────────────────────────────────────────

@contextmanager
def _exclusive(folder):
    """One backup at a time across Gunicorn workers and CLI runs."""
    try:
        import fcntl
    except ImportError:  # non-POSIX dev machine
        yield
        return
    fh = open(os.path.join(folder, ".backup.lock"), "w")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise BackupError("Another backup is running right now. Try again in a minute.")
        yield
    finally:
        fh.close()


def create_backup(app, kind="manual", now=None):
    """Copy the database to a new compressed, checked backup file."""
    if kind not in ("manual", "scheduled", "cli"):
        raise ValueError(kind)
    src = sqlite_path(app)
    if src is None:
        raise BackupError(
            "Built-in backups cover the SQLite database only. This install uses "
            "another database, so back it up with that database's own tools "
            "(for PostgreSQL, pg_dump)."
        )
    if not os.path.exists(src):
        raise BackupError(f"The database file wasn't found at {src}.")

    folder = backup_dir(app)
    now = now or datetime.now(timezone.utc)
    name = f"qrs-helper-{now.strftime(_STAMP_FMT)}Z-{kind}.sqlite3.gz"
    final = os.path.join(folder, name)

    with _exclusive(folder):
        if os.path.exists(final):
            raise BackupError("A backup with this timestamp already exists. Try again in a second.")
        fd, raw = tempfile.mkstemp(prefix=".tmp-", suffix=".sqlite3", dir=folder)
        os.close(fd)
        gz_tmp = raw + ".gz"
        try:
            source = sqlite3.connect(src, timeout=30)
            target = sqlite3.connect(raw)
            try:
                source.backup(target)
                result = target.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                target.close()
                source.close()
            if result != "ok":
                raise BackupError(f"The copy failed its integrity check: {result}")
            with open(raw, "rb") as fin, gzip.open(gz_tmp, "wb", compresslevel=6) as fout:
                shutil.copyfileobj(fin, fout, length=1024 * 1024)
            os.replace(gz_tmp, final)  # atomic: a half-written file never looks like a backup
        except sqlite3.Error as exc:
            raise BackupError(f"SQLite couldn't copy the database: {exc}") from exc
        finally:
            for leftover in (raw, gz_tmp):
                if os.path.exists(leftover):
                    os.remove(leftover)

    size = os.path.getsize(final)
    log.info("Database backup written: %s (%d bytes)", name, size)
    return BackupFile(name=name, path=final, created_at=now.replace(tzinfo=None),
                      kind=kind, size=size)


# ── Rotation ─────────────────────────────────────────────────────────────

def plan_rotation(backups, keep_daily, keep_weekly, keep_monthly):
    """Split *backups* into (keep, delete). Pure function, easy to test.

    Keeps the newest backup in each of the newest `keep_daily` days,
    `keep_weekly` ISO weeks and `keep_monthly` months that have a backup.
    The newest backup overall is always kept. If all three are 0, rotation
    is off and nothing is deleted.
    """
    ordered = sorted(backups, key=lambda b: b.created_at, reverse=True)
    if not ordered or (keep_daily <= 0 and keep_weekly <= 0 and keep_monthly <= 0):
        return ordered, []

    keep = {ordered[0].name}
    buckets = (
        (keep_daily, lambda d: d.date()),
        (keep_weekly, lambda d: d.isocalendar()[:2]),
        (keep_monthly, lambda d: (d.year, d.month)),
    )
    for limit, key in buckets:
        seen = []
        for b in ordered:
            k = key(b.created_at)
            if k in seen:
                continue
            if len(seen) >= limit:
                break
            seen.append(k)
            keep.add(b.name)  # newest in this bucket, since ordered newest first

    kept = [b for b in ordered if b.name in keep]
    dropped = [b for b in ordered if b.name not in keep]
    return kept, dropped


def rotate_backups(app, keep_daily=None, keep_weekly=None, keep_monthly=None):
    """Delete backups that fall outside the retention settings. Returns the
    list of deleted file names."""
    from ..models import get_setting_int

    with app.app_context():
        if keep_daily is None:
            keep_daily = get_setting_int("backup_keep_daily")
        if keep_weekly is None:
            keep_weekly = get_setting_int("backup_keep_weekly")
        if keep_monthly is None:
            keep_monthly = get_setting_int("backup_keep_monthly")

    _, drop = plan_rotation(list_backups(app), keep_daily, keep_weekly, keep_monthly)
    deleted = []
    for b in drop:
        if not BACKUP_NAME_RE.match(b.name):  # belt and braces
            continue
        try:
            os.remove(b.path)
            deleted.append(b.name)
        except OSError as exc:
            log.warning("Couldn't delete old backup %s: %s", b.name, exc)
    if deleted:
        log.info("Backup rotation deleted %d old backup(s)", len(deleted))
    return deleted


# ── Settings helpers and the scheduled job ───────────────────────────────

def validate_schedule(expr, tz_name):
    """Return an error message, or None when the cron expression and time
    zone are both usable."""
    from apscheduler.triggers.cron import CronTrigger

    try:
        tz = ZoneInfo((tz_name or "").strip())
    except (ZoneInfoNotFoundError, ValueError):
        return f"“{tz_name}” isn't a time zone name. Use one like America/Chicago or UTC."
    try:
        CronTrigger.from_crontab((expr or "").strip(), timezone=tz)
    except ValueError as exc:
        return f"“{expr}” isn't a valid cron schedule ({exc}). Example: 0 2 * * * for 2:00 AM daily."
    return None


def record_result(app, text):
    from ..models import set_setting

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with app.app_context():
        set_setting("backup_last_result", f"{stamp}: {text}")


def run_backup_and_rotate(app, kind="scheduled"):
    """Make a backup, then rotate. Records the outcome for the Backups page.
    Never raises (it runs on the scheduler thread)."""
    try:
        made = create_backup(app, kind=kind)
        deleted = rotate_backups(app)
        text = f"{made.name} ({_human(made.size)}); removed {len(deleted)} old backup(s)."
        record_result(app, "OK " + text)
        return made, deleted
    except BackupError as exc:
        log.error("Database backup failed: %s", exc)
        record_result(app, f"FAILED {exc}")
    except Exception as exc:  # noqa: BLE001 — keep the scheduler alive
        log.exception("Database backup failed unexpectedly")
        record_result(app, f"FAILED unexpected error: {exc}")
    return None, []


def sync_backup_job(app, scheduler):
    """Add, change or remove the scheduler's backup job to match the
    settings. Runs every few minutes, so schedule changes apply without a
    restart."""
    from apscheduler.triggers.cron import CronTrigger

    from ..models import get_setting, get_setting_bool

    with app.app_context():
        enabled = get_setting_bool("backup_enabled")
        expr = (get_setting("backup_schedule") or "").strip()
        tz_name = (get_setting("backup_timezone") or "UTC").strip()

    wanted = (enabled, expr, tz_name)
    if app.extensions.get("backup_job_config") == wanted:
        return
    if scheduler.get_job("db_backup"):
        scheduler.remove_job("db_backup")
    app.extensions["backup_job_config"] = wanted
    if not enabled:
        log.info("Scheduled database backups are off")
        return
    error = validate_schedule(expr, tz_name)
    if error:
        log.error("Scheduled backups not set: %s", error)
        return
    trigger = CronTrigger.from_crontab(expr, timezone=ZoneInfo(tz_name))
    scheduler.add_job(run_backup_and_rotate, trigger, args=[app, "scheduled"],
                      id="db_backup", max_instances=1, coalesce=True,
                      misfire_grace_time=3600)
    log.info("Scheduled database backups: '%s' (%s)", expr, tz_name)


def _human(size):
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size} bytes"


human_size = _human
