"""What the nightly search jobs share about the search store: the state
they record in ``search.lex_state``, and copying rows into a table.

Used by src/etl/search_rank.py and src/etl/search_figures.py.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import psycopg


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_state(conn: psycopg.Connection, key: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM search.lex_state WHERE key = %s", (key,))
        row = cur.fetchone()
    return row[0] if row else None


def set_state(conn: psycopg.Connection, key: str, value: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO search.lex_state (key, value, updated_at)
               VALUES (%s, %s::jsonb, now())
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
            (key, json.dumps(value)),
        )


def copy_rows(conn: psycopg.Connection, table: str, columns: list[str],
              rows: list[tuple]) -> None:
    if not rows:
        return
    with conn.cursor() as cur:
        with cur.copy(f"COPY {table} ({', '.join(columns)}) FROM STDIN") as cp:
            for row in rows:
                cp.write_row(row)
