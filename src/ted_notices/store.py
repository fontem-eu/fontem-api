"""The ``ted`` schema of the stats store: every TED notice, whole.

The graph holds what the pages show of an award. This schema keeps all a
notice says, for every notice since 2011 and for every kind (planning,
calls, awards, modifications), so a field nobody has asked for yet is a
query and not another pass over the archives (owner, 2026-12-14: "let's
default to loading all the fields that might be potentially remotely
relevant. Otherwise we'll be reprocessing all the time").

Tables:

``ted.notice``  one row per notice, its newest version: ``notice_id`` (the
                id the graph's :Notice has: eForms' UUID, or the publication
                number), ``publication_number`` (without leading zeros),
                ``version``, ``published``, ``dispatched``, ``stage``
                (planning, call, direct_award, award, modification,
                correction, completion, other), ``type`` and ``form`` as
                published, the buyer's ``country``, ``procedure_id``,
                ``refers_to`` (the notices it names: its call, its
                framework, what it changes), ``cpv``, ``language``,
                ``title`` and ``doc``, the notice itself as JSON
                (eforms.document).
``ted.party``   one row per organisation a notice names: what it does there
                (``roles``: buyer, winner, tenderer, subcontractor, review,
                ...), ``name``, ``name_clean`` (as the graph compares
                names), ``name_record_id`` (the id of the company record a
                supplier without a number gets), ``country``, ``number``,
                ``town``, ``postcode``, ``nuts``, ``street``, ``website``,
                ``email_domain``, ``size``, ``listed``, ``natural_person``
                and its beneficial owners' nationalities
                (``owner_countries``).
``ted.source``  what was read: a month's package, or ``daily``.

The Data Studio's reader role has no grant here: ``number`` and ``doc`` can
hold a sole trader's tax number.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Iterable

import psycopg

from src.ted_notices.rows import NOTICE_COLUMNS, PARTY_COLUMNS, Rows

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS ted;
CREATE TABLE IF NOT EXISTS ted.notice (
    notice_id          text PRIMARY KEY,
    publication_number text,
    version            integer NOT NULL,
    published          date,
    dispatched         date,
    stage              text NOT NULL,
    type               text,
    form               text,
    country            text,
    procedure_id       text,
    refers_to          text[],
    cpv                text,
    language           text,
    title              text,
    doc                jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS notice_publication_idx ON ted.notice (publication_number);
CREATE INDEX IF NOT EXISTS notice_procedure_idx ON ted.notice (procedure_id);
CREATE INDEX IF NOT EXISTS notice_published_idx ON ted.notice (published, stage);
CREATE INDEX IF NOT EXISTS notice_refers_idx ON ted.notice USING gin (refers_to);
CREATE TABLE IF NOT EXISTS ted.party (
    notice_id       text NOT NULL REFERENCES ted.notice ON DELETE CASCADE,
    ref             text NOT NULL,
    roles           text[] NOT NULL,
    name            text,
    name_clean      text,
    name_record_id  uuid,
    country         text,
    number          text,
    number_scheme   text,
    town            text,
    postcode        text,
    nuts            text,
    street          text,
    website         text,
    email_domain    text,
    size            text,
    listed          boolean,
    natural_person  boolean,
    owner_countries text[],
    PRIMARY KEY (notice_id, ref)
);
CREATE INDEX IF NOT EXISTS party_name_idx ON ted.party (name_clean, country);
CREATE INDEX IF NOT EXISTS party_number_idx ON ted.party (number) WHERE number IS NOT NULL;
CREATE TABLE IF NOT EXISTS ted.source (
    name       text PRIMARY KEY,
    parser     text NOT NULL,
    notices    integer NOT NULL,
    unreadable integer NOT NULL,
    read_until timestamptz,
    loaded_at  timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE ted.notice IS
    'Every TED notice since 2011, newest version, whole as JSON (doc). Publications Office of the EU.';
COMMENT ON TABLE ted.party IS
    'Every organisation a TED notice names, with its address and what it does in the notice.';
"""
#: Set apart from the schema: a server built without lz4 keeps its default.
COMPRESSION_SQL = "ALTER TABLE ted.notice ALTER COLUMN doc SET COMPRESSION lz4"

_STAGING_SQL = """
CREATE TEMP TABLE IF NOT EXISTS new_notice (LIKE ted.notice) ON COMMIT DELETE ROWS;
CREATE TEMP TABLE IF NOT EXISTS new_party (LIKE ted.party) ON COMMIT DELETE ROWS;
CREATE TEMP TABLE IF NOT EXISTS taken (notice_id text) ON COMMIT DELETE ROWS;
"""
_COLUMNS = ", ".join(NOTICE_COLUMNS)
_MERGE_SQL = f"""
WITH written AS (
    INSERT INTO ted.notice ({_COLUMNS}) SELECT {_COLUMNS} FROM new_notice ORDER BY notice_id
    ON CONFLICT (notice_id) DO UPDATE SET
        {", ".join(f"{c} = excluded.{c}" for c in NOTICE_COLUMNS[1:])}
        WHERE excluded.version >= ted.notice.version
    RETURNING notice_id)
INSERT INTO taken SELECT notice_id FROM written
"""
_PARTIES_SQL = f"""
INSERT INTO ted.party ({", ".join(PARTY_COLUMNS)})
SELECT {", ".join("p." + c for c in PARTY_COLUMNS)} FROM new_party p JOIN taken USING (notice_id)
"""


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create the schema and its tables (idempotent)."""
    with conn.transaction():
        conn.execute(SCHEMA_SQL)
    try:
        with conn.transaction():
            conn.execute(COMPRESSION_SQL)
    except psycopg.errors.FeatureNotSupported:
        pass


def newest(batch: Iterable[Rows]) -> list[Rows]:
    """One entry per notice: its newest version, the later of equals."""
    kept: dict[str, Rows] = {}
    for rows in batch:
        held = kept.get(rows.key)
        if held is None or rows.version >= held.version:
            kept[rows.key] = rows
    return list(kept.values())


def write(conn: psycopg.Connection, batch: Iterable[Rows]) -> Counter:
    """Write a batch in one transaction. A notice held in a newer version
    stays as it is; otherwise its row and all its organisations are replaced."""
    batch = newest(batch)
    with conn.transaction():
        conn.execute(_STAGING_SQL)
        cur = conn.cursor()
        with cur.copy(f"COPY new_notice ({_COLUMNS}) FROM STDIN") as copy:
            for rows in batch:
                copy.write_row(rows.notice)
        with cur.copy(f"COPY new_party ({', '.join(PARTY_COLUMNS)}) FROM STDIN") as copy:
            for rows in batch:
                for party in rows.parties:
                    copy.write_row(party)
        conn.execute(_MERGE_SQL)
        conn.execute("DELETE FROM ted.party p USING taken t WHERE p.notice_id = t.notice_id")
        parties = conn.execute(_PARTIES_SQL).rowcount
        written = conn.execute("SELECT count(*) FROM taken").fetchone()[0]
    return Counter(notices=written, older=len(batch) - written, parties=parties)


def loaded(conn: psycopg.Connection, parser: str) -> dict[str, datetime | None]:
    """The sources read with this parser, and up to when."""
    return dict(conn.execute(
        "SELECT name, read_until FROM ted.source WHERE parser = %s", (parser,)).fetchall())


def record(  # pylint: disable=too-many-arguments
    conn: psycopg.Connection, name: str, parser: str, *, notices: int, unreadable: int,
    read_until: datetime | None = None,
) -> None:
    """Note a source as read."""
    conn.execute(
        "INSERT INTO ted.source (name, parser, notices, unreadable, read_until) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (name) DO UPDATE SET parser = excluded.parser, "
        "notices = excluded.notices, unreadable = excluded.unreadable, "
        "read_until = excluded.read_until, loaded_at = now()",
        (name, parser, notices, unreadable, read_until))
