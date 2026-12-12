"""The triggers' queue, in the environment's events database.

One row per trigger and key, kept after it is done: that it was done is what
stops the next event from doing it again, and ``result`` is what the trigger
remembers about the subject.
"""
from __future__ import annotations

import json
import secrets
from typing import Iterable

import psycopg

from src.triggers.model import Done, Failed, Subject, Task

_DDL = """
CREATE TABLE IF NOT EXISTS events.trigger_task (
    trigger    text        NOT NULL,
    key        text        NOT NULL,
    data       jsonb       NOT NULL DEFAULT '{}'::jsonb,
    state      text        NOT NULL DEFAULT 'waiting'
               CHECK (state IN ('waiting', 'done', 'failed')),
    outcome    text,
    result     jsonb,
    version    text,
    attempts   integer     NOT NULL DEFAULT 0,
    next_try   timestamptz NOT NULL DEFAULT now(),
    last_error text,
    queued_at  timestamptz NOT NULL DEFAULT now(),
    done_at    timestamptz,
    PRIMARY KEY (trigger, key)
);
CREATE INDEX IF NOT EXISTS trigger_task_waiting
    ON events.trigger_task (trigger, next_try) WHERE state = 'waiting';
CREATE TABLE IF NOT EXISTS events.trigger_secret (
    trigger text PRIMARY KEY,
    secret  text NOT NULL
);
"""

#: A task that failed this often is left for a person to look at.
MAX_ATTEMPTS = 6

#: Two runs at once would do every task twice. Any number, the same for all.
_LOCK = 74_703_102


class TaskQueue:  # pylint: disable=no-member  # psycopg's connect(), as in registers.common
    """The queue over one connection, committed call by call."""

    def __init__(self, dsn: str) -> None:
        self._conn = psycopg.connect(dsn, autocommit=True)
        self._conn.execute(_DDL)

    def close(self) -> None:
        self._conn.close()

    def only_me(self) -> bool:
        """Whether this is the only run; held until the connection closes."""
        return self._conn.execute("SELECT pg_try_advisory_lock(%s)", (_LOCK,)).fetchone()[0]

    def secret(self, trigger: str) -> str:
        """The trigger's own random text, made on first use and kept. Ids
        made with it change if it is lost, so it is backed up with the rest
        of this database."""
        self._conn.execute("INSERT INTO events.trigger_secret VALUES (%s, %s) "
                           "ON CONFLICT (trigger) DO NOTHING", (trigger, secrets.token_hex(16)))
        return self._conn.execute("SELECT secret FROM events.trigger_secret WHERE trigger = %s",
                                  (trigger,)).fetchone()[0]

    def add(self, trigger: str, subjects: Iterable[Subject]) -> int:
        """Queue the subjects not seen before. Returns how many were new."""
        rows = {s.key: json.dumps(s.data) for s in subjects}
        if not rows:
            return 0
        return self._conn.execute(
            "INSERT INTO events.trigger_task (trigger, key, data) "
            "SELECT %s, k, d::jsonb FROM unnest(%s::text[], %s::text[]) AS t(k, d) "
            "ON CONFLICT (trigger, key) DO NOTHING",
            (trigger, list(rows), list(rows.values()))).rowcount

    def due_again(self, trigger: str, version: str | None = None) -> int:
        """Put tasks already ended back in the queue: those of another
        version, or all of them when no version is given."""
        stale = "" if version is None else " AND version IS DISTINCT FROM %s"
        return self._conn.execute(
            "UPDATE events.trigger_task SET state = 'waiting', attempts = 0, next_try = now() "
            f"WHERE trigger = %s AND state <> 'waiting'{stale}",
            (trigger,) if version is None else (trigger, version)).rowcount

    def waiting(self, trigger: str, limit: int) -> list[Task]:
        """Tasks due now: those never done first, so that a re-run of
        everything does not hold up what is new."""
        return [Task(*row) for row in self._conn.execute(
            "SELECT key, data, result FROM events.trigger_task "
            "WHERE trigger = %s AND state = 'waiting' AND next_try <= now() "
            "ORDER BY (done_at IS NOT NULL), next_try, key LIMIT %s",
            (trigger, limit)).fetchall()]

    def end(self, trigger: str, version: str, ended: Iterable[Done | Failed]) -> None:
        """Mark tasks done, or put failed ones back for later: after 10
        minutes, then 20, 40 ... until ``MAX_ATTEMPTS``."""
        done = [d for d in ended if isinstance(d, Done)]
        failed = [f for f in ended if isinstance(f, Failed)]
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.executemany(
                "UPDATE events.trigger_task SET state = 'done', outcome = %s, result = %s::jsonb, "
                "version = %s, attempts = 0, last_error = NULL, done_at = now() "
                "WHERE trigger = %s AND key = %s",
                [(d.outcome, None if d.result is None else json.dumps(d.result), version,
                  trigger, d.key) for d in done])
            cur.executemany(
                "UPDATE events.trigger_task SET attempts = attempts + 1, last_error = %s, "
                "state = CASE WHEN attempts + 1 >= %s THEN 'failed' ELSE 'waiting' END, "
                "next_try = now() + interval '10 minutes' * power(2, attempts) "
                "WHERE trigger = %s AND key = %s",
                [(f.error[:500], MAX_ATTEMPTS, trigger, f.key) for f in failed])

    def counts(self, trigger: str) -> dict[str, int]:
        """Tasks by state, the done ones by outcome."""
        return dict(self._conn.execute(
            "SELECT CASE state WHEN 'done' THEN outcome ELSE state END, count(*) "
            "FROM events.trigger_task WHERE trigger = %s GROUP BY 1 ORDER BY 1",
            (trigger,)).fetchall())
