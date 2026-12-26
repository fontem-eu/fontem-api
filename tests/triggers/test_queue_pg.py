"""The triggers' queue and watcher on a real Postgres.

Runs only with SEARCH_PG_TEST_DSN pointing at a disposable database, as
tests/test_search_lex_pg.py does (it drops the ``events`` schema).
"""
# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access
from __future__ import annotations

import os

import psycopg
import pytest
from psycopg.rows import dict_row

from src.data_quality.assertions.catalog import by_id
from src.triggers.model import Done, Failed, Subject
from src.triggers.queue import MAX_ATTEMPTS, TaskQueue
from src.triggers.watcher import Watcher
from tests.triggers.test_triggers import Numbered

DSN = os.environ.get("SEARCH_PG_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="SEARCH_PG_TEST_DSN not set")

_LOG = """
DROP SCHEMA IF EXISTS events CASCADE; CREATE SCHEMA events;
CREATE TABLE events.entity_events (
  seq bigserial PRIMARY KEY, ts timestamptz NOT NULL DEFAULT now(), event_type text NOT NULL,
  schema_version int NOT NULL DEFAULT 1, iri text NOT NULL DEFAULT 'x', domain text NOT NULL DEFAULT 'company',
  op text NOT NULL DEFAULT 'upsert', payload jsonb, batch_id uuid, producer text NOT NULL);
CREATE TABLE events.consumer_offsets (
  consumer_name text PRIMARY KEY, last_seq bigint NOT NULL, updated_at timestamptz NOT NULL DEFAULT now());
"""


@pytest.fixture
def db():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(_LOG)
        yield conn


@pytest.fixture
def queue(db):  # pylint: disable=unused-argument
    made = TaskQueue(DSN)
    yield made
    made.close()


def _subjects(*keys):
    return [Subject(k, {"gmr_id": f"g{k}"}) for k in keys]


def test_a_subject_is_queued_once_and_stays_done(queue):
    assert queue.add("t", _subjects("1", "2", "1")) == 2
    assert [t.key for t in queue.waiting("t", 10)] == ["1", "2"]
    queue.end("t", "v1", [Done("1", "loaded", {"edges": ["e"]}), Done("2", "absent")])
    assert queue.waiting("t", 10) == []
    assert queue.add("t", _subjects("1", "2")) == 0
    assert queue.counts("t") == {"absent": 1, "loaded": 1}


def test_a_new_version_runs_what_is_stale_after_what_is_new(queue):
    queue.add("t", _subjects("1", "2"))
    queue.end("t", "v1", [Done("1", "loaded", {"n": 1}), Done("2", "loaded")])
    assert queue.due_again("t", "v1") == 0
    assert queue.due_again("t", "v2") == 2
    queue.add("t", _subjects("3"))
    tasks = queue.waiting("t", 10)
    assert [t.key for t in tasks] == ["3", "1", "2"]
    assert tasks[1].result == {"n": 1}  # what the last run left


def test_a_failing_task_backs_off_and_is_given_up(db, queue):
    queue.add("t", _subjects("1"))
    for _ in range(MAX_ATTEMPTS):
        assert db.execute("SELECT state FROM events.trigger_task").fetchone()[0] == "waiting"
        queue.end("t", "v1", [Failed("1", "unreadable")])
        assert queue.waiting("t", 10) == []  # later, not now
    assert queue.counts("t") == {"failed": 1}
    assert queue.due_again("t") == 1


def test_two_runs_at_once_are_one(queue):
    other = TaskQueue(DSN)
    assert queue.only_me()
    assert not other.only_me()
    other.close()


def test_the_watcher_starts_at_the_head_and_reads_behind_the_graph(db, queue):
    def company(number, producer="load_ted_contracts"):
        db.execute("INSERT INTO events.entity_events (event_type, payload, producer) VALUES "
                   "('UpsertCompany', jsonb_build_object('gmr_id', 'g', 'number', %s::text), %s)",
                   (number, producer))

    def graph_holds(seq):
        db.execute("INSERT INTO events.consumer_offsets VALUES ('neo4j_sink', %s, now()) "
                   "ON CONFLICT (consumer_name) DO UPDATE SET last_seq = EXCLUDED.last_seq", (seq,))

    company("old")
    graph_holds(1)
    Watcher(DSN, [Numbered()], queue).catch_up(until=1e12)
    company("new")
    company("own", producer="numbered_loader")
    company("not in the graph yet")
    graph_holds(3)
    watcher = Watcher(DSN, [Numbered()], queue)
    assert watcher.catch_up(until=1e12) == 0
    assert [t.key for t in queue.waiting("numbered", 10)] == ["new"]
    # A seq that was rolled back does not stop the next run for good.
    db.execute("SELECT nextval('events.entity_events_seq_seq')")
    company("after a gap")
    graph_holds(6)
    late = Watcher(DSN, [Numbered()], queue)
    late.config.gap_min_wait_seconds = 0.1
    assert late.catch_up(until=1e12) == 0
    assert "after a gap" in [t.key for t in queue.waiting("numbered", 10)]


def test_the_secret_is_made_once_and_is_the_triggers_own(queue):
    assert queue.secret("t") == queue.secret("t") != queue.secret("other")
    assert len(queue.secret("t")) == 32


def test_the_queues_checks_read_it_and_pass_where_there_is_none(db):
    def verdict(name):
        check = by_id()[name]
        with db.cursor(row_factory=dict_row) as cur:
            return check.evaluate(cur.execute(check.query).fetchone())

    names = ("pipeline.trigger_tasks_given_up", "pipeline.trigger_tasks_waiting",
             "pipeline.inpi_companies_found")
    assert all(verdict(n)[0] for n in names)  # before the first run of etl-triggers
    made = TaskQueue(DSN)
    made.add("inpi-rne", _subjects("1", "2", "3"))
    made.end("inpi-rne", "v1", [Done("1", "absent"), Done("2", "loaded")])
    assert all(verdict(n)[0] for n in names[:2])
    assert verdict(names[2]) == (False, "per thousand absent=500 (limit 150)")
    db.execute("UPDATE events.trigger_task SET queued_at = now() - interval '3 days', "
               "state = CASE key WHEN '2' THEN 'failed' ELSE state END")
    assert [verdict(n)[0] for n in names] == [False, False, False]
    made.close()
