"""Reads the event log and queues the subjects the triggers name in it."""
from __future__ import annotations

import logging
import time
from typing import Sequence

import psycopg
from fontem_events.consumer import ConsumerConfig, EventConsumer

from src.triggers.model import Trigger
from src.triggers.queue import TaskQueue

logger = logging.getLogger(__name__)

CONSUMER = "entity_triggers"


class Watcher(EventConsumer):
    """One offset for all triggers. Behind the Neo4j sink, so that an entity
    is in the graph by the time a trigger asks about it."""

    def __init__(self, dsn: str, triggers: Sequence[Trigger], queue: TaskQueue) -> None:
        super().__init__(ConsumerConfig(name=CONSUMER, dsn=dsn, batch_size=5000,
                                        upstream_consumer="neo4j_sink", metrics_port=None))
        self._triggers, self._queue = triggers, queue
        self.queued: dict[str, int] = {t.name: 0 for t in triggers}

    def handle(self, batch) -> None:
        for trigger in self._triggers:
            passed = trigger.ignores | {trigger.producer}
            found = (trigger.subject(ev.payload or {}) for ev in batch
                     if ev.event_type in trigger.events and ev.producer not in passed)
            self.queued[trigger.name] += self._queue.add(
                trigger.name, [s for s in found if s is not None])

    def is_retryable(self, exc: Exception) -> bool:
        """Postgres gone: the same events will queue later, so hold the offset."""
        return isinstance(exc, psycopg.OperationalError)

    # no-member: pylint loses psycopg's Connection on its way through the base.
    # pylint: disable=no-member
    def _scalar(self, query: str, params: tuple = ()) -> int:
        with self._connect().transaction():
            return int(self._connect().execute(query, params).fetchone()[0] or 0)

    def start_at_head(self) -> None:
        """With no offset yet: begin with what arrives from now on. What is
        already there is ``--seed``'s."""
        with self._connect().transaction():
            self._connect().execute(
                "INSERT INTO events.consumer_offsets (consumer_name, last_seq, updated_at) "
                "SELECT %s, coalesce(max(seq), 0), now() FROM events.entity_events "
                "ON CONFLICT (consumer_name) DO NOTHING", (CONSUMER,))

    def catch_up(self, until: float) -> int:
        """Read up to where the graph was when this began, or until the
        monotonic time ``until``. Returns how many events are left.

        A batch can come back empty short of that point: a missing seq is
        waited on for some seconds, in this process's memory, until it is
        known to have been rolled back. Leaving at the first empty batch
        would begin that wait anew on every run and never get past it."""
        self.start_at_head()
        goal = self._scalar("SELECT last_seq FROM events.consumer_offsets "
                            "WHERE consumer_name = 'neo4j_sink'")
        while True:
            at = self._scalar("SELECT last_seq FROM events.consumer_offsets "
                              "WHERE consumer_name = %s", (CONSUMER,))
            if at >= goal or time.monotonic() >= until:
                return max(0, goal - at)
            if not self.run_once():
                time.sleep(2)
