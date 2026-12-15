"""Library sync: import every Bitly link the token can see, plus lifetime stats.

Runs on the existing APScheduler (see app/__init__.py) every
``library_sync_interval_min`` minutes, and on demand from Admin → App
Settings → Troubleshooting.

Two phases per run:

1. **Import** — walk every group the token can see (or only the groups in
   BITLY_LIBRARY_GROUP_GUIDS) and upsert each unarchived link into
   ``bitly_links``. Links that are archived in Bitly or no longer returned
   are marked inactive (never deleted, so favorites survive).
2. **Stats** — refresh up to ``library_stats_batch_size`` active links,
   least recently refreshed first. One call fetches the lifetime total; only
   when that total has changed (or the link is new) is the daily history
   fetched to update the last-click date and the chart data. Unchanged links
   therefore cost one API call.

Rate limits: calls are spaced by BITLY_REQUEST_INTERVAL_SEC (default 1.0 s)
and the run stops at the first HTTP 429; the next run picks up where this
one stopped because links refresh oldest-first. A file lock in instance/
keeps two runs (scheduled + manual, or two Gunicorn workers) from
overlapping.
"""
import json
import os
import time
from datetime import datetime, timezone

from .. import db
from ..models import BitlyLink, BitlyLinkDaily, get_setting_int
from . import bitly


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _interval():
    try:
        return max(0.0, float(os.environ.get("BITLY_REQUEST_INTERVAL_SEC", "1.0")))
    except ValueError:
        return 1.0


def _group_filter():
    raw = os.environ.get("BITLY_LIBRARY_GROUP_GUIDS", "")
    return {g.strip() for g in raw.split(",") if g.strip()}


class _RunLock:
    """Non-blocking, cross-process lock file. ``acquired`` is False when
    another process (or thread) already holds it."""

    def __init__(self, path):
        self.path = path
        self.fh = None
        self.acquired = False

    def __enter__(self):
        try:
            import fcntl
        except ImportError:  # non-POSIX dev machine: no cross-process lock
            self.acquired = True
            return self
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fh = open(self.path, "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.acquired = True
        except OSError:
            self.fh.close()
            self.fh = None
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            import fcntl

            fcntl.flock(self.fh, fcntl.LOCK_UN)
            self.fh.close()
        return False


def sync_library(app):
    """Scheduler / admin entry point. Returns a summary dict."""
    with app.app_context():
        lock_path = os.path.join(app.instance_path, "library_sync.lock")
        with _RunLock(lock_path) as lock:
            if not lock.acquired:
                app.logger.info("Library sync already running; skipped.")
                return {"skipped": True}
            summary = {"skipped": False, "imported": 0, "new": 0,
                       "deactivated": 0, "refreshed": 0, "rate_limited": False,
                       "errors": []}
            try:
                import_links(summary)
            except bitly.BitlyRateLimited:
                summary["rate_limited"] = True
            except bitly.BitlyError as exc:
                summary["errors"].append(str(exc))
                app.logger.warning("Library import failed: %s", exc)
            if not summary["rate_limited"]:
                refresh_stats(app, summary)
            app.logger.info("Library sync: %s", summary)
            return summary


def import_links(summary):
    """Phase 1: upsert every unarchived link from every visible group."""
    wanted = _group_filter()
    groups = [g for g in bitly.list_groups() if g.get("guid")]
    if wanted:
        groups = [g for g in groups if g["guid"] in wanted]

    seen = set()
    complete = True  # only deactivate missing links after a full walk
    pause = _interval()
    for group in groups:
        if group.get("is_active") is False:
            continue
        try:
            for raw in bitly.iter_group_bitlinks(group["guid"]):
                bitly_id = raw.get("id")
                if not bitly_id or bitly_id in seen:
                    continue
                seen.add(bitly_id)
                is_new = _upsert(raw, group["guid"])
                summary["imported"] += 1
                summary["new"] += int(is_new)
            db.session.commit()
        except bitly.BitlyRateLimited:
            db.session.commit()
            raise
        except bitly.BitlyError as exc:
            db.session.commit()
            complete = False
            summary["errors"].append(f"group {group['guid']}: {exc}")
        time.sleep(pause)

    if complete and groups:
        now = _now()
        gone = BitlyLink.query.filter(BitlyLink.is_active.is_(True))
        if wanted:
            gone = gone.filter(BitlyLink.group_guid.in_(wanted))
        for link in gone.all():
            if link.bitly_id not in seen:
                link.is_active = False
                link.last_seen_at = link.last_seen_at or now
                summary["deactivated"] += 1
        db.session.commit()


def _upsert(raw, group_guid):
    now = _now()
    link = BitlyLink.query.filter_by(bitly_id=raw["id"]).first()
    is_new = link is None
    if is_new:
        link = BitlyLink(bitly_id=raw["id"], first_seen_at=now, total_clicks=0)
        db.session.add(link)
    link.link = raw.get("link") or f"https://{raw['id']}"
    link.long_url = raw.get("long_url")
    link.title = (raw.get("title") or "")[:512] or None
    link.group_guid = group_guid
    link.tags_json = json.dumps(raw.get("tags") or [])
    link.custom_links_json = json.dumps(raw.get("custom_bitlinks") or [])
    link.created_by = raw.get("created_by")
    link.bitly_created_at = bitly.parse_ts(raw.get("created_at"))
    link.is_active = not raw.get("archived", False)
    if link.is_active and link.removed_at:
        # Someone unarchived it in Bitly after it was deleted from the Library
        link.removed_at = None
        link.removed_by_id = None
    link.last_seen_at = now
    return is_new


def refresh_stats(app, summary):
    """Phase 2: lifetime totals (and, when changed, daily history)."""
    batch = get_setting_int("library_stats_batch_size") or 200
    pause = _interval()
    links = (
        BitlyLink.query.filter(BitlyLink.is_active.is_(True))
        .order_by(BitlyLink.stats_refreshed_at.is_(None).desc(),
                  BitlyLink.stats_refreshed_at.asc())
        .limit(batch)
        .all()
    )
    for link in links:
        try:
            refresh_one(link, pause)
            summary["refreshed"] += 1
        except bitly.BitlyRateLimited:
            summary["rate_limited"] = True
            db.session.rollback()
            break
        except bitly.BitlyError as exc:
            db.session.rollback()
            summary["errors"].append(f"{link.bitly_id}: {exc}")
            app.logger.warning("Library stats skipped for %s: %s", link.bitly_id, exc)
        except Exception:  # noqa: BLE001 — never crash the scheduler
            db.session.rollback()
            app.logger.exception("Library stats error for %s", link.bitly_id)
        time.sleep(pause)


def refresh_one(link, pause=0.0):
    total = bitly.get_clicks_summary(link.bitly_id)
    needs_history = (
        link.stats_refreshed_at is None
        or total != (link.total_clicks or 0)
        or (total > 0 and link.last_clicked_at is None)
    )
    if needs_history:
        time.sleep(pause)
        days = bitly.get_daily_clicks(link.bitly_id)
        _store_daily(link, days)
        clicked = [d for d, c in days if c > 0]
        if clicked:
            link.last_clicked_at = datetime.combine(max(clicked), datetime.min.time())
        # Bitly's daily history can be shorter than the link's life on some
        # plans; the summary total is the lifetime figure, but never report
        # less than what the history itself shows.
        total = max(total, sum(c for _, c in days))
    link.total_clicks = total
    link.stats_refreshed_at = _now()
    db.session.commit()


def _store_daily(link, days):
    existing = {row.day: row for row in link.daily}
    for day, clicks in days:
        if clicks <= 0:
            continue
        row = existing.get(day)
        if row is None:
            db.session.add(BitlyLinkDaily(bitly_link_id=link.id, day=day, clicks=clicks))
        elif row.clicks != clicks:
            row.clicks = clicks
