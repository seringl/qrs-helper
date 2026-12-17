"""Admin blueprint: users, logos, card templates, domains, settings — §11."""
import json
import os
import re
import uuid

from flask import (
    Blueprint, Response, abort, current_app, flash, redirect, render_template,
    request, url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import func

from .. import bcrypt, db
from ..models import (
    ROLES, BitlyDomain, CardTemplate, Logo, QRCode, User,
    SETTING_DEFAULTS, SETTING_DESCRIPTIONS, get_setting, set_setting,
)
from ..services import entra
from ..services.analytics_harvester import cleanup_retention, harvest_all
from ..services.qr_monkey import DEFAULT_QR_STYLE
from ..services.setup_service import _dinopass_password
from ..utils import is_http_url, role_required

# ── QR design constants ──────────────────────────────────────────────────────

BODY_SHAPES = [
    ("square", "Square"), ("mosaic", "Mosaic"), ("dot", "Dot"),
    ("circle", "Circle (ring)"), ("circle-zebra", "Circle zebra"),
    ("circle-zebra-vertical", "Circle zebra vertical"),
    ("circular", "Circular"), ("edge-cut", "Edge cut"),
    ("edge-cut-smooth", "Edge cut smooth"), ("japanesse", "Japanese"),
    ("japanesse-circular", "Japanese circular"), ("sharp", "Sharp"),
    ("sharp-smooth", "Sharp smooth"), ("diamond", "Diamond"),
    ("diamond-small", "Diamond small"), ("star", "Star"), ("heart", "Heart"),
    ("pointed", "Pointed"), ("pointed-in", "Pointed in"),
    ("pointed-out", "Pointed out"), ("pointed-edge-cut", "Pointed edge cut"),
    ("wave", "Wave"), ("spike", "Spike"),
]

EYE_FRAMES = [
    ("frame0", "0 — plain square"), ("frame1", "1"), ("frame2", "2 — corner tab"),
    ("frame3", "3 — rounded"), ("frame4", "4 — circle"), ("frame5", "5 — leaf"),
    ("frame6", "6"), ("frame7", "7 — arrow"), ("frame8", "8 — diamond"),
    ("frame10", "10"), ("frame11", "11"), ("frame12", "12"),
    ("frame13", "13"), ("frame14", "14"), ("frame16", "16"),
]

EYE_BALLS = [
    ("ball0", "0 — plain square"), ("ball1", "1"), ("ball2", "2 — corner tab"),
    ("ball3", "3 — rounded"), ("ball4", "4 — circle"), ("ball5", "5 — leaf"),
    ("ball6", "6"), ("ball7", "7"), ("ball8", "8 — diamond"),
    ("ball10", "10"), ("ball11", "11"), ("ball12", "12"),
    ("ball13", "13"), ("ball14", "14"), ("ball15", "15"),
]

EYE_TRANSFORMS = [
    ("fh", "Flip horizontal"), ("fv", "Flip vertical"),
    ("r90", "Rotate 90°"), ("r180", "Rotate 180°"), ("r270", "Rotate 270°"),
]

_EYE_KEYS = [
    # erf = eye frame rotation, brf = eye ball rotation — qrcode-monkey.com/qr-code-api-with-logo/
    ("erf1", "Upper-left frame"), ("brf1", "Upper-left ball"),
    ("erf2", "Upper-right frame"), ("brf2", "Upper-right ball"),
    ("erf3", "Lower-left frame"), ("brf3", "Lower-left ball"),
]


def _parse_form_to_style(form):
    """Build a qr_style dict from a form submission."""
    def transforms(prefix):
        return [t for t, _ in EYE_TRANSFORMS if form.get(f"{prefix}_{t}") == "on"]

    return {
        "body": form.get("body", DEFAULT_QR_STYLE["body"]),
        "eye": form.get("eye", DEFAULT_QR_STYLE["eye"]),
        "eyeBall": form.get("eyeBall", DEFAULT_QR_STYLE["eyeBall"]),
        "bodyColor": form.get("bodyColor", DEFAULT_QR_STYLE["bodyColor"]),
        "bgColor": form.get("bgColor", DEFAULT_QR_STYLE["bgColor"]),
        "eyeColor": form.get("eyeColor", DEFAULT_QR_STYLE["eyeColor"]),
        "eyeBallColor": form.get("eyeBallColor", DEFAULT_QR_STYLE["eyeBallColor"]),
        "erf1": transforms("erf1"),
        "erf2": transforms("erf2"),
        "erf3": transforms("erf3"),
        "brf1": transforms("brf1"),
        "brf2": transforms("brf2"),
        "brf3": transforms("brf3"),
        "ecLevel": form.get("ecLevel", DEFAULT_QR_STYLE["ecLevel"]),
        "gradientEnabled": form.get("gradientEnabled") == "on",
        "gradientColor1": form.get("gradientColor1", DEFAULT_QR_STYLE["gradientColor1"]),
        "gradientColor2": form.get("gradientColor2", DEFAULT_QR_STYLE["gradientColor2"]),
        "gradientType": form.get("gradientType", DEFAULT_QR_STYLE["gradientType"]),
        "gradientOnEyes": form.get("gradientOnEyes") == "on",
    }


def _load_qr_style():
    """Return the current qr_style dict from app settings, falling back to defaults."""
    raw = get_setting("qr_style_json")
    if raw:
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            pass
    return dict(DEFAULT_QR_STYLE)

bp = Blueprint("admin", __name__)

HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
ALLOWED_LOGO_EXT = {".png", ".jpg", ".jpeg", ".svg"}


@bp.route("/")
@login_required
@role_required("comms")
def index():
    if current_user.role_at_least("admin"):
        return redirect(url_for("admin.users"))
    return redirect(url_for("admin.logos"))


# ── Users ────────────────────────────────────────────────────────────────
@bp.route("/users")
@login_required
@role_required("admin")
def users():
    rows = User.query.order_by(User.username).all()
    return render_template("admin/users.html", users=rows, roles=ROLES)


@bp.route("/users/new", methods=["POST"])
@login_required
@role_required("admin")
def create_user():
    """v2.4: admins create local users with a temp password (force-reset)."""
    username = request.form.get("username", "").strip()
    display_name = request.form.get("display_name", "").strip()
    email = request.form.get("email", "").strip() or None
    role = request.form.get("role", "user")
    if role not in ROLES:
        role = "user"
    method = request.form.get("auth_type", "local")
    oid_raw = request.form.get("entra_oid", "").strip()
    oid = entra.clean_oid(oid_raw)
    if not username or not display_name:
        flash("Username and display name are required.", "danger")
    elif User.query.filter_by(username=username).first():
        flash("That username is already taken.", "danger")
    elif method == "entra" and username.lower() == entra.breakglass_username():
        flash("The built-in admin account keeps its password; it can't use Microsoft sign-in.", "danger")
    elif method == "entra" and oid_raw and not oid:
        flash("The Entra Object ID must be a GUID (copy it from the user's page in Entra).", "danger")
    elif method == "entra" and oid and User.query.filter_by(entra_oid=oid).first():
        flash("Another account already has that Entra Object ID.", "danger")
    elif method == "entra":
        db.session.add(User(
            username=username, display_name=display_name, email=email,
            auth_type="entra", role=role, entra_oid=oid,
            can_custom_backhalves=request.form.get("can_custom_backhalves") == "on",
        ))
        db.session.commit()
        flash(f"User {username} created with role '{role}' for Sign in with Microsoft"
              + ("." if oid else ". They link on first sign-in by their sign-in name"
                 " (or paste their Entra Object ID to link them now)."), "success")
    else:
        password = _dinopass_password()
        db.session.add(
            User(
                username=username,
                display_name=display_name,
                email=email,
                auth_type="local",
                role=role,
                password_hash=bcrypt.generate_password_hash(password).decode(),
                force_password_reset=True,
                can_custom_backhalves=request.form.get("can_custom_backhalves") == "on",
            )
        )
        db.session.commit()
        flash(
            f"User {username} created with role '{role}'. Temporary password: "
            f"{password} (they must change it on first login)",
            "success",
        )
    return redirect(url_for("admin.users"))


@bp.route("/users/<int:user_id>", methods=["POST"])
@login_required
@role_required("admin")
def update_user(user_id):
    user = db.session.get(User, user_id) or abort(404)
    role = request.form.get("role")
    if role in ROLES:
        if user.id == current_user.id and role != "admin":
            flash("You cannot demote your own account.", "danger")
            return redirect(url_for("admin.users"))
        user.role = role
    user.can_custom_backhalves = request.form.get("can_custom_backhalves") == "on"
    if user.id != current_user.id:
        user.is_active = request.form.get("is_active") == "on"
    expiry = request.form.get("session_expiry_days", "").strip()
    user.session_expiry_days = int(expiry) if expiry.isdigit() else None

    # Sign-in method and Entra Object ID
    method = request.form.get("auth_type", user.auth_type)
    allowed = {"local", "entra"} | ({"ldap"} if user.auth_type == "ldap" else set())
    if "entra_oid" in request.form:
        raw = request.form.get("entra_oid", "").strip()
        oid = entra.clean_oid(raw)
        if raw and not oid:
            db.session.rollback()
            flash("The Entra Object ID must be a GUID (copy it from the user's page in Entra). "
                  "Nothing was changed.", "danger")
            return redirect(url_for("admin.users"))
        other = User.query.filter(User.entra_oid == oid, User.id != user.id).first() if oid else None
        if other:
            db.session.rollback()
            flash(f"{other.username} already has that Entra Object ID. Nothing was changed.", "danger")
            return redirect(url_for("admin.users"))
        user.entra_oid = oid
    if method in allowed and method != user.auth_type:
        if method == "entra" and user.username.lower() == entra.breakglass_username():
            db.session.rollback()
            flash("The built-in admin account keeps its password; it can't use Microsoft sign-in. "
                  "Nothing was changed.", "danger")
            return redirect(url_for("admin.users"))
        user.auth_type = method
        if method == "local" and not user.password_hash:
            flash(f"{user.username} now signs in with a password. Use Reset PW to give them one.",
                  "warning")
    db.session.commit()
    flash(f"Updated {user.username}.", "success")
    return redirect(url_for("admin.users"))


def _username_locked(user):
    """Why this account's username can't change here, or None."""
    if user.username.lower() == entra.breakglass_username():
        return ("This is the built-in admin account (ADMIN_USERNAME); its "
                "username is set in .env.")
    if user.auth_type == "ldap":
        return ("Directory sign-in finds this account by its directory "
                "username, so changing it here would split it in two.")
    return None


@bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin")
def edit_user(user_id):
    """Change someone's display name, username or email."""
    user = db.session.get(User, user_id) or abort(404)
    locked = _username_locked(user)
    form = {"username": user.username, "display_name": user.display_name or "",
            "email": user.email or ""}
    if request.method == "POST":
        form = {k: request.form.get(k, "").strip() for k in form}
        if locked:
            form["username"] = user.username
        error = None
        if not form["display_name"]:
            error = "Display name is required."
        elif len(form["display_name"]) > 120:
            error = "Display name can be at most 120 characters."
        elif not form["username"]:
            error = "Username is required."
        elif len(form["username"]) > 120 or any(c.isspace() for c in form["username"]):
            error = "Username can't contain spaces and can be at most 120 characters."
        elif form["username"].lower() != user.username.lower() and (
            form["username"].lower() == entra.breakglass_username()
        ):
            error = "That username is reserved for the built-in admin account."
        elif User.query.filter(func.lower(User.username) == form["username"].lower(),
                               User.id != user.id).first():
            error = "Another account already has that username."
        elif form["email"] and (len(form["email"]) > 255
                                or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", form["email"])):
            error = "That email address doesn't look right."
        if error:
            flash(error, "danger")
        else:
            changes = [f"{k}: {getattr(user, k) or ''!r} -> {form[k]!r}"
                       for k in form if (getattr(user, k) or "") != form[k]]
            user.username = form["username"]
            user.display_name = form["display_name"]
            user.email = form["email"] or None
            db.session.commit()
            if changes:
                current_app.logger.info("Admin %s edited user %s: %s",
                                        current_user.username, user.id, "; ".join(changes))
                flash(f"Updated {user.username}.", "success")
            else:
                flash("Nothing changed.", "info")
            return redirect(url_for("admin.users"))
    return render_template("admin/user_edit.html", user=user, form=form, locked=locked)


@bp.route("/users/<int:user_id>/reset-password", methods=["POST"])
@login_required
@role_required("admin")
def reset_user_password(user_id):
    user = db.session.get(User, user_id) or abort(404)
    if user.auth_type != "local":
        flash("Directory accounts manage passwords in the directory.", "warning")
        return redirect(url_for("admin.users"))
    password = _dinopass_password()
    user.password_hash = bcrypt.generate_password_hash(password).decode()
    user.force_password_reset = True
    db.session.commit()
    flash(
        f"Temporary password for {user.username}: {password} "
        "(they must change it on next login)",
        "success",
    )
    return redirect(url_for("admin.users"))


# ── Logos (§ logo library is admin-managed) ─────────────────────────────
@bp.route("/logos", methods=["GET", "POST"])
@login_required
@role_required("comms")
def logos():
    if request.method == "POST":
        file = request.files.get("file")
        name = request.form.get("name", "").strip()
        if not file or not file.filename or not name:
            flash("A display name and an image file are required.", "danger")
        else:
            ext = os.path.splitext(file.filename)[1].lower()
            if ext not in ALLOWED_LOGO_EXT:
                flash("Allowed formats: PNG, JPG, SVG.", "danger")
            elif not _content_ok(file, ext):
                flash("The file content does not match its extension.", "danger")
            else:
                filename = f"{uuid.uuid4().hex}{ext}"  # §14.1 UUID rename
                os.makedirs(current_app.config["UPLOAD_FOLDER"], exist_ok=True)
                file.save(os.path.join(current_app.config["UPLOAD_FOLDER"], filename))
                db.session.add(
                    Logo(name=name, filename=filename, uploaded_by=current_user.id)
                )
                db.session.commit()
                flash(f"Logo '{name}' uploaded.", "success")
        return redirect(url_for("admin.logos"))
    rows = Logo.query.order_by(Logo.name).all()
    return render_template("admin/logos.html", logos=rows)


def _content_ok(file, ext):
    """§14.1: validate content, not just the extension."""
    head = file.stream.read(512)
    file.stream.seek(0)
    if ext == ".png":
        return head.startswith(b"\x89PNG")
    if ext in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8")
    if ext == ".svg":
        sniff = head.lstrip()[:200].lower()
        return sniff.startswith(b"<?xml") or sniff.startswith(b"<svg")
    return False


@bp.route("/logos/<int:logo_id>", methods=["POST"])
@login_required
@role_required("comms")
def update_logo(logo_id):
    logo = db.session.get(Logo, logo_id) or abort(404)
    action = request.form.get("action")
    if action == "toggle":
        logo.is_active = not logo.is_active
    elif action == "default":
        Logo.query.update({Logo.is_global_default: False})
        logo.is_global_default = True
    db.session.commit()
    return redirect(url_for("admin.logos"))


# ── Card templates ───────────────────────────────────────────────────────
@bp.route("/templates", methods=["GET", "POST"])
@login_required
@role_required("comms")
def templates():
    if request.method == "POST":
        tpl, errors = _template_from_form(CardTemplate(created_by=current_user.id))
        if errors:
            for e in errors:
                flash(e, "danger")
        else:
            db.session.add(tpl)
            if tpl.is_default:
                CardTemplate.query.filter(CardTemplate.id != tpl.id).update(
                    {CardTemplate.is_default: False}
                )
            db.session.commit()
            flash(f"Template '{tpl.name}' created.", "success")
        return redirect(url_for("admin.templates"))
    rows = CardTemplate.query.order_by(CardTemplate.name).all()
    return render_template("admin/templates.html", templates=rows, edit=None)


@bp.route("/templates/<int:tpl_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("comms")
def edit_template(tpl_id):
    tpl = db.session.get(CardTemplate, tpl_id) or abort(404)
    if request.method == "POST":
        _, errors = _template_from_form(tpl)
        if errors:
            for e in errors:
                flash(e, "danger")
        else:
            if tpl.is_default:
                CardTemplate.query.filter(CardTemplate.id != tpl.id).update(
                    {CardTemplate.is_default: False}
                )
            db.session.commit()
            flash(f"Template '{tpl.name}' updated.", "success")
            return redirect(url_for("admin.templates"))
    rows = CardTemplate.query.order_by(CardTemplate.name).all()
    return render_template("admin/templates.html", templates=rows, edit=tpl)


def _template_from_form(tpl):
    form = request.form
    errors = []
    name = form.get("name", "").strip()
    if not name:
        errors.append("Template name is required.")
    for field in ("background_color", "panel_color", "text_color"):
        if not HEX_RE.match(form.get(field, "")):
            errors.append(f"{field.replace('_', ' ').title()} must be a hex colour like #1E395E.")
    style = form.get("corner_style", "rounded")
    if style not in ("square", "rounded", "custom"):
        errors.append("Invalid corner style.")

    def _clamp(field, default, lo, hi):
        try:
            return max(lo, min(hi, int(form.get(field, str(default)))))
        except (TypeError, ValueError):
            return default

    radius = _clamp("corner_radius_px", 120, 0, 300)
    inner_radius = _clamp("inner_corner_radius_px", 30, 0, 300)
    qr_size = _clamp("qr_size_px", 980, 400, 1050)
    cta_y = _clamp("cta_baseline_y", 1320, 1150, 1640)
    url_y = _clamp("url_baseline_y", 1480, 1150, 1640)

    if not errors:
        tpl.name = name
        tpl.background_color = form.get("background_color").upper()
        tpl.panel_color = form.get("panel_color").upper()
        tpl.text_color = form.get("text_color").upper()
        tpl.corner_style = style
        tpl.corner_radius_px = radius
        tpl.inner_corner_radius_px = inner_radius
        tpl.qr_size_px = qr_size
        tpl.cta_baseline_y = cta_y
        tpl.url_baseline_y = url_y
        tpl.default_cta_text = form.get("default_cta_text", "").strip() or "Scan for more info!"
        tpl.is_default = form.get("is_default") == "on"
        tpl.is_active = form.get("is_active", "on") == "on"
    return tpl, errors


@bp.route("/templates/<int:tpl_id>", methods=["POST"])
@login_required
@role_required("comms")
def toggle_template(tpl_id):
    tpl = db.session.get(CardTemplate, tpl_id) or abort(404)
    tpl.is_active = not tpl.is_active
    db.session.commit()
    return redirect(url_for("admin.templates"))


# ── Bitly domains ────────────────────────────────────────────────────────
@bp.route("/domains", methods=["GET", "POST"])
@login_required
@role_required("admin")
def domains():
    if request.method == "POST":
        domain = request.form.get("domain", "").strip().lower()
        domain = domain.removeprefix("https://").removeprefix("http://").strip("/")
        if not domain or "." not in domain:
            flash("Enter a domain like example.co (no https://).", "danger")
        elif BitlyDomain.query.filter_by(domain=domain).first():
            flash("That domain is already configured.", "warning")
        else:
            row = BitlyDomain(domain=domain, is_default=request.form.get("is_default") == "on")
            db.session.add(row)
            if row.is_default:
                BitlyDomain.query.filter(BitlyDomain.domain != domain).update(
                    {BitlyDomain.is_default: False}
                )
            db.session.commit()
            flash(f"Domain {domain} added.", "success")
        return redirect(url_for("admin.domains"))
    rows = BitlyDomain.query.order_by(BitlyDomain.domain).all()
    return render_template("admin/domains.html", domains=rows)


@bp.route("/domains/<int:domain_id>", methods=["POST"])
@login_required
@role_required("admin")
def update_domain(domain_id):
    row = db.session.get(BitlyDomain, domain_id) or abort(404)
    action = request.form.get("action")
    if action == "toggle":
        row.is_active = not row.is_active
    elif action == "default":
        BitlyDomain.query.update({BitlyDomain.is_default: False})
        row.is_default = True
    db.session.commit()
    return redirect(url_for("admin.domains"))


# ── App settings ─────────────────────────────────────────────────────────
@bp.route("/settings", methods=["GET", "POST"])
@login_required
@role_required("admin")
def settings():
    if request.method == "POST":
        for key in SETTING_DEFAULTS:
            if key in request.form:
                value = request.form[key].strip()
                if key == "entra_default_role" and value not in entra.NEW_USER_ROLES:
                    flash("Entra default role must be no_access, user or reporter; "
                          "that setting wasn't changed.", "danger")
                    continue
                if key == "retired_link_url" and value and not is_http_url(value):
                    flash("Retired link URL must be a full http:// or https:// address; "
                          "that setting wasn't changed.", "danger")
                    continue
                set_setting(key, value)
        flash("Settings saved.", "success")
        return redirect(url_for("admin.settings"))
    # Backup settings live on the Backups tab, where they're validated.
    values = {k: get_setting(k) for k in SETTING_DEFAULTS if not k.startswith("backup_")}
    return render_template(
        "admin/settings.html", values=values, descriptions=SETTING_DESCRIPTIONS,
        entra_on=entra.is_enabled(), entra_missing=entra.config_problem(),
        entra_redirect=entra.redirect_uri() if entra._base_url() else None,
    )


# ── Branding (v2.5): site logo upload ────────────────────────────────────
@bp.route("/settings/branding", methods=["POST"])
@login_required
@role_required("admin")
def branding():
    if request.form.get("remove_logo") == "on":
        set_setting("site_logo_filename", "")
        flash("Site logo removed.", "success")
        return redirect(url_for("admin.settings"))
    file = request.files.get("site_logo")
    if not file or not file.filename:
        flash("Choose an image file to upload.", "danger")
        return redirect(url_for("admin.settings"))
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_LOGO_EXT:
        flash("Allowed formats: PNG, JPG, SVG.", "danger")
    elif not _content_ok(file, ext):
        flash("The file content does not match its extension.", "danger")
    else:
        filename = f"site_{uuid.uuid4().hex}{ext}"
        os.makedirs(current_app.config["UPLOAD_FOLDER"], exist_ok=True)
        file.save(os.path.join(current_app.config["UPLOAD_FOLDER"], filename))
        set_setting("site_logo_filename", filename)
        flash("Site logo updated.", "success")
    return redirect(url_for("admin.settings"))


# ── Troubleshooting (v2.5): manual job triggers ──────────────────────────
@bp.route("/troubleshoot/harvest", methods=["POST"])
@login_required
@role_required("admin")
def trigger_harvest():
    """Run the Bitly analytics harvest immediately (normally hourly)."""
    from ..models import LinkClick

    before = LinkClick.query.count()
    harvest_all(current_app._get_current_object())
    after = LinkClick.query.count()
    flash(f"Harvest complete: {after - before} new click record(s) ({after} total).", "success")
    return redirect(url_for("admin.settings"))


@bp.route("/troubleshoot/cleanup", methods=["POST"])
@login_required
@role_required("admin")
def trigger_cleanup():
    """Run the file/analytics retention cleanup immediately (normally daily)."""
    cleanup_retention(current_app._get_current_object())
    flash("Retention cleanup complete. Details are in the application log.", "success")
    return redirect(url_for("admin.settings"))


@bp.route("/troubleshoot/library-sync", methods=["POST"])
@login_required
@role_required("admin")
def trigger_library_sync():
    """Start a Library sync now (normally every library_sync_interval_min).

    A full sync can take minutes (one Bitly call per link, spaced for rate
    limits), so it runs in a background thread and the page returns at once.
    """
    import threading

    from ..services.library_sync import sync_library

    app = current_app._get_current_object()
    if app.testing:
        summary = sync_library(app)
        flash(f"Library sync complete: {summary}", "success")
    else:
        threading.Thread(target=sync_library, args=(app,), daemon=True).start()
        flash(
            "Library sync started in the background. Refresh the Library in a few "
            "minutes; progress is in the application log.",
            "success",
        )
    return redirect(url_for("admin.settings"))


# ── Database backups ─────────────────────────────────────────────────────
BACKUP_SETTING_KEYS = (
    "backup_enabled", "backup_schedule", "backup_timezone",
    "backup_keep_daily", "backup_keep_weekly", "backup_keep_monthly",
)


@bp.route("/backups")
@login_required
@role_required("admin")
def backups():
    from ..services import backup as backup_svc

    app = current_app._get_current_object()
    return render_template(
        "admin/backups.html",
        backups=backup_svc.list_backups(app),
        folder=backup_svc.backup_dir(app),
        supported=backup_svc.sqlite_path(app) is not None,
        last_result=get_setting("backup_last_result"),
        values={k: get_setting(k) for k in BACKUP_SETTING_KEYS},
        descriptions=SETTING_DESCRIPTIONS,
        human_size=backup_svc.human_size,
    )


@bp.route("/backups/settings", methods=["POST"])
@login_required
@role_required("admin")
def backup_settings():
    from ..services.backup import validate_schedule

    form = {k: request.form.get(k, "").strip() for k in BACKUP_SETTING_KEYS}
    errors = []
    if form["backup_enabled"] not in ("true", "false"):
        errors.append("Scheduled backups must be on or off.")
    error = validate_schedule(form["backup_schedule"], form["backup_timezone"])
    if error:
        errors.append(error)
    for key in ("backup_keep_daily", "backup_keep_weekly", "backup_keep_monthly"):
        if not form[key].isdigit() or int(form[key]) > 3650:
            errors.append(f"{key.replace('_', ' ').capitalize()} must be a whole number from 0 to 3650.")
    if errors:
        for e in errors:
            flash(e + " Backup settings weren't changed.", "danger")
        return redirect(url_for("admin.backups"))
    for key, value in form.items():
        set_setting(key, value)
    flash("Backup settings saved. A schedule change takes effect within 5 minutes.", "success")
    return redirect(url_for("admin.backups"))


@bp.route("/backups/run", methods=["POST"])
@login_required
@role_required("admin")
def run_backup():
    from ..services.backup import BackupError, create_backup, human_size, record_result, rotate_backups

    app = current_app._get_current_object()
    try:
        made = create_backup(app, kind="manual")
    except BackupError as exc:
        record_result(app, f"FAILED {exc}")
        flash(f"Backup failed: {exc}", "danger")
        return redirect(url_for("admin.backups"))
    deleted = rotate_backups(app)
    record_result(app, f"OK {made.name} ({human_size(made.size)}); removed {len(deleted)} old backup(s).")
    msg = f"Backup written: {made.name} ({human_size(made.size)})."
    if deleted:
        msg += f" Removed {len(deleted)} old backup(s) under the retention settings."
    flash(msg, "success")
    return redirect(url_for("admin.backups"))


@bp.route("/backups/<name>/download")
@login_required
@role_required("admin")
def download_backup(name):
    from flask import send_file

    from ..services.backup import get_backup

    found = get_backup(current_app._get_current_object(), name)
    if found is None:
        abort(404)
    return send_file(found.path, mimetype="application/gzip",
                     as_attachment=True, download_name=found.name)


# ── All history ──────────────────────────────────────────────────────────
@bp.route("/history")
@login_required
@role_required("reporter")
def history():
    # One All History page for everyone allowed to see it (it has Delete)
    return redirect(url_for("history.all_history"))


# ── Library settings: the Communications role can change these ──────────
LIBRARY_SETTING_KEYS = ("stale_link_min_age_days", "stale_link_no_click_days", "retired_link_url")


@bp.route("/library-settings", methods=["GET", "POST"])
@login_required
@role_required("comms")
def library_settings():
    if request.method == "POST":
        changed = []
        for key in ("stale_link_min_age_days", "stale_link_no_click_days"):
            raw = (request.form.get(key) or "").strip()
            if not raw.isdigit() or not 1 <= int(raw) <= 3650:
                flash("Days must be a whole number from 1 to 3650. Nothing was changed.", "danger")
                return redirect(url_for("admin.library_settings"))
        retired = (request.form.get("retired_link_url") or "").strip()
        if retired and not is_http_url(retired):
            flash("The retired address must be a full https:// link. Nothing was changed.", "danger")
            return redirect(url_for("admin.library_settings"))
        for key in LIBRARY_SETTING_KEYS:
            value = (request.form.get(key) or "").strip()
            if key != "retired_link_url":
                value = str(int(value))
            if (get_setting(key) or "") != value:
                set_setting(key, value)
                changed.append(key)
        if changed:
            current_app.logger.info("Library settings changed by user %s: %s",
                                    current_user.id, ", ".join(changed))
            flash("Library settings saved.", "success")
        else:
            flash("Nothing changed.", "info")
        return redirect(url_for("admin.library_settings"))
    return render_template(
        "admin/library_settings.html",
        values={k: get_setting(k) or "" for k in LIBRARY_SETTING_KEYS},
        descriptions=SETTING_DESCRIPTIONS,
    )


# ── QR design settings ───────────────────────────────────────────────────────
@bp.route("/qr-design", methods=["GET", "POST"])
@login_required
@role_required("comms")
def qr_design():
    if request.method == "POST":
        method = request.form.get("qr_method", "qrcode_monkey")
        if method not in ("qrcode_monkey", "local"):
            method = "qrcode_monkey"
        style = _parse_form_to_style(request.form)
        set_setting("qr_method", method)
        set_setting("qr_style_json", json.dumps(style))
        flash("QR design settings saved.", "success")
        return redirect(url_for("admin.qr_design"))

    qr_method = get_setting("qr_method") or "qrcode_monkey"
    qr_style = _load_qr_style()
    return render_template(
        "admin/qr_design.html",
        qr_method=qr_method,
        s=qr_style,
        body_shapes=BODY_SHAPES,
        eye_frames=EYE_FRAMES,
        eye_balls=EYE_BALLS,
        eye_transforms=EYE_TRANSFORMS,
        eye_keys=_EYE_KEYS,
    )


@bp.route("/qr-design/preview", methods=["POST"])
@login_required
@role_required("comms")
def qr_design_preview():
    """Return a small PNG preview of the current form state (not yet saved)."""
    from ..services import qr_local, qr_monkey as qrm

    method = request.form.get("qr_method", "qrcode_monkey")
    style = _parse_form_to_style(request.form)
    preview_url = (request.form.get("preview_url") or "https://qrstandards.com").strip()
    if not preview_url:
        preview_url = "https://qrstandards.com"

    try:
        if method == "local":
            content, _ = qr_local.generate(preview_url, "png", 400, style=style)
        else:
            content, _ = qrm.generate(preview_url, "png", 400, style=style)
    except (qr_local.QRLocalError, qrm.QRMonkeyError) as exc:
        return str(exc), 502

    return Response(content, mimetype="image/png")
