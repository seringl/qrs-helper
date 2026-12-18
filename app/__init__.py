"""Application factory. See DESIGN.md v2.3."""
import os
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from flask import Flask, redirect, request, session, url_for
from flask_bcrypt import Bcrypt
from flask_login import LoginManager
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

db = SQLAlchemy()
login_manager = LoginManager()
bcrypt = Bcrypt()
csrf = CSRFProtect()
migrate = Migrate()


def create_app():
    load_dotenv()
    app = Flask(__name__, instance_relative_config=True)
    os.makedirs(app.instance_path, exist_ok=True)

    env = os.environ.get("FLASK_ENV", "production")
    is_dev = env == "development"

    app.config["ENV_NAME"] = env
    app.config["DEBUG"] = is_dev
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or "dev-insecure-change-me"

    # §5/§6.1: DATABASE_URL is derived from instance_path when unset, so the
    # SQLite file always lands at <project-root>/instance/app.db regardless
    # of working directory.
    app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("DATABASE_URL") or (
        "sqlite:///" + os.path.join(app.instance_path, "app.db")
    )
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    app.config["UPLOAD_FOLDER"] = os.environ.get("UPLOAD_FOLDER") or os.path.join(
        app.instance_path, "uploads"
    )
    app.config["OUTPUT_FOLDER"] = os.environ.get("OUTPUT_FOLDER") or os.path.join(
        app.instance_path, "outputs"
    )
    app.config["MAX_CONTENT_LENGTH"] = (
        int(os.environ.get("MAX_UPLOAD_MB", "5")) * 1024 * 1024
    )
    app.config["BCRYPT_LOG_ROUNDS"] = 12  # §14.1

    # §14.2 Session cookie security. Secure flags are disabled in
    # development so the app can run without a TLS proxy.
    app.config["SESSION_COOKIE_SECURE"] = not is_dev
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["REMEMBER_COOKIE_SECURE"] = not is_dev
    app.config["REMEMBER_COOKIE_HTTPONLY"] = True
    app.config["REMEMBER_COOKIE_SAMESITE"] = "Lax"

    # §14.3 ProxyFix: required so request.scheme is correct behind nginx.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    bcrypt.init_app(app)
    csrf.init_app(app)

    login_manager.login_view = "auth.login"
    login_manager.login_message_category = "warning"

    from . import models  # noqa: F401  (register models with SQLAlchemy)

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(models.User, int(user_id))

    # Blueprints
    from .auth.routes import bp as auth_bp
    from .create.routes import bp as create_bp
    from .history.routes import bp as history_bp
    from .stats.routes import bp as stats_bp
    from .admin.routes import bp as admin_bp
    from .preferences.routes import bp as preferences_bp
    from .main.routes import bp as main_bp
    from .library.routes import bp as library_bp

    app.register_blueprint(main_bp)  # /, /help, /branding/logo
    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(create_bp)  # /create, /result/<id>, /files/...
    app.register_blueprint(history_bp, url_prefix="/history")
    app.register_blueprint(stats_bp, url_prefix="/stats")
    app.register_blueprint(admin_bp, url_prefix="/admin")
    app.register_blueprint(preferences_bp, url_prefix="/preferences")
    app.register_blueprint(library_bp, url_prefix="/library")

    @app.route("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.url_defaults
    def _static_version(endpoint, values):
        """Add ?v=<file time> to static URLs, so browsers fetch a changed
        CSS or JS file after an update instead of a cached copy (nginx
        tells browsers to keep static files for 7 days)."""
        if endpoint != "static" or "v" in values:
            return
        filename = values.get("filename")
        if not filename:
            return
        try:
            values["v"] = int(os.path.getmtime(os.path.join(app.static_folder, filename)))
        except OSError:
            pass

    @app.context_processor
    def inject_roles():
        return {"role_labels": models.ROLE_LABELS, "role_summaries": models.ROLE_SUMMARIES}

    @app.context_processor
    def inject_branding():
        """v2.5: editable site title/subtitle/logo on every page."""
        try:
            title = models.get_setting("site_title") or "QRS Helper"
            subtitle = models.get_setting("site_subtitle") or "QR & Shortlink Generator"
            logo = models.get_setting("site_logo_filename")
        except Exception:  # tables may not exist on very first boot
            title, subtitle, logo = "QRS Helper", "QR & Shortlink Generator", None
        return {
            "site_title": title,
            "site_subtitle": subtitle,
            "site_logo_url": url_for("main.site_logo") if logo else None,
        }

    @app.before_request
    def _session_guard():
        from flask_login import current_user, logout_user

        if not current_user.is_authenticated:
            return None
        if request.endpoint in ("static", None):
            return None

        # §7.2 session expiry: per-user override, else global setting; 0 = never
        days = current_user.session_expiry_days
        if days is None:
            days = models.get_setting_int("session_expiry_days")
        if days and days > 0:
            login_at = session.get("login_at")
            if login_at:
                started = datetime.fromisoformat(login_at)
                if datetime.now(timezone.utc) - started > timedelta(days=days):
                    logout_user()
                    session.clear()
                    return redirect(url_for("auth.login"))
            else:
                session["login_at"] = datetime.now(timezone.utc).isoformat()

        # §7.1 force password reset on first login
        allowed = ("auth.reset_password", "auth.logout", "healthz")
        if current_user.force_password_reset and request.endpoint not in allowed:
            return redirect(url_for("auth.reset_password"))
        return None

    @app.errorhandler(403)
    def forbidden(_e):
        from flask import render_template

        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def not_found(_e):
        from flask import render_template

        return render_template("errors/404.html"), 404

    # First-run initialisation CLI (called by docker-entrypoint.sh)
    from .services.setup_service import initialize, reset_admin_password

    @app.cli.command("init-app")
    def init_app_command():
        """First run: create schema, dirs, admin account, seed data."""
        initialize(app)

    @app.cli.command("reset-admin-password")
    def reset_admin_password_command():
        """Reset the admin password and reprint it (recovery if it was missed)."""
        reset_admin_password(app)

    import click

    @app.cli.command("backup-db")
    @click.option("--no-rotate", is_flag=True, help="Make the backup but delete nothing.")
    def backup_db_command(no_rotate):
        """Back up the SQLite database to instance/backups/, then rotate old
        backups by the Backups settings. For host cron:
        docker compose exec -T app flask backup-db"""
        from .services.backup import BackupError, create_backup, human_size, record_result, rotate_backups

        try:
            made = create_backup(app, kind="cli")
        except BackupError as exc:
            record_result(app, f"FAILED {exc}")
            raise click.ClickException(str(exc))
        deleted = [] if no_rotate else rotate_backups(app)
        record_result(app, f"OK {made.name} ({human_size(made.size)}); removed {len(deleted)} old backup(s).")
        click.echo(f"Backup written: {made.path} ({human_size(made.size)})")
        for name in deleted:
            click.echo(f"Removed old backup: {name}")

    @app.cli.command("import-link-creators")
    @click.argument("old_db", type=click.Path(exists=True, dir_okay=False))
    def import_link_creators_command(old_db):
        """Bring back who made each short link from an older copy of the
        database (for example a backup from before history items were
        deleted). Only adds names that are missing; never changes existing
        ones. Users are matched by username."""
        from .services.link_creators import import_from_db

        added, skipped = import_from_db(old_db)
        click.echo(f"Added the creator for {added} link(s); {skipped} already had one.")

    @app.cli.command("rotate-backups")
    def rotate_backups_command():
        """Delete old backups by the Backups retention settings."""
        from .services.backup import rotate_backups

        deleted = rotate_backups(app)
        for name in deleted:
            click.echo(f"Removed old backup: {name}")
        click.echo(f"{len(deleted)} old backup(s) removed.")

    # §12.4 background scheduler (analytics harvest + retention cleanup)
    _maybe_start_scheduler(app)

    return app


def _maybe_start_scheduler(app):
    if app.testing or os.environ.get("ENABLE_SCHEDULER", "1") != "1":
        return
    # Avoid double-start under the dev server's reloader.
    if app.config["ENV_NAME"] == "development" and os.environ.get(
        "WERKZEUG_RUN_MAIN"
    ) != "true":
        return
    # Don't start the scheduler for one-off CLI commands (init-app, db, shell).
    import sys

    if any(a in sys.argv for a in (
        "init-app", "db", "shell", "backup-db", "rotate-backups", "reset-admin-password",
    )):
        return

    # Gunicorn runs several worker processes and each one calls create_app().
    # Only the worker that wins this lock runs the scheduler; otherwise every
    # job would run once per worker (4x the Bitly calls, racing inserts).
    if not _acquire_scheduler_lock(app):
        return

    from datetime import datetime, timedelta

    from apscheduler.schedulers.background import BackgroundScheduler

    from .models import get_setting_int
    from .services.analytics_harvester import cleanup_retention, harvest_all
    from .services.library_sync import sync_library

    with app.app_context():
        try:
            interval = get_setting_int("analytics_harvest_interval_min") or 60
            library_interval = get_setting_int("library_sync_interval_min") or 120
        except Exception:
            # tables may not exist yet on very first boot
            interval, library_interval = 60, 120

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        harvest_all, "interval", minutes=interval, args=[app], id="harvest",
        max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        cleanup_retention, "interval", hours=24, args=[app], id="cleanup",
        max_instances=1, coalesce=True,
    )
    # First Library sync a few minutes after start-up, then on its interval.
    scheduler.add_job(
        sync_library, "interval", minutes=library_interval, args=[app],
        id="library_sync", max_instances=1, coalesce=True,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=3),
    )
    # Database backups: the cron schedule lives in settings, so a small job
    # re-reads it every 5 minutes and adds, moves or removes the backup job.
    from .services.backup import sync_backup_job

    scheduler.add_job(
        sync_backup_job, "interval", minutes=5, args=[app, scheduler],
        id="backup_schedule_sync", max_instances=1, coalesce=True,
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30),
    )
    scheduler.start()
    app.extensions["scheduler"] = scheduler


def _acquire_scheduler_lock(app):
    """Hold an exclusive lock on instance/scheduler.lock for this process's
    lifetime. Returns False if another process already holds it."""
    try:
        import fcntl
    except ImportError:  # non-POSIX dev machine: single process anyway
        return True
    path = os.path.join(app.instance_path, "scheduler.lock")
    fh = open(path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return False
    app.extensions["scheduler_lock"] = fh  # keep the handle (and lock) alive
    return True
