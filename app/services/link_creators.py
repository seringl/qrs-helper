"""Keep a permanent record of who made each short link in QRS Helper.

The Library used to find a link's creator through its history item
(qr_codes). Deleting the history item lost the name, and the Library fell
back to Bitly's own "created by", which is the API token's account and the
same for every link. ``link_creators`` keeps the creator for good:

* record()          when a link is made in QRS Helper
* backfill()        at every start (flask init-app), from history items that
                    still exist, so links made before this table get a row
* import_from_db()  from an older copy of the database, to bring back names
                    whose history items were already deleted
* owners()          what the Library, Analytics and stale-link pages show
"""
import gzip
import os
import shutil
import sqlite3
import tempfile

from sqlalchemy import func

from .. import db
from ..models import LinkCreator, QRCode, User


def record(bitly_id, user, qr_code_id=None, created_at=None, source="app"):
    """Add a creator row for ``bitly_id`` unless it already has one.
    Does not commit: the caller commits with the history item."""
    if not bitly_id or user is None:
        return None
    existing = LinkCreator.query.filter_by(bitly_id=bitly_id).first()
    if existing is not None:
        return existing
    row = LinkCreator(
        bitly_id=bitly_id,
        user_id=user.id,
        creator_name=user.label,
        creator_username=user.username,
        qr_code_id=qr_code_id,
        source=source,
    )
    if created_at is not None:
        row.created_at = created_at
    db.session.add(row)
    return row


def backfill():
    """Give every link that still has a history item a creator row. The
    oldest history item for a link wins. Returns how many rows were added."""
    have = {b for (b,) in db.session.query(LinkCreator.bitly_id).all()}
    rows = (
        db.session.query(QRCode, User)
        .join(User, QRCode.user_id == User.id)
        .filter(QRCode.bitly_id.isnot(None))
        .order_by(QRCode.created_at, QRCode.id)
        .all()
    )
    added = 0
    for qr, user in rows:
        if qr.bitly_id in have:
            continue
        record(qr.bitly_id, user, qr_code_id=qr.id, created_at=qr.created_at,
               source="backfill")
        have.add(qr.bitly_id)
        added += 1
    if added:
        db.session.commit()
    return added


class _Owner:
    """Fallback owner taken from a history item (before backfill has run)."""

    def __init__(self, user):
        self.user = user
        self.user_id = user.id
        self.label = user.label
        self.username = user.username


def owners(bitly_ids):
    """{bitly_id: owner} for links made in QRS Helper. Each owner has
    .label, .username and .user_id."""
    bitly_ids = [b for b in bitly_ids if b]
    if not bitly_ids:
        return {}
    result = {
        row.bitly_id: row
        for row in LinkCreator.query.filter(LinkCreator.bitly_id.in_(bitly_ids)).all()
    }
    missing = [b for b in bitly_ids if b not in result]
    if missing:
        rows = (
            db.session.query(QRCode.bitly_id, User)
            .join(User, QRCode.user_id == User.id)
            .filter(QRCode.bitly_id.in_(missing))
            .order_by(QRCode.id.desc())  # oldest item wins
            .all()
        )
        for bid, user in rows:
            result[bid] = _Owner(user)
    return result


def made_by(user_id):
    """A subquery of the bitly_ids this user made in QRS Helper, including
    links whose history items are gone."""
    return (
        db.session.query(LinkCreator.bitly_id)
        .filter(LinkCreator.user_id == user_id)
        .union(
            db.session.query(QRCode.bitly_id)
            .filter(QRCode.user_id == user_id, QRCode.bitly_id.isnot(None))
        )
    )


def name_matches(like):
    """A subquery of the bitly_ids whose QRS Helper creator matches ``like``
    (an ILIKE pattern), by current or saved name."""
    return (
        db.session.query(LinkCreator.bitly_id)
        .outerjoin(User, LinkCreator.user_id == User.id)
        .filter(
            (User.display_name.ilike(like))
            | (User.username.ilike(like))
            | (LinkCreator.creator_name.ilike(like))
            | (LinkCreator.creator_username.ilike(like))
        )
        .union(
            db.session.query(QRCode.bitly_id)
            .join(User, QRCode.user_id == User.id)
            .filter(QRCode.bitly_id.isnot(None))
            .filter((User.display_name.ilike(like)) | (User.username.ilike(like)))
        )
    )


def import_from_db(path):
    """Copy creators from an older copy of the database (for example a
    backup from before history items were deleted). Users are matched by
    username. Rows already present are left alone. Takes a plain SQLite
    file or a gzipped backup (.gz). Returns (added, skipped)."""
    rows = _read_old_items(path)

    have = {b for (b,) in db.session.query(LinkCreator.bitly_id).all()}
    users = {u.username: u for u in User.query.all()}
    added = skipped = 0
    for qr_id, bitly_id, created_at, username, display_name in rows:
        if bitly_id in have:
            skipped += 1
            continue
        user = users.get(username)
        row = LinkCreator(
            bitly_id=bitly_id,
            user_id=user.id if user else None,
            creator_name=display_name or username,
            creator_username=username,
            qr_code_id=None,  # ids in the old copy may not match this database
            source="import",
        )
        when = _parse_dt(created_at)
        if when is not None:
            row.created_at = when
        db.session.add(row)
        have.add(bitly_id)
        added += 1
    db.session.commit()
    return added, skipped


def _read_old_items(path):
    tmp = None
    if path.endswith(".gz"):
        fd, tmp = tempfile.mkstemp(suffix=".sqlite3")
        with os.fdopen(fd, "wb") as out, gzip.open(path, "rb") as src:
            shutil.copyfileobj(src, out)
        path = tmp
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return con.execute(
                "SELECT q.id, q.bitly_id, q.created_at, u.username, u.display_name "
                "FROM qr_codes q JOIN users u ON u.id = q.user_id "
                "WHERE q.bitly_id IS NOT NULL ORDER BY q.created_at, q.id"
            ).fetchall()
        finally:
            con.close()
    finally:
        if tmp:
            os.remove(tmp)


def _parse_dt(value):
    from datetime import datetime

    if not value:
        return None
    if isinstance(value, datetime):
        return value
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def count():
    return db.session.query(func.count(LinkCreator.id)).scalar() or 0
