"""What TED notices say of each company record: its notice profile.

The graph's TED loader kept a supplier's name and number and dropped its
address. A supplier that gives no number in its notices became a record of
its name, and 169,100 of those were linked to a registered company by the
name alone (2026-12-14). Its places tell a namesake from the firm, so the
consolidator keeps a name link where the places agree and sends it to review
where they are far apart.

The graph's :Notice names the records its winners were put on (winner_ids
and winner_names, parallel arrays); ted.party has what the notice says of
each organisation. Joined on the notice and the name, a winner gets its
record (ted.party_record), and a record's profile is what all its notices
say: every postcode, town and NUTS region (a firm's branches give their
own, so a record has places, not one place), its websites and e-mail
domains, the size and listing the latest notice states, whether a notice
says it is a natural person, its owners' nationalities.

ted.record_profile keeps what was emitted, so only a changed profile goes
out again. Neither table is granted to the Data Studio's reader (src/
ted_notices/store.py).
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Iterator
from urllib.parse import urlsplit

import psycopg

from src.ted_notices.rows import clean_name

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ted.party_record (
    notice_id text NOT NULL,
    ref       text NOT NULL,
    gmr_id    uuid NOT NULL,
    PRIMARY KEY (notice_id, ref)
);
CREATE INDEX IF NOT EXISTS party_record_gmr_idx ON ted.party_record (gmr_id);
CREATE TABLE IF NOT EXISTS ted.record_profile (
    gmr_id     uuid PRIMARY KEY,
    profile    jsonb NOT NULL,
    emitted_at timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE ted.party_record IS
    'The graph company record each winner of a TED notice was put on.';
"""

#: The stages whose notices the graph holds with their winners.
LINKED_STAGES = ("award", "direct_award", "modification", "completion")

#: The longest lists a profile keeps (event-schemas 0.42.0).
MAX_PLACES = 50
MAX_DOMAINS = 20

#: The graph's winners of each notice.
WINNERS_CYPHER = """
UNWIND $ids AS id
MATCH (n:Notice {ted_notice_id: id})
WHERE n.winner_ids IS NOT NULL
RETURN id, n.winner_ids AS ids, n.winner_names AS names
"""

#: Which of these records the graph holds.
HELD_CYPHER = """
UNWIND $ids AS id
MATCH (c:Company {gmr_id: id})
RETURN id
"""

_PROFILE_ROWS_SQL = """
SELECT r.gmr_id::text, p.postcode, p.town, p.nuts, p.website, p.email_domain, p.size,
       p.listed, p.natural_person, p.owner_countries, n.published
FROM ted.party_record r
JOIN ted.party p USING (notice_id, ref)
JOIN ted.notice n USING (notice_id)
WHERE r.gmr_id = ANY(%s::uuid[])
"""

_POSTCODE_PREFIX = re.compile(r"^[A-Z]{1,2} ?- ?(?=\d)")
_NUTS = re.compile(r"^[A-Z]{2}[0-9A-Z]{0,3}$")
_COUNTRY = re.compile(r"^[A-Z]{3}$")


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create the two tables (idempotent); the ``ted`` schema must exist."""
    with conn.transaction():
        conn.execute(SCHEMA_SQL)


def notice_ids(conn: psycopg.Connection, *, since: date | None, after: str = "",
               limit: int = 5000) -> list[str]:
    """The next page of notices with winners, in id order: published on or
    after ``since``, or all of them."""
    sql = ("SELECT notice_id FROM ted.notice WHERE stage = ANY(%s) AND notice_id > %s"
           + (" AND published >= %s" if since else "") + " ORDER BY notice_id LIMIT %s")
    params: tuple = (list(LINKED_STAGES), after, *((since,) if since else ()), limit)
    return [r[0] for r in conn.execute(sql, params)]


def parties(conn: psycopg.Connection, ids: list[str]) -> dict[str, list[tuple]]:
    """{notice id: [(ref, name, roles)]}."""
    out: dict[str, list[tuple]] = {}
    for notice_id, ref, name, roles in conn.execute(
            "SELECT notice_id, ref, name, roles FROM ted.party WHERE notice_id = ANY(%s)", (ids,)):
        out.setdefault(notice_id, []).append((ref, name, roles))
    return out


def link(held: list[tuple], winners: list[tuple[str, str]]) -> tuple[list[tuple[str, str]], int]:
    """([(ref, record)], winners left unmatched) for one notice.

    ``held`` is the notice's organisations, (ref, name, roles); ``winners``
    the graph's (record, name). A winner is its organisations of the very
    name, else of the same name as the graph compares names; a notice with
    one winner on each side pairs them whatever the spelling. The winners
    are looked for among the organisations that won, then among all."""
    won = [p for p in held if "winner" in (p[2] or ())] or held
    out: dict[str, str] = {}
    unmatched = 0
    for record, name in winners:
        refs = [p[0] for p in won if p[1] == name] or [
            p[0] for p in won if clean_name(p[1]) and clean_name(p[1]) == clean_name(name)]
        if not refs and len(winners) == 1 and len(won) == 1:
            refs = [won[0][0]]
        if not refs:
            unmatched += 1
        for ref in refs:
            out.setdefault(ref, record)
    return sorted(out.items()), unmatched


def write_links(conn: psycopg.Connection, ids: list[str],
                links: list[tuple[str, str, str]]) -> None:
    """Replace the links of these notices with (notice, ref, record)."""
    with conn.transaction():
        conn.execute("DELETE FROM ted.party_record WHERE notice_id = ANY(%s)", (ids,))
        copy_sql = "COPY ted.party_record (notice_id, ref, gmr_id) FROM STDIN"
        with conn.cursor().copy(copy_sql) as copy:
            for row in links:
                copy.write_row(row)


def _postcode(value: str | None) -> str | None:
    text = " ".join((value or "").upper().split())
    text = _POSTCODE_PREFIX.sub("", text)
    return text if re.search(r"[1-9]", text) else None


def _town(value: str | None) -> str | None:
    return " ".join((value or "").split()) or None


def _host(value: str | None) -> str | None:
    text = (value or "").strip().lower()
    if not text:
        return None
    try:
        host = urlsplit(text if "//" in text else "//" + text).hostname or ""
    except ValueError:
        return None
    host = host.removeprefix("www.")
    return host if "." in host else None


def _domain(value: str | None) -> str | None:
    text = (value or "").strip().lower()
    return text if "." in text and "@" not in text else None


@dataclass
class _Tally:
    """Values, counted, with the latest notice that gave each."""

    counts: Counter = field(default_factory=Counter)
    latest: dict = field(default_factory=dict)
    shown: dict = field(default_factory=dict)

    def add(self, value: str | None, when: date | None, key: str | None = None) -> None:
        """Count a value; values of one ``key`` are one, shown as most often given."""
        if not value:
            return
        key = key or value
        self.counts[key] += 1
        self.latest[key] = max(self.latest.get(key) or date.min, when or date.min)
        self.shown.setdefault(key, Counter())[value] += 1

    def top(self, most: int) -> list[str] | None:
        """The values, most often given first, then the latest."""
        keys = sorted(self.counts, key=lambda k: (-self.counts[k], -self.latest[k].toordinal(), k))
        return [self.shown[k].most_common(1)[0][0] for k in keys[:most]] or None


def _latest(rows: list[dict], key: str) -> Any:
    stated = [r for r in rows if r[key] is not None]
    return max(stated, key=lambda r: r["published"] or date.min)[key] if stated else None


def _tallies(rows: list[dict]) -> dict[str, _Tally]:
    """The lists of a profile, counted over the rows."""
    tallies = {k: _Tally() for k in ("postcodes", "towns", "nuts", "websites", "domains", "owners")}
    for r in rows:
        when = r["published"]
        tallies["postcodes"].add(_postcode(r["postcode"]), when)
        town = _town(r["town"])
        tallies["towns"].add(town, when, key=town.casefold() if town else None)
        nuts = (r["nuts"] or "").strip().upper()
        tallies["nuts"].add(nuts if _NUTS.match(nuts) else None, when)
        tallies["websites"].add(_host(r["website"]), when)
        tallies["domains"].add(_domain(r["email_domain"]), when)
        for country in r["owner_countries"] or ():
            tallies["owners"].add(country if _COUNTRY.match(country or "") else None, when)
    return tallies


def _natural_person(rows: list[dict]) -> bool | None:
    """True once a notice says so; False when notices say only that it is not."""
    said = {r["natural_person"] for r in rows} - {None}
    if True in said:
        return True
    return False if said else None


def profile(rows: Iterable[dict]) -> dict[str, Any]:
    """A record's profile from its parties' rows (postcode, town, nuts,
    website, email_domain, size, listed, natural_person, owner_countries,
    published). A natural person's websites and e-mail domains are left
    out: they can name the person."""
    rows = list(rows)
    tallies = _tallies(rows)
    person = _natural_person(rows)
    return {
        "notice_postal_codes": tallies["postcodes"].top(MAX_PLACES),
        "notice_cities": tallies["towns"].top(MAX_PLACES),
        "notice_nuts": tallies["nuts"].top(MAX_PLACES),
        "notice_websites": None if person else tallies["websites"].top(MAX_DOMAINS),
        "notice_email_domains": None if person else tallies["domains"].top(MAX_DOMAINS),
        "notice_size": _latest(rows, "size"),
        "notice_listed": _latest(rows, "listed"),
        "notice_natural_person": person,
        "notice_owner_countries": tallies["owners"].top(MAX_PLACES),
    }


_ROW_KEYS = ("gmr_id", "postcode", "town", "nuts", "website", "email_domain", "size", "listed",
             "natural_person", "owner_countries", "published")


def changed(conn: psycopg.Connection, records: list[str]) -> list[tuple[str, dict]]:
    """[(record, profile)] for the records whose profile is not the one emitted."""
    rows: dict[str, list[dict]] = {}
    for row in conn.execute(_PROFILE_ROWS_SQL, (records,)):
        item = dict(zip(_ROW_KEYS, row))
        rows.setdefault(item["gmr_id"], []).append(item)
    emitted = dict(conn.execute(
        "SELECT gmr_id::text, profile FROM ted.record_profile WHERE gmr_id = ANY(%s::uuid[])",
        (records,)).fetchall())
    out = []
    for record in records:
        now = profile(rows.get(record, ()))
        if emitted.get(record) != now and (record in emitted or any(now.values())):
            out.append((record, now))
    return out


def record_emitted(conn: psycopg.Connection, emitted: list[tuple[str, dict]]) -> None:
    """Note profiles as emitted."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO ted.record_profile (gmr_id, profile) VALUES (%s, %s) "
                "ON CONFLICT (gmr_id) DO UPDATE SET profile = excluded.profile, emitted_at = now()",
                [(record, json.dumps(p)) for record, p in emitted])


def all_records(conn: psycopg.Connection, page: int = 1000) -> Iterator[list[str]]:
    """Every linked record, a page at a time."""
    after = "00000000-0000-0000-0000-000000000000"
    while True:
        ids = [r[0] for r in conn.execute(
            "SELECT DISTINCT gmr_id::text FROM ted.party_record WHERE gmr_id > %s::uuid "
            "ORDER BY 1 LIMIT %s", (after, page))]
        if not ids:
            return
        yield ids
        after = ids[-1]
