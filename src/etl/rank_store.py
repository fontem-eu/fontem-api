"""What the nightly rank job's steps share about their tables in Postgres:
making them, the state each step records, and copying rows in.

The tables are the job's own (schema ``search``, from when the search read
them too): ``entity_rank`` is rebuilt every run, ``entity_figures``,
``country_contracts`` and ``sitemap_entry`` are what it leaves for the API.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import psycopg

#: Made by the job, each only where it is missing: CREATE … IF NOT EXISTS
#: takes its lock either way, and cancelled autovacuums for it (api #759).
_TABLES = {
    "job_state": """CREATE TABLE search.job_state (
        key        text        PRIMARY KEY,
        value      jsonb       NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now())""",
    # What a company's or a public body's result card says in figures. Absent
    # where an entity has no contracts.
    "entity_figures": """CREATE TABLE search.entity_figures (
        entity_type text             NOT NULL,
        entity_id   text             NOT NULL,
        contracts   integer          NOT NULL,
        value_eur   double precision NOT NULL,
        PRIMARY KEY (entity_type, entity_id))""",
}


def ensure_tables(conn: psycopg.Connection) -> None:
    """Create what is missing."""
    if not conn.execute("SELECT to_regnamespace('search') IS NOT NULL").fetchone()[0]:
        conn.execute("CREATE SCHEMA search")
    for name, ddl in _TABLES.items():
        there = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"search.{name}",))
        if not there.fetchone()[0]:
            conn.execute(ddl)
    conn.commit()


def now_iso() -> str:
    """The time, as the states record it."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def set_state(conn: psycopg.Connection, key: str, value: dict) -> None:
    """Record what a step did, with the rows it wrote: not committed here."""
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO search.job_state (key, value, updated_at)
               VALUES (%s, %s::jsonb, now())
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
            (key, json.dumps(value)),
        )


def copy_rows(conn: psycopg.Connection, table: str, columns: list[str],
              rows: list[tuple]) -> None:
    """COPY ``rows`` into ``table``."""
    if not rows:
        return
    with conn.cursor() as cur:
        with cur.copy(f"COPY {table} ({', '.join(columns)}) FROM STDIN") as cp:
            for row in rows:
                cp.write_row(row)
