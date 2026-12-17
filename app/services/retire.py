"""Retire a short link and archive it in Bitly.

Used by Delete on a stale Library link and by Delete on history items when
"also retire the short link" is ticked.

1. Point the short link at the retired address, so printed QR codes land
   somewhere useful instead of the old page.
2. Archive it in Bitly, which takes it out of the Library.

If step 1 fails nothing changes. If step 2 fails the link keeps its new
destination and stays in the Library, so it can be tried again.
"""
from datetime import datetime, timezone

from flask import current_app

from .. import db
from ..models import BitlyLink
from . import bitly


class RetireError(Exception):
    """The link wasn't (fully) retired; the message says what happened."""


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def retire_and_archive(bitly_id, retired_url, user_id, current_long_url=None):
    """Redirect bitly_id to retired_url, then archive it. Raises RetireError.

    Updates the Library row (bitly_links) when there is one. current_long_url
    is the destination to compare against when the Library hasn't synced
    the link yet.
    """
    link = BitlyLink.query.filter_by(bitly_id=bitly_id).first()
    shown = link.display_link if link else bitly_id
    original = link.long_url if link else current_long_url
    if (original or "").rstrip("/") != retired_url.rstrip("/"):
        try:
            bitly.redirect_bitlink(bitly_id, retired_url)
        except bitly.BitlyError as exc:
            current_app.logger.warning("Retire of %s failed: %s", bitly_id, exc)
            raise RetireError(f"Bitly didn't redirect {shown}, so nothing changed and it "
                              f"wasn't archived. {exc}") from exc
        if link is not None:
            link.retired_from_url = original
            link.long_url = retired_url
            db.session.commit()

    try:
        bitly.archive_bitlink(bitly_id)
    except bitly.BitlyError as exc:
        current_app.logger.warning("Archive of %s failed: %s", bitly_id, exc)
        raise RetireError(f"{shown} now points to {retired_url}, but Bitly didn't archive "
                          f"it, so it's still in the Library. Try Delete again. {exc}") from exc
    if link is not None:
        link.is_active = False
        link.removed_at = _now()
        link.removed_by_id = user_id
        db.session.commit()
    current_app.logger.info("%s retired to %s and archived by user %s",
                            bitly_id, retired_url, user_id)
    return shown
