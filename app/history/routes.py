"""History blueprint: own history; /all for reporters and up; delete.

Deleting an item removes the QRS Helper record, its files and its harvested
clicks. With "retire the short link" ticked it also points the Bitly link at
a retired address and archives it, the same as deleting a stale Library link.
Owners can delete their own items; Communications and admins anyone's.
"""
import os
import shutil

from flask import (
    Blueprint, abort, current_app, flash, redirect, render_template, request,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import func

from .. import db
from ..models import BitlyLink, LinkClick, QRCode, User, get_setting
from ..services import retire
from ..utils import is_http_url, role_required

bp = Blueprint("history", __name__)

MAX_DELETE = 500


def _with_click_counts(query):
    rows = (
        query.outerjoin(LinkClick, LinkClick.qr_code_id == QRCode.id)
        .add_columns(func.count(LinkClick.id).label("clicks"))
        .group_by(QRCode.id)
        .order_by(QRCode.created_at.desc())
        .all()
    )
    return rows  # list of (QRCode, clicks)


@bp.route("/")
@login_required
def index():
    rows = _with_click_counts(
        db.session.query(QRCode).filter(QRCode.user_id == current_user.id)
    )
    return render_template("history/index.html", rows=rows, all_users=False)


@bp.route("/all")
@login_required
@role_required("reporter")
def all_history():
    rows = _with_click_counts(db.session.query(QRCode).join(User))
    return render_template("history/index.html", rows=rows, all_users=True)


def can_delete(record):
    return record.user_id == current_user.id or current_user.role_at_least("comms")


def _selected():
    """The records picked for deletion that this user may delete."""
    raw = request.values.getlist("ids")
    ids = sorted({int(i) for i in raw if str(i).isdigit()})[:MAX_DELETE]
    if not ids:
        return []
    records = QRCode.query.filter(QRCode.id.in_(ids)).order_by(QRCode.created_at.desc()).all()
    if any(not can_delete(r) for r in records):
        abort(403)
    return records


def _shared_link_ids(records):
    """bitly_ids used by records outside this selection (Bitly gives the
    same short link back for the same long URL, so two items can share one)."""
    ids = {r.bitly_id for r in records if r.bitly_id}
    if not ids:
        return set()
    chosen = [r.id for r in records]
    rows = (
        db.session.query(QRCode.bitly_id)
        .filter(QRCode.bitly_id.in_(ids), ~QRCode.id.in_(chosen))
        .distinct()
        .all()
    )
    return {bid for (bid,) in rows}


def _back():
    target = request.values.get("back") or ""
    if target in ("all", "mine"):
        return url_for("history.all_history" if target == "all" else "history.index")
    return url_for("history.index")


def _remove(record):
    out_root = current_app.config["OUTPUT_FOLDER"]
    rec_dir = os.path.join(out_root, f"qr_{record.id}")
    if os.path.isdir(rec_dir):
        shutil.rmtree(rec_dir, ignore_errors=True)
    db.session.delete(record)  # its harvested clicks go with it


@bp.route("/delete", methods=["GET", "POST"])
@login_required
@role_required("user")
def delete():
    records = _selected()
    if not records:
        flash("Pick at least one item to delete.", "warning")
        return redirect(_back())
    shared = _shared_link_ids(records)
    library = {
        l.bitly_id: l
        for l in BitlyLink.query.filter(
            BitlyLink.bitly_id.in_([r.bitly_id for r in records if r.bitly_id])
        ).all()
    }

    if request.method == "GET":
        return render_template(
            "history/delete.html", records=records, shared=shared, library=library,
            retired_link_url=get_setting("retired_link_url") or "",
            back=request.values.get("back") or "mine",
        )

    if request.form.get("confirm") != "yes":
        flash("Tick the confirmation box to delete.", "warning")
        return redirect(url_for("history.delete", ids=[r.id for r in records],
                                back=request.form.get("back")))

    retire_links = request.form.get("retire_links") == "yes"
    retired_url = (request.form.get("retired_url") or "").strip()
    if retire_links and not is_http_url(retired_url):
        flash("Enter the retired address as a full https:// link. Nothing was deleted.", "warning")
        return redirect(url_for("history.delete", ids=[r.id for r in records],
                                back=request.form.get("back")))

    deleted, retired, kept, failed = 0, [], [], []
    done_links = set()
    for record in records:
        bid = record.bitly_id
        if retire_links and bid and bid not in done_links:
            if bid in shared:
                kept.append(record.short_url or bid)
            else:
                link = library.get(bid)
                if link is None or link.is_active:
                    try:
                        retired.append(retire.retire_and_archive(
                            bid, retired_url, current_user.id, current_long_url=record.long_url))
                    except retire.RetireError as exc:
                        failed.append(str(exc))
                        continue  # keep the record so it can be tried again
                done_links.add(bid)
        _remove(record)
        deleted += 1
    db.session.commit()
    current_app.logger.info("History: user %s deleted %d item(s), retired %d link(s)",
                            current_user.id, deleted, len(retired))

    parts = [f"Deleted {deleted} item{'s' if deleted != 1 else ''}."]
    if retired:
        parts.append(f"Retired and archived {len(retired)} short link"
                     f"{'s' if len(retired) != 1 else ''} in Bitly.")
    if kept:
        parts.append("Kept " + ", ".join(sorted(set(kept))) +
                     " in Bitly because another item still uses it.")
    flash(" ".join(parts), "success" if deleted else "warning")
    for message in failed:
        flash(message, "danger")
    return redirect(_back())
