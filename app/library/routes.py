"""Library blueprint: every Bitly link on the account, browsable by any user.

/library/          browse + search the Library (lifetime stats)
/library/<id>      one link's lifetime stats
/library/<id>/favorite   add or remove a favorite (POST)
/library/mine      "My links": links I created in QRS Helper + my favorites
/library/stale     links with no recent clicks (thresholds in App Settings)
/library/stale.csv the stale list as CSV

Everything here is read-only toward Bitly: no page creates, edits or
archives a Bitly link. Available to every role from "user" up.
"""
import csv
import io
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from flask import (
    Blueprint, Response, abort, current_app, flash, redirect, render_template,
    request, url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import func, or_

from .. import db
from ..models import (
    BitlyLink, BitlyLinkDaily, Favorite, LinkCreator, QRCode, User, get_setting,
    get_setting_int,
)
from ..services import bitly, link_creators, retire
from ..utils import is_http_url, role_required

bp = Blueprint("library", __name__)

PAGE_SIZE = 50

# ── Sortable columns ─────────────────────────────────────────────────────
# Each column: (SQL expression, default direction, how empty values sort,
# optionally True when the shown number runs opposite to the expression).
# "low" treats an empty value as the earliest one (a never-clicked link has
# the oldest last click); "last" keeps empty values at the bottom either way.
def _owner_name():
    """Who made the link, as the Library shows it: the QRS Helper user for
    links made here, otherwise Bitly's creator."""
    kept = (
        db.session.query(func.coalesce(User.display_name, User.username,
                                       LinkCreator.creator_name,
                                       LinkCreator.creator_username))
        .select_from(LinkCreator)
        .outerjoin(User, LinkCreator.user_id == User.id)
        .filter(LinkCreator.bitly_id == BitlyLink.bitly_id)
        .limit(1)
        .correlate(BitlyLink)
        .scalar_subquery()
    )
    from_history = (
        db.session.query(func.coalesce(User.display_name, User.username))
        .join(QRCode, QRCode.user_id == User.id)
        .filter(QRCode.bitly_id == BitlyLink.bitly_id)
        .limit(1)
        .correlate(BitlyLink)
        .scalar_subquery()
    )
    return func.lower(func.coalesce(kept, from_history, BitlyLink.created_by))


def _columns():
    return {
        "title": (func.lower(func.coalesce(BitlyLink.title, BitlyLink.link)), "asc", "last"),
        "created": (BitlyLink.bitly_created_at, "desc", "low"),
        "created_by": (_owner_name(), "asc", "last"),
        "clicks": (BitlyLink.total_clicks, "desc", "last"),
        "last_click": (BitlyLink.last_clicked_at, "desc", "low"),
        # Days since the last click, or since creation for never-clicked
        # links. Sorted on that date, reversed: more days = an earlier date.
        "quiet": (func.coalesce(BitlyLink.last_clicked_at, BitlyLink.bitly_created_at), "desc", "last", True),
    }


# Older links and bookmarks used these names
_LEGACY_SORTS = {"newest": ("created", "desc"), "oldest": ("created", "asc")}
LIBRARY_SORTS = ("title", "created", "created_by", "clicks", "last_click")
STALE_SORTS = ("title", "created", "created_by", "clicks", "last_click", "quiet")


def _sort_args(allowed, default, default_dir=None):
    """(column, direction) from ?sort=&dir=, falling back to the default."""
    columns = _columns()
    key = request.args.get("sort", default)
    direction = request.args.get("dir")
    if key in _LEGACY_SORTS:
        key, legacy_dir = _LEGACY_SORTS[key]
        direction = direction or legacy_dir
    if key not in allowed:
        key, direction = default, None
    if direction not in ("asc", "desc"):
        direction = default_dir if key == default and default_dir else columns[key][1]
    return key, direction


def _order_by(key, direction):
    expr, _default, empty, *flags = _columns()[key]
    asc = direction == "asc"
    if flags and flags[0]:  # the column counts the other way from the date
        asc = not asc
    if empty == "low":
        empty_order = expr.is_(None).desc() if asc else expr.is_(None).asc()
    else:
        empty_order = expr.is_(None).asc()
    return (empty_order, expr.asc() if asc else expr.desc(),
            BitlyLink.id.asc() if asc else BitlyLink.id.desc())


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _favorite_ids():
    return {
        row.bitly_link_id
        for row in Favorite.query.filter_by(user_id=current_user.id).all()
    }


def _safe_next(default):
    """Only follow same-site relative paths (no open redirects)."""
    target = request.form.get("next") or request.args.get("next") or ""
    if target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return default


def _last_sync():
    return db.session.query(func.max(BitlyLink.last_seen_at)).scalar()


@bp.route("/")
@login_required
@role_required("user")
def index():
    q = (request.args.get("q") or "").strip()
    sort, direction = _sort_args(LIBRARY_SORTS, "clicks")
    domain = (request.args.get("domain") or "").strip()
    show_inactive = request.args.get("inactive") == "1"
    only_favorites = request.args.get("favorites") == "1"

    query = BitlyLink.query
    if not show_inactive:
        query = query.filter(BitlyLink.is_active.is_(True))
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(
                BitlyLink.title.ilike(like),
                BitlyLink.long_url.ilike(like),
                BitlyLink.link.ilike(like),
                BitlyLink.bitly_id.ilike(like),
                BitlyLink.custom_links_json.ilike(like),
                BitlyLink.tags_json.ilike(like),
                BitlyLink.created_by.ilike(like),
                BitlyLink.bitly_id.in_(link_creators.name_matches(like)),
            )
        )
    if domain:
        query = query.filter(BitlyLink.bitly_id.like(f"{domain}/%"))
    if only_favorites:
        query = query.join(Favorite, Favorite.bitly_link_id == BitlyLink.id).filter(
            Favorite.user_id == current_user.id
        )
    query = query.order_by(*_order_by(sort, direction))

    page = query.paginate(per_page=PAGE_SIZE, error_out=False)

    domains = _domains()

    totals = db.session.query(
        func.count(BitlyLink.id), func.coalesce(func.sum(BitlyLink.total_clicks), 0)
    ).filter(BitlyLink.is_active.is_(True)).one()

    return render_template(
        "library/index.html",
        page=page,
        q=q,
        sort=sort,
        direction=direction,
        domain=domain,
        domains=sorted(domains),
        show_inactive=show_inactive,
        only_favorites=only_favorites,
        favorite_ids=_favorite_ids(),
        total_links=totals[0],
        total_clicks=totals[1],
        last_sync=_last_sync(),
        app_owners=_app_owners([l.bitly_id for l in page.items]),
    )


def _domains():
    return {bid.split("/", 1)[0] for (bid,) in db.session.query(BitlyLink.bitly_id).all()}


def _app_owners(bitly_ids):
    """{bitly_id: owner} for links that were created in QRS Helper. Each
    owner has .label and .username. Comes from link_creators, so the name
    stays after the link's history item is deleted."""
    return link_creators.owners(bitly_ids)


@bp.route("/<int:link_id>")
@login_required
@role_required("user")
def detail(link_id):
    link = db.session.get(BitlyLink, link_id) or abort(404)
    days = (
        BitlyLinkDaily.query.filter_by(bitly_link_id=link.id)
        .order_by(BitlyLinkDaily.day.asc())
        .all()
    )
    today = _now().date()

    def clicks_since(n):
        cutoff = today - timedelta(days=n)
        return sum(d.clicks for d in days if d.day > cutoff)

    # Lifetime by month (from the first click or creation to this month)
    monthly = OrderedDict()
    start = None
    if link.bitly_created_at:
        start = link.bitly_created_at.date().replace(day=1)
    if days and (start is None or days[0].day < start):
        start = days[0].day.replace(day=1)
    if start:
        cur = start
        end = today.replace(day=1)
        while cur <= end:
            monthly[cur.strftime("%Y-%m")] = 0
            cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
    for d in days:
        key = d.day.strftime("%Y-%m")
        monthly[key] = monthly.get(key, 0) + d.clicks

    # Every day from the link's creation (or first click) to today, zeros
    # included, so the daily chart can zoom from 90 days out to the lifetime.
    by_day = {d.day: d.clicks for d in days}
    starts = [d for d in (link.bitly_created_at and link.bitly_created_at.date(),
                          days[0].day if days else None) if d]
    first_day = min(starts) if starts else today - timedelta(days=89)
    first_day = min(first_day, today)
    daily_labels, daily_values = [], []
    day = first_day
    while day <= today:
        daily_labels.append(day.isoformat())
        daily_values.append(by_day.get(day, 0))
        day += timedelta(days=1)

    owner_qr = link.qr_code
    owner = _app_owners([link.bitly_id]).get(link.bitly_id)
    return render_template(
        "library/detail.html",
        link=link,
        is_favorite=Favorite.query.filter_by(
            user_id=current_user.id, bitly_link_id=link.id
        ).first() is not None,
        clicks_30=clicks_since(30),
        clicks_90=clicks_since(90),
        chart={
            "monthly_labels": list(monthly.keys()),
            "monthly_values": list(monthly.values()),
            "daily_labels": daily_labels,
            "daily_values": daily_values,
        },
        owner=owner,
        owner_qr=owner_qr,
        can_open_record=bool(
            owner_qr and (owner_qr.user_id == current_user.id
                          or current_user.role_at_least("reporter"))
        ),
        favorite_count=Favorite.query.filter_by(bitly_link_id=link.id).count(),
        is_stale=_is_stale(link),
        stale_min_age_days=get_setting_int("stale_link_min_age_days"),
        stale_no_click_days=get_setting_int("stale_link_no_click_days"),
        retired_link_url=get_setting("retired_link_url") or "",
    )


@bp.route("/<int:link_id>/delete", methods=["POST"])
@login_required
@role_required("user")
def delete(link_id):
    """Delete a stale link from the Library: retire it, then archive it.

    1. Redirect the short link to a retired address (required; prefilled from
       the retired_link_url setting), so printed QR codes land somewhere
       useful instead of the old page.
    2. Archive it in Bitly, which removes it from the Library.

    If step 1 fails nothing changes. If step 2 fails the link keeps its new
    destination and stays in the Library, so it can be tried again.
    """
    link = db.session.get(BitlyLink, link_id) or abort(404)
    back = redirect(url_for("library.detail", link_id=link.id))
    if not _is_stale(link):
        flash("Only stale links can be deleted from the Library.", "warning")
        return back
    if request.form.get("confirm") != "yes":
        flash("Tick the confirmation box to delete this link.", "warning")
        return back
    retired_url = (request.form.get("retired_url") or "").strip()
    if not is_http_url(retired_url):
        flash("Enter the retired address as a full https:// link. Nothing changed.", "warning")
        return back

    try:
        retire.retire_and_archive(link.bitly_id, retired_url, current_user.id)
    except retire.RetireError as exc:
        flash(str(exc), "danger")
        return back
    flash(f"Deleted {link.display_link} from the Library. It now points to {retired_url} "
          "and is archived in Bitly.", "success")
    return redirect(url_for("library.stale"))


@bp.route("/<int:link_id>/favorite", methods=["POST"])
@login_required
@role_required("user")
def favorite(link_id):
    link = db.session.get(BitlyLink, link_id) or abort(404)
    action = request.form.get("action", "add")
    existing = Favorite.query.filter_by(
        user_id=current_user.id, bitly_link_id=link.id
    ).first()
    if action == "remove":
        if existing is not None:
            db.session.delete(existing)
            db.session.commit()
        flash("Removed from your favorites.", "info")
    else:
        if existing is None:
            db.session.add(Favorite(user_id=current_user.id, bitly_link_id=link.id))
            db.session.commit()
        flash("Added to your favorites.", "success")
    return redirect(_safe_next(url_for("library.detail", link_id=link.id)))


class _MadeRow:
    """One row of "Links I created": the history item if it still exists,
    otherwise what the Library and link_creators know."""

    def __init__(self, bitly_id, created_at, qr, link):
        self.bitly_id = bitly_id
        self.created_at = created_at
        self.qr = qr
        self.link = link
        if qr is not None:
            self.title, self.short_url = qr.title, qr.short_url
        elif link is not None:
            self.title, self.short_url = (link.title or link.display_link), link.display_link
        else:
            self.title, self.short_url = bitly_id, f"https://{bitly_id}"


def _links_i_made():
    """Short links the current user made in QRS Helper, newest first,
    including ones whose history items were deleted."""
    made = {
        lc.bitly_id: lc.created_at
        for lc in LinkCreator.query.filter_by(user_id=current_user.id).all()
    }
    items = (
        QRCode.query.filter(QRCode.bitly_id.isnot(None))
        .filter(or_(QRCode.user_id == current_user.id,
                    QRCode.bitly_id.in_(list(made) or [""])))
        .order_by(QRCode.id)
        .all()
    )
    first_item = {}
    for qr in items:
        first_item.setdefault(qr.bitly_id, qr)
        if qr.user_id == current_user.id and qr.bitly_id not in made:
            made[qr.bitly_id] = qr.created_at
    links = {
        l.bitly_id: l
        for l in BitlyLink.query.filter(BitlyLink.bitly_id.in_(list(made) or [""])).all()
    }
    rows = [_MadeRow(b, when, first_item.get(b), links.get(b)) for b, when in made.items()]
    return sorted(rows, key=lambda r: r.created_at or datetime.min, reverse=True)


@bp.route("/mine")
@login_required
@role_required("user")
def mine():
    created = _links_i_made()
    favorites = (
        db.session.query(BitlyLink)
        .join(Favorite, Favorite.bitly_link_id == BitlyLink.id)
        .filter(Favorite.user_id == current_user.id)
        .order_by(Favorite.created_at.desc())
        .all()
    )
    return render_template(
        "library/mine.html",
        created=created,
        favorites=favorites,
        favorite_ids=_favorite_ids(),
        last_sync=_last_sync(),
    )


def _stale_query():
    min_age = get_setting_int("stale_link_min_age_days")
    no_click = get_setting_int("stale_link_no_click_days")
    now = _now()
    query = BitlyLink.query.filter(
        BitlyLink.is_active.is_(True),
        BitlyLink.stats_refreshed_at.isnot(None),
        BitlyLink.bitly_created_at <= now - timedelta(days=min_age),
        or_(
            BitlyLink.last_clicked_at.is_(None),
            BitlyLink.last_clicked_at < now - timedelta(days=no_click),
        ),
    )
    return query, min_age, no_click


def _is_stale(link):
    if not link.is_active:
        return False
    query, _, _ = _stale_query()
    return query.filter(BitlyLink.id == link.id).first() is not None


@bp.route("/stale")
@login_required
@role_required("user")
def stale():
    # Default: the longest-quiet links first, never-clicked ones on top
    sort, direction = _sort_args(STALE_SORTS, "quiet")
    query, min_age, no_click = _stale_query()
    page = query.order_by(*_order_by(sort, direction)).paginate(
        per_page=PAGE_SIZE, error_out=False)
    unchecked = BitlyLink.query.filter(
        BitlyLink.is_active.is_(True), BitlyLink.stats_refreshed_at.is_(None)
    ).count()
    return render_template(
        "library/stale.html",
        page=page,
        sort=sort,
        direction=direction,
        min_age=min_age,
        no_click=no_click,
        unchecked=unchecked,
        favorite_ids=_favorite_ids(),
        app_owners=_app_owners([l.bitly_id for l in page.items]),
        now=_now(),
    )


@bp.route("/stale.csv")
@login_required
@role_required("user")
def stale_csv():
    query, _min_age, _no_click = _stale_query()
    rows = query.order_by(*_order_by("quiet", "desc")).all()
    owners = _app_owners([l.bitly_id for l in rows])
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Short link", "Title", "Long URL", "Created", "Created by (Bitly)",
                     "Created in QRS Helper by", "Lifetime clicks", "Last click"])
    for l in rows:
        owner = owners.get(l.bitly_id)
        writer.writerow([
            l.display_link, l.title or "", l.long_url or "",
            l.bitly_created_at.date().isoformat() if l.bitly_created_at else "",
            l.created_by or "", owner.username if owner else "",
            l.total_clicks,
            l.last_clicked_at.date().isoformat() if l.last_clicked_at else "never",
        ])
    return Response(
        buf.getvalue(), mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=stale_links.csv"},
    )
