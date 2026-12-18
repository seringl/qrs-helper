# QRS Helper

A self-hosted web app for creating branded **QR codes**, **Bitly short links**,
and **print-ready cards** from a single form. Built with Flask and packaged to
run entirely in Docker — the only thing you install is Docker itself.

## What it does

- **Full card** — creates a Bitly short link, a branded QR code (logo embedded
  by QRCode Monkey), and a print-ready 4.25" × 5.5" card. Clicks are tracked.
- **QR code only** — a branded QR for a URL you already have, delivered as a
  high-resolution PNG and a vector SVG, plus the full framed card.
- **Short link only** — just a tidy, tracked Bitly link.

- **Link Library** — every active Bitly link on the account (including links
  made directly in Bitly), searchable by any user, with lifetime click stats.
  Users keep favorites, see the links they made on **My links**, and review
  links nobody clicks any more on **Stale links**.

Other features: user accounts with roles (local or LDAP), an admin area for
logos / Bitly domains / card templates / app settings, a click-analytics
dashboard, and automatic hourly analytics harvesting.

## Card templates

Admins design cards in **Admin → Card Templates** with live-preview sliders
(each with − / + buttons) for the outer and inner corner radius, QR size, and the
vertical position of the call-to-action and URL text. Card text uses Inter
SemiBold (CTA) and Inter Light (URL).

## Quick start

You need [Docker](https://docs.docker.com/get-docker/) and a
[Bitly API token](https://app.bitly.com/settings/api).

```bash
git clone https://github.com/seringl/qrs-helper.git
cd qrs-helper
cp .env.example .env        # edit .env: set SECRET_KEY and BITLY_API_TOKEN
docker compose up --build -d
```

The first build downloads the base image, Python packages, and fonts (Inter +
Bebas Neue) — a few minutes. After that, startups take seconds.

Get the one-time admin password — it is saved to
`instance/INITIAL_ADMIN_PASSWORD.txt` and also printed to the container log:

```bash
docker compose logs app | grep "Temporary password"
```

Then open `https://your-server-address` (a self-signed certificate is generated
on first run; click through the browser warning for testing). Log in as
`qrsadmin`, set a new password, and follow the in-app **Help → Admin & setup**
checklist.

Generate a `SECRET_KEY` with:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

## QR code generation

Two methods are available, selectable in **Admin → QR Design**:

- **QRCode-Monkey.com API** (default) — produces fully styled, branded QR codes
  with custom module shapes, eye shapes, per-eye colors, gradients, and logo
  embedding. Requires an outbound HTTPS connection to the free API.
- **Local generation (segno)** — generates QR codes entirely on-server with no
  external API call. Supports body color, background color, and error correction
  level; shape and logo options are not available in this mode.

The QR Design settings page also includes a live preview so you can verify the
style before saving.

## Link Library

**Library → Browse the Library** lists every unarchived Bitly link in every
Bitly group the API token's user can see. A background sync (every 120
minutes by default, plus a **Run Library sync now** button in Admin → App
Settings → Troubleshooting) imports new links and refreshes lifetime click
totals in batches, least recently checked first, so a large account stays
under Bitly's rate limits. Lifetime totals come straight from Bitly, so the
analytics retention cleanup never shortens them.

- **Favorites** — ☆ on any Library row adds it; ★ (or *Remove* on My links)
  takes it off.
- **My links** — your favorites plus every short link you created here.
- **Stale links** — links at least 90 days old with no clicks in the last 90
  days (both limits are App Settings), sortable, with CSV export. Nothing is
  archived automatically. Opening a stale link shows a **Delete link** button
  (any user, after a confirmation box). It asks for a **retired address**,
  prefilled from the `retired_link_url` setting. QRS Helper first points the
  short link there (`PATCH /v4/bitlinks/{id}` with `long_url`), so printed QR
  codes land somewhere useful, then archives it in Bitly (`archived: true`),
  which removes it from the Library. If the redirect fails, nothing changes.
  Redirecting needs a paid Bitly plan with monthly redirects left, and doesn't
  work on auto-branded links or links on a custom domain that was removed.
  Unarchive a link in Bitly to bring it back.

Settings (Admin → App Settings): `library_sync_interval_min`,
`library_stats_batch_size`, `stale_link_min_age_days`, `retired_link_url`,
`stale_link_no_click_days`. Optional `.env` keys:
`BITLY_LIBRARY_GROUP_GUIDS` (limit to some groups) and
`BITLY_REQUEST_INTERVAL_SEC` (pause between Bitly calls, default 1.0).

## Database backups

Admin → Backups backs up the SQLite database on a schedule and rotates old
copies. Backups are gzip-compressed copies made with SQLite's online backup
API (safe while the app is running), checked with `PRAGMA integrity_check`,
and written to `instance/backups/` (or `BACKUP_DIR`).

- **Schedule:** a 5-field cron expression plus a time zone, set on the
  Backups page (default `0 2 * * *`, America/Chicago). The app's own
  scheduler picks up changes within 5 minutes.
- **Rotation:** keeps the newest backup from each of the last 7 days, 4 ISO
  weeks and 6 months (all configurable; set all three to 0 to keep
  everything). Only files named `qrs-helper-*-{scheduled,manual,cli}.sqlite3.gz`
  are ever deleted.
- **On demand:** "Back up now" on the Backups page, or `flask backup-db`.
- **Host cron instead:** turn scheduled backups off on the Backups page and
  use `deploy/backup.cron.example`. `flask backup-db --no-rotate` skips the
  cleanup; `flask rotate-backups` runs only the cleanup.
- **Restore:** stop the app, `gunzip -c instance/backups/FILE.sqlite3.gz > instance/app.db`,
  start it again.

Backups live on the same disk as the app, so copy `instance/backups/` off
the server as well. PostgreSQL installs need `pg_dump` instead; the Backups
page says so.

## Sign in with Microsoft (Entra ID)

Optional OpenID Connect sign-in (authorization code flow with PKCE; the ID
token's signature, issuer, audience, tenant, expiry and nonce are checked).
Turn it on by setting `PUBLIC_BASE_URL`, `ENTRA_TENANT_ID`,
`ENTRA_CLIENT_ID` and `ENTRA_CLIENT_SECRET` in `.env` (see `.env.example`),
registering `PUBLIC_BASE_URL/auth/callback` as a Web redirect URI on a
single-tenant app registration, and setting **Entra link domains** in
Admin → App Settings. Help → Admin has the step-by-step.

- New people get an account with the **Entra default role** (`no_access`
  by default) for an admin to promote; set **Entra auto create** to false
  to admit only accounts an admin added.
- Accounts link by Entra object ID. An existing account set to "Microsoft"
  on the Users page links by sign-in name on first sign-in; one that
  already has access needs its Object ID pasted first.
- The `ADMIN_USERNAME` account never links and always keeps its password.
  **Allow password sign-in** = false turns off every other local password.
- LDAP/AD directory sign-in still works alongside it.

## Updating an existing install

```bash
docker compose exec -T app flask backup-db --no-rotate   # database only
cp -a instance instance.backup-$(date +%Y%m%d)           # database, uploads, certs
git pull
docker compose up --build -d
```

New database tables are created automatically at start-up (`flask init-app`
runs on every start and only adds what is missing; existing data is kept).

### Who made each link

QRS Helper records who made each short link in its own table
(`link_creators`), apart from the history item, so deleting a history item
never loses the name. At start-up it fills that table from the history items
that still exist. To bring back names whose history items were deleted
before this table existed, point it at an older copy of the database, for
example a backup from before the deletions:

```bash
docker compose exec -T app flask import-link-creators instance/backups/<older-backup>.sqlite3.gz
```

It takes a plain SQLite file or a gzipped backup from the Backups page, only
adds missing names and matches users by username. Bitly's own
"created by" is the API token's account, so it is the same for every link
made in QRS Helper.

## External services

- **Bitly** (required) — short links + click analytics. You supply your own token.
- **QRCode Monkey** (optional, default QR method) — QR styling and logo embedding.
  Switch to local generation in Admin → QR Design if you prefer no external calls.
- **Dinopass** (optional) — memorable first-run admin password; falls back to a
  local random password if unreachable.

## Tests

The production image doesn't include the tests or pytest, so run them in a
throwaway container:

```bash
docker compose run --rm --no-deps --entrypoint sh \
  -v "$PWD/tests:/srv/qrs-helper/tests" \
  -v "$PWD/requirements-dev.txt:/srv/qrs-helper/requirements-dev.txt" \
  app -c "pip install -q -r requirements-dev.txt && python -m pytest -q"
```

Tests make no calls to Bitly, QRCode Monkey or Dinopass.

## License

MIT License. See [LICENSE](LICENSE) for details.
