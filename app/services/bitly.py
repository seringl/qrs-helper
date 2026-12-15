"""Bitly v4 API client — DESIGN.md §8.1."""
import os

import requests

BASE = "https://api-ssl.bitly.com/v4"
TIMEOUT = 15


class BitlyError(Exception):
    pass


def _headers():
    token = os.environ.get("BITLY_API_TOKEN")
    if not token:
        raise BitlyError("BITLY_API_TOKEN is not configured in .env")
    return {"Authorization": f"Bearer {token}"}


def shorten(long_url, domain=None, custom_backhalf=None):
    """Create a short link. Returns {'link', 'id', 'raw'}.

    A custom back-half is created in a **single** ``POST /v4/bitlinks`` call
    using the ``keyword`` field, so Bitly does not also create a throwaway
    random bitlink (the old two-call /shorten + /custom_bitlinks flow made two
    links and consumed two from the monthly quota). Without a custom back-half
    we use the simpler ``/shorten`` endpoint.
    """
    payload = {"long_url": long_url}
    if domain:
        payload["domain"] = domain
    # Optional: pin a specific Bitly group. If unset, the token's default
    # group is used (same behaviour as before).
    group = os.environ.get("BITLY_GROUP_GUID")
    if group:
        payload["group_guid"] = group

    if custom_backhalf:
        payload["keyword"] = custom_backhalf
        endpoint = "/bitlinks"
    else:
        endpoint = "/shorten"

    r = requests.post(
        f"{BASE}{endpoint}", json=payload, headers=_headers(), timeout=TIMEOUT
    )
    if r.status_code not in (200, 201):
        if custom_backhalf:
            raise BitlyError(
                f"Bitly rejected the custom back-half '{custom_backhalf}' "
                f"({r.status_code}): {r.text[:300]}"
            )
        raise BitlyError(f"Bitly {endpoint} failed ({r.status_code}): {r.text[:300]}")
    data = r.json()
    return {"link": data["link"], "id": data["id"], "raw": data}


def get_clicks(bitly_id, unit="hour", units=-1):
    """Per-unit click counts for a bitlink. units=-1 → full history."""
    r = requests.get(
        f"{BASE}/bitlinks/{bitly_id}/clicks",
        params={"unit": unit, "units": units},
        headers=_headers(),
        timeout=20,
    )
    if r.status_code == 429:
        raise BitlyError("Bitly rate limit reached (HTTP 429)")
    if r.status_code != 200:
        raise BitlyError(f"Bitly clicks failed ({r.status_code}): {r.text[:300]}")
    return r.json()


def get_metric(bitly_id, metric):
    """metric: countries | cities | referrers | devices."""
    r = requests.get(
        f"{BASE}/bitlinks/{bitly_id}/{metric}", headers=_headers(), timeout=20
    )
    if r.status_code != 200:
        raise BitlyError(f"Bitly {metric} failed ({r.status_code}): {r.text[:300]}")
    return r.json()


# ── Library: read every link the token can see ──────────────────────────────
# Used by services/library_sync.py. Read-only, except redirect_bitlink() and
# archive_bitlink(), which the Library's "Delete" button on a stale link calls.

class BitlyRateLimited(BitlyError):
    """Bitly answered HTTP 429. Callers stop the run and resume next time."""


MAX_PAGES = 1000  # safety stop: 100,000 links per group


def parse_ts(value):
    """Bitly timestamp (e.g. "2026-06-12T00:00:00+0000") → naive UTC datetime."""
    from datetime import datetime, timezone

    if not value:
        return None
    if value.endswith("+0000"):
        value = value[:-5] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _get(path, params=None):
    r = requests.get(f"{BASE}{path}", params=params, headers=_headers(), timeout=20)
    if r.status_code == 429:
        raise BitlyRateLimited("Bitly rate limit reached (HTTP 429)")
    if r.status_code != 200:
        raise BitlyError(f"Bitly GET {path} failed ({r.status_code}): {r.text[:300]}")
    return r.json()


def list_groups():
    """Every group the token can see: [{'guid', 'name', 'is_active', ...}]."""
    return _get("/groups").get("groups", [])


def iter_group_bitlinks(group_guid, page_size=100):
    """Yield every unarchived bitlink in a group, following pagination.

    Bitly paginates with ``search_after`` (newer API) or ``page`` (older);
    both are handled. Only the query parameters of a ``next`` URL are used,
    never its host, so requests always go to api-ssl.bitly.com.
    """
    from urllib.parse import parse_qs, urlparse

    params = {"size": page_size, "archived": "off"}
    for _ in range(MAX_PAGES):
        data = _get(f"/groups/{group_guid}/bitlinks", params)
        links = data.get("links") or []
        yield from links
        if not links:
            return
        pag = data.get("pagination") or {}
        if pag.get("search_after"):
            params = {"size": page_size, "archived": "off",
                      "search_after": pag["search_after"]}
        elif pag.get("next"):
            nxt = {k: v[0] for k, v in parse_qs(urlparse(pag["next"]).query).items()}
            if not nxt or nxt == {k: str(v) for k, v in params.items()}:
                return
            params = nxt
        else:
            return


def get_clicks_summary(bitly_id):
    """Lifetime total clicks for a bitlink."""
    data = _get(f"/bitlinks/{bitly_id}/clicks/summary", {"unit": "day", "units": -1})
    return int(data.get("total_clicks") or 0)


def get_daily_clicks(bitly_id):
    """[(date, clicks)] for every day Bitly reports, oldest first."""
    data = _get(f"/bitlinks/{bitly_id}/clicks", {"unit": "day", "units": -1})
    out = []
    for bucket in data.get("link_clicks", []):
        ts = parse_ts(bucket.get("date"))
        if ts is not None:
            out.append((ts.date(), int(bucket.get("clicks") or 0)))
    out.sort()
    return out


def archive_bitlink(bitly_id):
    """Archive a bitlink in Bitly (PATCH /v4/bitlinks/{id} archived=true).

    Archiving hides the link from Bitly's link list and from the Library, but
    the short link keeps redirecting, so printed QR codes don't break. It can
    be undone in Bitly by unarchiving the link.
    """
    r = requests.patch(
        f"{BASE}/bitlinks/{bitly_id}", json={"archived": True},
        headers=_headers(), timeout=TIMEOUT,
    )
    if r.status_code == 429:
        raise BitlyRateLimited("Bitly rate limit reached; try again in a minute.")
    if r.status_code != 200:
        raise BitlyError(f"Bitly archive failed ({r.status_code}): {r.text[:300]}")
    return r.json()


def redirect_bitlink(bitly_id, long_url):
    """Point a bitlink at a new destination (PATCH /v4/bitlinks/{id} long_url).

    Bitly only allows this on paid plans with redirects left this month, and
    not for auto-branded links or links on a custom domain that was removed.
    Raises BitlyError unless Bitly confirms the new destination.
    """
    r = requests.patch(
        f"{BASE}/bitlinks/{bitly_id}", json={"long_url": long_url},
        headers=_headers(), timeout=TIMEOUT,
    )
    if r.status_code == 429:
        raise BitlyRateLimited("Bitly rate limit reached; try again in a minute.")
    if r.status_code != 200:
        hint = ""
        if r.status_code in (402, 403):
            hint = (" Changing where a link points needs a paid Bitly plan with "
                    "redirects left this month, and a token whose user can edit "
                    "links in that group.")
        raise BitlyError(f"Bitly redirect failed ({r.status_code}): {r.text[:300]}{hint}")
    data = r.json()
    got = (data.get("long_url") or "").rstrip("/")
    if got != long_url.rstrip("/"):
        raise BitlyError(
            "Bitly accepted the request but didn't change the destination "
            f"(it still points to {data.get('long_url') or 'an unknown address'})."
        )
    return data
