"""Auth blueprint: login (local + directory), register, logout, reset."""
from datetime import datetime, timezone

from flask import (
    Blueprint, current_app, flash, redirect, render_template, request, session, url_for,
)
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy.exc import IntegrityError

from .. import bcrypt, db
from ..models import User, get_setting_bool, utcnow
from ..services import entra
from . import ldap_service

bp = Blueprint("auth", __name__)


def _finish_login(user):
    user.last_login = utcnow()
    db.session.commit()
    session.clear()  # a fresh session for every sign-in (no fixation)
    login_user(user)
    session["login_at"] = datetime.now(timezone.utc).isoformat()


def _setting_bool(key):
    try:
        return get_setting_bool(key)
    except Exception:  # noqa: BLE001 — tables may not exist on first boot
        return True


def password_signin_allowed(username):
    """Everyone may use a local password until Sign in with Microsoft is set
    up. After that the allow_password_signin setting decides, and the
    break-glass admin (ADMIN_USERNAME) always may."""
    if not entra.is_enabled() or _setting_bool("allow_password_signin"):
        return True
    return (username or "").lower() == entra.breakglass_username()


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("main.index"))

    ldap_enabled = ldap_service.is_enabled()
    ldap_available = ldap_service.is_available() if ldap_enabled else False

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        method = request.form.get("auth_method", "local")

        if not username or not password:
            flash("Username and password are required.", "danger")
        elif method == "directory" and ldap_enabled:
            try:
                info = ldap_service.authenticate(username, password)
            except Exception:  # noqa: BLE001 — outage → §7.4 fallback message
                info = None
                flash(
                    "Directory login is currently unavailable. "
                    "Please use local credentials.",
                    "warning",
                )
            else:
                if info is None:
                    flash("Directory login failed: check your credentials.", "danger")
                else:
                    user = User.query.filter_by(
                        username=info["username"], auth_type="ldap"
                    ).first()
                    if user is None:
                        user = User(
                            username=info["username"],
                            auth_type="ldap",
                            role="user",  # §7.3 LDAP users default to `user`
                        )
                        db.session.add(user)
                    user.email = info.get("email") or user.email
                    user.display_name = info.get("display_name") or user.display_name
                    if not user.is_active:
                        flash("This account has been disabled.", "danger")
                    else:
                        _finish_login(user)
                        return redirect(url_for("main.index"))
        else:
            user = User.query.filter_by(username=username, auth_type="local").first()
            if (
                user is None
                or user.password_hash is None
                or not password_signin_allowed(username)
                or not bcrypt.check_password_hash(user.password_hash, password)
            ):
                flash("Login failed: check your username and password."
                      + (" Staff can use Sign in with Microsoft." if entra.is_enabled() else ""),
                      "danger")
            elif not user.is_active:
                flash("This account has been disabled.", "danger")
            else:
                _finish_login(user)
                return redirect(url_for("main.index"))

    entra_on = entra.is_enabled()
    return render_template(
        "auth/login.html",
        ldap_enabled=ldap_enabled,
        ldap_available=ldap_available,
        open_registration=_open_registration(),
        entra_on=entra_on,
        password_open=not entra_on or _setting_bool("allow_password_signin"),
    )


@bp.route("/microsoft", methods=["POST"])
def microsoft():
    """Start Sign in with Microsoft. A POST with the CSRF token, so another
    site can't start a sign-in in someone's browser."""
    if not entra.is_enabled():
        flash("Sign in with Microsoft isn't set up yet.", "warning")
        return redirect(url_for("auth.login"))
    pending, url = entra.begin()
    session["entra"] = pending
    return redirect(url)


@bp.route("/callback")
def callback():
    pending = session.get("entra")
    try:
        # The state is checked before anything else, a cancellation included,
        # so a reply that doesn't match leaves a real sign-in in progress alone.
        entra.check_state(pending, request.args.get("state"))
    except entra.EntraError as e:
        flash(str(e), "danger")
        return redirect(url_for("auth.login"))
    session.pop("entra", None)  # single use from here, whatever happens next
    if request.args.get("error"):
        # The person cancelled, or Entra refused (not assigned to the app,
        # Conditional Access, consent). The details go to the log only.
        current_app.logger.info("Entra sign-in ended: %s %s", request.args.get("error"),
                                (request.args.get("error_description") or "")[:300])
        msg = ("Your Microsoft account isn't allowed to use this app. Ask an administrator."
               if request.args.get("error") in ("access_denied", "unauthorized_client", "consent_required")
               else "Microsoft didn't finish the sign-in. Try again.")
        flash(msg, "warning")
        return redirect(url_for("auth.login"))
    try:
        code = request.args.get("code")
        if not code:
            raise entra.EntraError("Microsoft didn't finish the sign-in. Try again.")
        claims = entra.validate_id_token(entra.exchange_code(code, pending["verifier"]),
                                         pending["nonce"])
        ident = entra.identity(claims)
        user, how = entra.match_user(ident)
        if not user.is_active:
            raise entra.EntraError("This account has been disabled. Ask an administrator.")
        changes = entra.apply_sign_in(user, ident)
        try:
            db.session.flush()
        except IntegrityError:
            # Another sign-in claimed this Microsoft account a moment ago.
            raise entra.EntraError("This Microsoft account is already linked to another account. "
                                   "Ask an administrator.")
        if how == "new":
            current_app.logger.info("Entra: created user %s with role %s", user.username, user.role)
        for change in changes:
            current_app.logger.info("Entra: %s: %s", user.username, change)
        _finish_login(user)
    except entra.EntraError as e:
        db.session.rollback()
        flash(str(e), "danger")
        return redirect(url_for("auth.login"))
    if user.role == "no_access":
        flash("You're signed in. An administrator must grant you access before you can "
              "create links or QR codes.", "info")
    return redirect(url_for("main.index"))


def _open_registration():
    try:
        return get_setting_bool("open_registration")
    except Exception:  # noqa: BLE001 — tables may not exist on first boot
        return True


@bp.route("/register", methods=["GET", "POST"])
def register():
    if not _open_registration():
        flash("Self-registration is currently disabled.", "warning")
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        display_name = request.form.get("display_name", "").strip()
        email = request.form.get("email", "").strip() or None
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")

        if not username or not password or not display_name:
            flash("Username, display name, and password are required.", "danger")
        elif len(password) < 8:
            flash("Password must be at least 8 characters.", "danger")
        elif password != confirm:
            flash("Passwords do not match.", "danger")
        elif User.query.filter_by(username=username).first():
            flash("That username is already taken.", "danger")
        else:
            user = User(
                username=username,
                display_name=display_name,
                email=email,
                auth_type="local",
                role="no_access",  # §7.2 until promoted by an admin
                password_hash=bcrypt.generate_password_hash(password).decode(),
            )
            db.session.add(user)
            db.session.commit()
            flash(
                "Account created. An administrator must grant you access "
                "before you can create links or QR codes.",
                "success",
            )
            return redirect(url_for("auth.login"))

    return render_template("auth/register.html")


@bp.route("/reset-password", methods=["GET", "POST"])
@login_required
def reset_password():
    if current_user.auth_type != "local":
        flash("Directory and Microsoft accounts manage passwords outside this app.", "warning")
        return redirect(url_for("main.index"))

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")
        if len(password) < 8:
            flash("Password must be at least 8 characters.", "danger")
        elif password != confirm:
            flash("Passwords do not match.", "danger")
        else:
            current_user.password_hash = bcrypt.generate_password_hash(
                password
            ).decode()
            current_user.force_password_reset = False
            db.session.commit()
            # The initial-password file (if any) is now stale — remove it.
            from flask import current_app

            from ..services.setup_service import clear_password_file
            clear_password_file(current_app)
            flash("Password updated.", "success")
            return redirect(url_for("main.index"))

    return render_template(
        "auth/reset_password.html", forced=current_user.force_password_reset
    )


@bp.route("/logout")
@login_required
def logout():
    logout_user()
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("auth.login"))
