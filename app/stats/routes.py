"""Stats blueprint: dashboard, drill-down, CSV export — §11, Appendix B.

The dashboard covers every Library link (all Bitly links), filtered to all,
mine or my favorites. Per-item drill-down and the CSV export keep the old
rule: users see their own items; reporters and up see everything (§7.5).
"""
import csv
import io
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, abort, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import func, or_

from .. import db
from ..models import BitlyLink, BitlyLinkDaily, Favorite, LinkClick, QRCode, User
from ..utils import role_required

bp = Blueprint("stats", __name__)


def _click_query(qr_id=None, own_only=False):
    q = db.session.query(LinkClick).join(QRCode)
    if qr_id is not None:
        q = q.filter(LinkClick.qr_code_id == qr_id)
    if own_only or not current_user.role_at_least("reporter"):
        q = q.filter(QRCode.user_id == current_user.id)
    return q


def _dashboard_data(qr_id=None, own_only=False):
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)

    day = func.date(LinkClick.clicked_at)
    trend = (
        _click_query(qr_id, own_only)
        .filter(LinkClick.clicked_at >= since)
        .with_entities(day.label("d"), func.count(LinkClick.id))
        .group_by("d")
        .order_by("d")
        .all()
    )

    def grouped(col):
        return (
            _click_query(qr_id, own_only)
            .with_entities(col, func.count(LinkClick.id))
            .group_by(col)
            .order_by(func.count(LinkClick.id).desc())
            .limit(10)
            .all()
        )

    return {
        "trend_labels": [str(r[0]) for r in trend],
        "trend_values": [r[1] for r in trend],
        "devices": [[r[0] or "unknown", r[1]] for r in grouped(LinkClick.device_type)],
        "countries": [[r[0] or "unknown", r[1]] for r in grouped(LinkClick.country)],
        "referrers": [[r[0] or "direct", r[1]] for r in grouped(LinkClick.referrer)],
    }


SHOWS = ("all", "mine", "favorites")


def _scoped_links(show):
    """Library links (every Bitly link the token can see) for the filter:
    all, the ones I made in QRS Helper, or my favorites."""
    query = BitlyLink.query.filter(BitlyLink.is_active.is_(True))
    if show == "mine":
        mine = (db.session.query(QRCode.bitly_id)
                .filter(QRCode.user_id == current_user.id, QRCode.bitly_id.isnot(None)))
        query = query.filter(BitlyLink.bitly_id.in_(mine))
    elif show == "favorites":
        query = query.join(Favorite, Favorite.bitly_link_id == BitlyLink.id).filter(
            Favorite.user_id == current_user.id)
    return query


def _library_dashboard(show, q):
    links = _scoped_links(show)
    if q:
        like = f"%{q}%"
        links = links.filter(or_(BitlyLink.title.ilike(like), BitlyLink.long_url.ilike(like),
                                 BitlyLink.link.ilike(like), BitlyLink.bitly_id.ilike(like),
                                 BitlyLink.custom_links_json.ilike(like)))
    ids = links.with_entities(BitlyLink.id)
    count, lifetime = (links.with_entities(func.count(BitlyLink.id),
                                           func.coalesce(func.sum(BitlyLink.total_clicks), 0))
                       .order_by(None).one())

    today = datetime.now(timezone.utc).date()
    first = today - timedelta(days=29)
    per_day = dict(
        db.session.query(BitlyLinkDaily.day, func.sum(BitlyLinkDaily.clicks))
        .filter(BitlyLinkDaily.bitly_link_id.in_(ids), BitlyLinkDaily.day >= first)
        .group_by(BitlyLinkDaily.day)
        .all()
    )
    labels, values = [], []
    for i in range(30):
        d = first + timedelta(days=i)
        labels.append(d.isoformat())
        values.append(int(per_day.get(d, 0) or 0))

    # Device, country and referrer details exist only for links made in
    # QRS Helper (the analytics harvest); Bitly's free API has no breakdown
    # for the rest.
    bitly_ids = links.with_entities(BitlyLink.bitly_id)
    clicks = (db.session.query(LinkClick).join(QRCode)
              .filter(QRCode.bitly_id.in_(bitly_ids)))

    def grouped(col):
        return (clicks.with_entities(col, func.count(LinkClick.id)).group_by(col)
                .order_by(func.count(LinkClick.id).desc()).limit(10).all())

    return links, {
        "count": count,
        "lifetime": int(lifetime or 0),
        "last_30": sum(values),
        "trend_labels": labels,
        "trend_values": values,
        "devices": [[r[0] or "unknown", r[1]] for r in grouped(LinkClick.device_type)],
        "countries": [[r[0] or "unknown", r[1]] for r in grouped(LinkClick.country)],
        "referrers": [[r[0] or "direct", r[1]] for r in grouped(LinkClick.referrer)],
    }


@bp.route("/")
@login_required
@role_required("user")
def index():
    from ..library.routes import (
        LIBRARY_SORTS, PAGE_SIZE, _app_owners, _favorite_ids, _last_sync, _order_by,
        _sort_args,
    )

    show = request.args.get("show") or ("mine" if request.args.get("scope") == "me" else "all")
    if show not in SHOWS:
        show = "all"
    q = (request.args.get("q") or "").strip()
    sort, direction = _sort_args(LIBRARY_SORTS, "clicks")
    links, data = _library_dashboard(show, q)
    page = links.order_by(*_order_by(sort, direction)).paginate(
        per_page=PAGE_SIZE, error_out=False)
    return render_template(
        "stats/index.html",
        data=data,
        page=page,
        show=show,
        q=q,
        sort=sort,
        direction=direction,
        favorite_ids=_favorite_ids(),
        app_owners=_app_owners([l.bitly_id for l in page.items]),
        last_sync=_last_sync(),
    )


@bp.route("/link/<int:qr_id>")
@login_required
@role_required("user")
def link_detail(qr_id):
    record = db.session.get(QRCode, qr_id) or abort(404)
    if record.user_id != current_user.id and not current_user.role_at_least("reporter"):
        abort(403)
    clicks = (
        LinkClick.query.filter_by(qr_code_id=qr_id)
        .order_by(LinkClick.clicked_at.desc())
        .limit(500)
        .all()
    )
    return render_template(
        "stats/detail.html", r=record, data=_dashboard_data(qr_id), clicks=clicks
    )


@bp.route("/export.csv")
@bp.route("/export/<int:qr_id>.csv")
@login_required
@role_required("user")
def export_csv(qr_id=None):
    """CSV export — Appendix B. Full export needs reporter; single link
    export is allowed for the record's owner."""
    q = (
        db.session.query(QRCode, User.username, func.count(LinkClick.id),
                         func.max(LinkClick.clicked_at))
        .join(User, QRCode.user_id == User.id)
        .outerjoin(LinkClick, LinkClick.qr_code_id == QRCode.id)
        .group_by(QRCode.id, User.username)
        .order_by(QRCode.created_at.desc())
    )
    if qr_id is not None:
        record = db.session.get(QRCode, qr_id) or abort(404)
        if record.user_id != current_user.id and not current_user.role_at_least("reporter"):
            abort(403)
        q = q.filter(QRCode.id == qr_id)
    elif not current_user.role_at_least("reporter"):
        q = q.filter(QRCode.user_id == current_user.id)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["ID", "Title", "Mode", "Short URL", "Long URL", "Created",
         "Created By", "Total Clicks", "Last Click"]
    )
    for qr, username, clicks, last_click in q.all():
        writer.writerow(
            [
                qr.id,
                qr.title,
                qr.generation_mode,
                qr.short_url or "",
                qr.long_url,
                qr.created_at.isoformat() if qr.created_at else "",
                username,
                clicks,
                last_click.isoformat() if last_click else "",
            ]
        )
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=qr_stats_export.csv"},
    )
