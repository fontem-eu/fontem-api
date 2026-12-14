"""What is loaded: one row per sitting in events.parliament_sitting, the
same precedent as events.petition_supporters."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import psycopg

_DDL = """
CREATE TABLE IF NOT EXISTS events.parliament_sitting (
    sitting_date        date        PRIMARY KEY,
    report_published_at timestamptz,
    first_text_at       timestamptz,
    loaded_at           timestamptz,
    content_sha256      text,
    artifact            text,
    speeches            integer,
    votes               integer,
    broken              integer     NOT NULL DEFAULT 0,
    procedure_ids       text[]      NOT NULL DEFAULT '{}'
);
ALTER TABLE events.parliament_sitting ADD COLUMN IF NOT EXISTS broken integer NOT NULL DEFAULT 0
"""


@dataclass
class Loaded:
    """One sitting as it was last loaded."""
    sitting_date: dt.date
    loaded_at: dt.datetime | None
    content_sha256: str | None
    broken: int = 0


class SittingStore:
    """Reads and writes events.parliament_sitting."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn.replace("postgresql+asyncpg://", "postgresql://")
        with self._connect() as conn:
            conn.execute(_DDL)

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self._dsn)

    def loaded(self) -> dict[dt.date, Loaded]:
        """Every sitting whose text has been loaded."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT sitting_date, loaded_at, content_sha256, broken "
                "FROM events.parliament_sitting WHERE loaded_at IS NOT NULL").fetchall()
        return {row[0]: Loaded(*row) for row in rows}

    def artifacts(self) -> dict[dt.date, str]:
        """Where each loaded sitting is kept."""
        with self._connect() as conn:
            return dict(conn.execute(
                "SELECT sitting_date, artifact FROM events.parliament_sitting "
                "WHERE loaded_at IS NOT NULL AND artifact IS NOT NULL").fetchall())

    def report_published(self, published: dict[dt.date, dt.datetime]) -> None:
        """Keep the first time the website was seen to have each report:
        against first_text_at it says how far behind the API runs."""
        with self._connect() as conn, conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO events.parliament_sitting (sitting_date, report_published_at) "
                "VALUES (%s, %s) ON CONFLICT (sitting_date) DO UPDATE SET report_published_at = "
                "coalesce(parliament_sitting.report_published_at, excluded.report_published_at)",
                sorted(published.items()))

    def save(  # pylint: disable=too-many-arguments
        self, day: dt.date, *, loaded_at: dt.datetime, sha256: str, artifact: str | None,
        speeches: int, votes: int, broken: int, procedure_ids: list[str],
    ) -> None:
        """Record a sitting as loaded."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO events.parliament_sitting (sitting_date, first_text_at, loaded_at, "
                "content_sha256, artifact, speeches, votes, broken, procedure_ids) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (sitting_date) DO UPDATE SET "
                "first_text_at = "
                "coalesce(parliament_sitting.first_text_at, excluded.first_text_at), "
                "loaded_at = excluded.loaded_at, content_sha256 = excluded.content_sha256, "
                "artifact = coalesce(excluded.artifact, parliament_sitting.artifact), "
                "speeches = excluded.speeches, votes = excluded.votes, broken = excluded.broken, "
                "procedure_ids = excluded.procedure_ids",
                (day, loaded_at, loaded_at, sha256, artifact, speeches, votes, broken,
                 procedure_ids))

    def procedure_ids(self, since: dt.date) -> set[str]:
        """Procedures debated or voted on since a date."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT unnest(procedure_ids) FROM events.parliament_sitting "
                "WHERE sitting_date >= %s", (since,)).fetchall()
        return {row[0] for row in rows}
