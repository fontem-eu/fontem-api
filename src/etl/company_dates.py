"""When a company date is no date.

Registers and the LEI file fill an unknown creation date with 1 January 1900
(11,000 companies in the graph on 2026-12-13, 5,104 of them French, all from
GLEIF) or cut a year short ("0021-03-14"). The oldest real ones are hospitals,
mills and universities of the Middle Ages.
"""
from __future__ import annotations

#: Days typed to fill the field.
FILLER_DAYS = ("1900-01-01", "1901-01-01")
#: No company on record is older.
OLDEST_YEAR = "0700"


def real_creation_date(raw: str | None) -> str | None:
    """``raw`` (an ISO day, with or without a time), or None if it is filler."""
    text = (raw or "").strip()
    return None if not text or text[:10] in FILLER_DAYS or text < OLDEST_YEAR else text
