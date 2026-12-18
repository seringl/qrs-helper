"""SQLAlchemy models — DESIGN.md v2.3 §6."""
from datetime import datetime, timezone

from flask_login import UserMixin

from . import db


def utcnow():
    return datetime.now(timezone.utc)


# Each role can do everything the roles before it can.
ROLES = ("no_access", "user", "reporter", "comms", "admin")
ROLE_ORDER = {r: i for i, r in enumerate(ROLES)}

ROLE_LABELS = {
    "no_access": "No access",
    "user": "User",
    "reporter": "Reporter",
    "comms": "Communications",
    "admin": "Admin",
}

# What each role adds on top of the one before it (Users page, Help page)
ROLE_SUMMARIES = {
    "no_access": "Can sign in but sees nothing until someone grants a role.",
    "user": "Create QR codes, cards and short links; browse the Library and Analytics; "
            "keep favorites; see and delete their own history.",
    "reporter": "Adds All History (read-only) and the CSV export.",
    "comms": "For the communications or public information team. Adds logos, card "
             "templates, QR design and Library settings (stale-link limits and the "
             "default retired address), and can delete anyone's history items.",
    "admin": "Everything, including users, Bitly domains, sign-in and App Settings.",
}


class User(db.Model, UserMixin):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(120), unique=True, nullable=False, index=True)
    email = db.Column(db.String(255))
    display_name = db.Column(db.String(120))
    password_hash = db.Column(db.String(255), nullable=True)  # NULL for LDAP users
    auth_type = db.Column(db.String(10), nullable=False, default="local")  # local | ldap | entra
    # Entra object ID (oid), saved on the first Sign in with Microsoft or
    # pasted by an admin; later sign-ins match on it, so a changed email or
    # name doesn't matter. One account per Microsoft identity.
    entra_oid = db.Column(db.String(64), unique=True)
    role = db.Column(db.String(20), nullable=False, default="no_access")
    can_custom_backhalves = db.Column(db.Boolean, nullable=False, default=False)
    default_logo_id = db.Column(db.Integer, db.ForeignKey("logos.id"), nullable=True)
    # §11 /preferences lists "preferred card template" — column added to
    # support it (small addition relative to the §6 schema).
    default_card_template_id = db.Column(
        db.Integer, db.ForeignKey("card_templates.id"), nullable=True
    )
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    force_password_reset = db.Column(db.Boolean, nullable=False, default=False)
    session_expiry_days = db.Column(db.Integer, nullable=True)  # NULL = global
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_login = db.Column(db.DateTime)

    def role_at_least(self, role):
        return ROLE_ORDER.get(self.role, 0) >= ROLE_ORDER[role]

    @property
    def label(self):
        return self.display_name or self.username


class Logo(db.Model):
    __tablename__ = "logos"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    filename = db.Column(db.String(512), nullable=False)
    is_global_default = db.Column(db.Boolean, nullable=False, default=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    uploaded_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    # §8.2: cached QRCode Monkey uploaded-image token so the same logo is
    # not re-uploaded on every generation. Refreshed if the API rejects it.
    qrm_token = db.Column(db.String(255), nullable=True)
    qrm_token_at = db.Column(db.DateTime, nullable=True)


class BitlyDomain(db.Model):
    __tablename__ = "bitly_domains"

    id = db.Column(db.Integer, primary_key=True)
    domain = db.Column(db.String(255), unique=True, nullable=False)
    is_default = db.Column(db.Boolean, nullable=False, default=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class CardTemplate(db.Model):
    __tablename__ = "card_templates"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    background_color = db.Column(db.String(7), nullable=False, default="#1E395E")
    panel_color = db.Column(db.String(7), nullable=False, default="#FFFFFF")
    text_color = db.Column(db.String(7), nullable=False, default="#FFFFFF")
    corner_style = db.Column(db.String(10), nullable=False, default="rounded")
    # Outer card corner radius (px). Inner panel radius is now independent
    # (was auto = outer - frame) so admins can tune both corners. §9.3
    corner_radius_px = db.Column(db.Integer, nullable=False, default=120)
    inner_corner_radius_px = db.Column(db.Integer, nullable=False, default=60)
    # QR size (px) centred within the white panel frame. §9.2
    qr_size_px = db.Column(db.Integer, nullable=False, default=980)
    # Vertical baseline (px from the top of the 1650-px card) for each text
    # line. Admins slide these up/down to taste. §9.2/§9.4
    cta_baseline_y = db.Column(db.Integer, nullable=False, default=1320)
    url_baseline_y = db.Column(db.Integer, nullable=False, default=1480)
    default_cta_text = db.Column(
        db.String(255), nullable=False, default="Scan for more info!"
    )
    is_default = db.Column(db.Boolean, nullable=False, default=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    @property
    def effective_radius(self):
        """Outer card corner radius after applying the corner style."""
        if self.corner_style == "square":
            return 0
        return self.corner_radius_px

    @property
    def effective_inner_radius(self):
        """Inner panel corner radius after applying the corner style."""
        if self.corner_style == "square":
            return 0
        return self.inner_corner_radius_px


class QRCode(db.Model):
    __tablename__ = "qr_codes"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    generation_mode = db.Column(db.String(20), nullable=False)
    title = db.Column(db.String(255), nullable=False)
    long_url = db.Column(db.Text, nullable=False)
    short_url = db.Column(db.String(255), nullable=True)
    bitly_id = db.Column(db.String(100), nullable=True)
    bitly_domain_id = db.Column(
        db.Integer, db.ForeignKey("bitly_domains.id"), nullable=True
    )
    custom_backhalf = db.Column(db.String(120), nullable=True)
    cta_text = db.Column(db.String(255), nullable=True)
    card_template_id = db.Column(
        db.Integer, db.ForeignKey("card_templates.id"), nullable=True
    )
    logo_id = db.Column(db.Integer, db.ForeignKey("logos.id"), nullable=True)
    qr_config_json = db.Column(db.Text, nullable=True)
    zip_path = db.Column(db.String(512), nullable=True)
    png_path = db.Column(db.String(512), nullable=True)
    svg_path = db.Column(db.String(512), nullable=True)
    qr_png_path = db.Column(db.String(512), nullable=True)
    qr_svg_path = db.Column(db.String(512), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    user = db.relationship("User", backref="qr_codes")
    clicks = db.relationship(
        "LinkClick", backref="qr_code", cascade="all, delete-orphan"
    )

    @property
    def click_count(self):
        return LinkClick.query.filter_by(qr_code_id=self.id).count()


class LinkClick(db.Model):
    __tablename__ = "link_clicks"

    id = db.Column(db.Integer, primary_key=True)
    qr_code_id = db.Column(
        db.Integer, db.ForeignKey("qr_codes.id"), nullable=False, index=True
    )
    clicked_at = db.Column(db.DateTime, nullable=False, index=True)
    country = db.Column(db.String(5))
    city = db.Column(db.String(120))
    device_type = db.Column(db.String(50))
    os = db.Column(db.String(50))
    browser = db.Column(db.String(50))
    referrer = db.Column(db.String(512))
    raw_json = db.Column(db.Text)
    harvested_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class BitlyLink(db.Model):
    """Every Bitly link the API token can see, whoever made it and wherever.

    Filled by the Library sync (services/library_sync.py). Lifetime click
    totals come straight from Bitly's summary endpoint, so the analytics
    retention cleanup (which trims link_clicks) never shortens them.
    """

    __tablename__ = "bitly_links"

    id = db.Column(db.Integer, primary_key=True)
    bitly_id = db.Column(db.String(255), unique=True, nullable=False, index=True)
    link = db.Column(db.String(255), nullable=False)
    long_url = db.Column(db.Text)
    title = db.Column(db.String(512))
    group_guid = db.Column(db.String(64))
    tags_json = db.Column(db.Text)
    custom_links_json = db.Column(db.Text)
    created_by = db.Column(db.String(255))  # Bitly login that made the link
    bitly_created_at = db.Column(db.DateTime, index=True)
    # False when the link was archived in Bitly or no longer comes back from
    # the API. Kept (not deleted) so favorites and history survive.
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    total_clicks = db.Column(db.Integer, nullable=False, default=0, index=True)
    last_clicked_at = db.Column(db.DateTime, index=True)
    first_seen_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_seen_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    stats_refreshed_at = db.Column(db.DateTime, index=True)
    # Set when someone deletes a stale link from the Library (archived in Bitly)
    removed_at = db.Column(db.DateTime)
    retired_from_url = db.Column(db.Text)  # destination before it was retired
    removed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"))

    removed_by = db.relationship("User", foreign_keys=[removed_by_id])

    daily = db.relationship(
        "BitlyLinkDaily", backref="bitly_link", cascade="all, delete-orphan",
        lazy="dynamic",
    )

    @property
    def tags(self):
        return _json_list(self.tags_json)

    @property
    def custom_links(self):
        return _json_list(self.custom_links_json)

    @property
    def display_link(self):
        """Prefer a branded custom back-half when Bitly reports one."""
        custom = self.custom_links
        return custom[0] if custom else self.link

    @property
    def domain(self):
        return self.bitly_id.split("/", 1)[0] if self.bitly_id else ""

    @property
    def qr_code(self):
        """The QRS Helper record that created this link, if any."""
        return (
            QRCode.query.filter_by(bitly_id=self.bitly_id)
            .order_by(QRCode.id)
            .first()
        )


class LinkCreator(db.Model):
    """Who made each short link that was created in QRS Helper.

    Kept apart from the history record (qr_codes) on purpose: deleting a
    history item removes its files and clicks, but the Library should still
    say who made the link. Nothing in the app deletes these rows. The name
    is copied in as well, so it survives even if the user is later removed.
    """

    __tablename__ = "link_creators"

    id = db.Column(db.Integer, primary_key=True)
    bitly_id = db.Column(db.String(255), unique=True, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    creator_name = db.Column(db.String(120))      # display name when recorded
    creator_username = db.Column(db.String(120))  # username when recorded
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    qr_code_id = db.Column(db.Integer)  # the history item it came from (may be deleted)
    # app = recorded when the link was made; backfill = copied from history
    # at startup; import = copied from an older database copy
    source = db.Column(db.String(20), nullable=False, default="app")

    user = db.relationship("User")

    @property
    def label(self):
        """The user's current name if they still exist, else the saved one."""
        if self.user is not None:
            return self.user.label
        return self.creator_name or self.creator_username or "a former user"

    @property
    def username(self):
        if self.user is not None:
            return self.user.username
        return self.creator_username or ""


class BitlyLinkDaily(db.Model):
    """Per-day click counts for a Library link (days with clicks only)."""

    __tablename__ = "bitly_link_daily"
    __table_args__ = (db.UniqueConstraint("bitly_link_id", "day"),)

    id = db.Column(db.Integer, primary_key=True)
    bitly_link_id = db.Column(
        db.Integer, db.ForeignKey("bitly_links.id"), nullable=False, index=True
    )
    day = db.Column(db.Date, nullable=False)
    clicks = db.Column(db.Integer, nullable=False, default=0)


class Favorite(db.Model):
    """A user's favorite Library link."""

    __tablename__ = "favorites"
    __table_args__ = (db.UniqueConstraint("user_id", "bitly_link_id"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    bitly_link_id = db.Column(
        db.Integer, db.ForeignKey("bitly_links.id"), nullable=False, index=True
    )
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    user = db.relationship("User", backref=db.backref("favorites", cascade="all, delete-orphan"))
    bitly_link = db.relationship(
        "BitlyLink", backref=db.backref("favorites", cascade="all, delete-orphan")
    )


def _json_list(value):
    import json

    if not value:
        return []
    try:
        data = json.loads(value)
    except ValueError:
        return []
    return data if isinstance(data, list) else []


class AppSetting(db.Model):
    __tablename__ = "app_settings"

    key = db.Column(db.String(120), primary_key=True)
    value = db.Column(db.Text)


SETTING_DEFAULTS = {
    "site_title": "QRS Helper",
    "site_subtitle": "QR & Shortlink Generator",
    "session_expiry_days": "0",
    "file_retention_days": "365",
    "open_registration": "false",
    "allow_bitly_default_domain": "false",
    "analytics_harvest_interval_min": "60",
    "analytics_retention_days": "365",
    "library_sync_interval_min": "120",
    "library_stats_batch_size": "200",
    "stale_link_min_age_days": "90",
    "stale_link_no_click_days": "90",
    "retired_link_url": "",
    "backup_enabled": "true",
    "backup_schedule": "0 2 * * *",
    "backup_timezone": "America/Chicago",
    "backup_keep_daily": "7",
    "backup_keep_weekly": "4",
    "backup_keep_monthly": "6",
    "allow_password_signin": "true",
    "entra_link_domains": "",
    "entra_auto_create": "true",
    "entra_default_role": "no_access",
    "entra_require_oid": "true",
}

SETTING_DESCRIPTIONS = {
    "site_title": "Title shown in the menu bar (Bebas Neue).",
    "site_subtitle": "Subtitle shown under the title in the menu bar.",
    "session_expiry_days": "Global session expiry in days. 0 = never expire.",
    "file_retention_days": "Days to keep generated files on disk. 0 = keep forever.",
    "open_registration": "Allow self-registration (true/false). New users get the no_access role.",
    "allow_bitly_default_domain": "If false, users may only use branded domains (true/false).",
    "analytics_harvest_interval_min": "Minutes between Bitly analytics harvests. Restart required to apply.",
    "analytics_retention_days": "Minimum days of click data to retain. 0 = keep forever.",
    "library_sync_interval_min": "Minutes between Library syncs (imports every Bitly link and refreshes lifetime stats). Restart required to apply.",
    "library_stats_batch_size": "Most links whose stats are refreshed per Library sync, to stay under Bitly's rate limits. Links refresh oldest-first.",
    "stale_link_min_age_days": "A link must be at least this many days old to count as stale.",
    "stale_link_no_click_days": "A link is stale when it has had no clicks in this many days.",
    "retired_link_url": "Default retired address (https://...) filled in when someone deletes a stale link. The short link is redirected here before it's archived in Bitly. Can be changed per link.",
    "backup_enabled": "Make database backups on the schedule below (true/false). Set false if host cron runs `flask backup-db` instead.",
    "backup_schedule": "When to back up, as a 5-field cron expression (minute hour day month weekday). 0 2 * * * = 2:00 AM every day.",
    "backup_timezone": "Time zone for the backup schedule, e.g. America/Chicago or UTC.",
    "backup_keep_daily": "Keep the newest backup from each of this many days.",
    "backup_keep_weekly": "Also keep the newest backup from each of this many weeks.",
    "backup_keep_monthly": "Also keep the newest backup from each of this many months. Set all three to 0 to keep every backup.",
    "allow_password_signin": "Once Sign in with Microsoft is set up, false turns off local password sign-in for everyone except the ADMIN_USERNAME account, which keeps its password as a way in (true/false).",
    "entra_link_domains": "Sign-in domains for Sign in with Microsoft, comma-separated (e.g. example.org). Only these Microsoft accounts can link to an existing account or get a new one. Empty = no one can until set.",
    "entra_auto_create": "Make an account on someone's first Sign in with Microsoft when none matches (true/false). False = an admin adds them first.",
    "entra_default_role": "Role for accounts made on a first Microsoft sign-in: no_access, user or reporter. no_access waits for an admin to grant access.",
    "entra_require_oid": "Existing accounts with a role above no_access (or custom back-halves) link to Microsoft only after an admin pastes their Entra Object ID on the Users page (true/false). Keeps a reassigned sign-in name from inheriting access.",
}


def get_setting(key):
    row = db.session.get(AppSetting, key)
    if row is not None and row.value is not None:
        return row.value
    return SETTING_DEFAULTS.get(key)


def get_setting_int(key):
    try:
        return int(get_setting(key))
    except (TypeError, ValueError):
        return int(SETTING_DEFAULTS.get(key, "0"))


def get_setting_bool(key):
    return str(get_setting(key)).strip().lower() in ("true", "1", "yes", "on")


def set_setting(key, value):
    row = db.session.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value=str(value))
        db.session.add(row)
    else:
        row.value = str(value)
    db.session.commit()
