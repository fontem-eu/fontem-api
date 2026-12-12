"""Watch the event log, then run what the triggers have waiting.

Usage:
    python -m src.triggers                       # every few minutes
    python -m src.triggers --seed inpi-rne       # queue what the graph holds, then run
    python -m src.triggers --again inpi-rne      # queue everything once more, then run
    python -m src.triggers --only inpi-rne --dry-run
"""
from __future__ import annotations

import argparse
import itertools
import logging
import os
import sys
import time
import uuid
from collections import Counter

from src.triggers.model import Done, Step, Trigger
from src.triggers.queue import TaskQueue
from src.triggers.registry import TRIGGERS
from src.triggers.watcher import Watcher

logger = logging.getLogger(__name__)

#: Read by the run wrapper into events.etl_run.
LAST_SUMMARY = ""

#: How many tasks one run takes. A trigger that reads a large file orders a
#: big batch by where its records lie, and reads each part once.
BATCH = 400_000


def send(event_log, producer: str, step: Step) -> None:
    """The step's events, in one transaction."""
    if step.events:
        with event_log.batch(uuid.uuid4(), producer=producer) as emit:
            for event_type, iri, domain, payload in step.events:
                emit.upsert(event_type, iri=iri, domain=domain, payload=payload)


def run_trigger(trigger: Trigger, queue: TaskQueue, event_log, until: float,
                limit: int = BATCH) -> Counter:
    """Run what the trigger has waiting, until done or out of time. With no
    event log nothing is sent and nothing marked."""
    version, counts = trigger.version(), Counter()
    if event_log is not None and (stale := queue.due_again(trigger.name, version)):
        logger.info("%s: %d tasks are due again, the version is now %s",
                    trigger.name, stale, version)
    tasks = queue.waiting(trigger.name, limit)
    if not tasks:
        return counts
    logger.info("%s: %d tasks", trigger.name, len(tasks))
    trigger.secret = queue.secret(trigger.name)
    said = time.monotonic()
    for step in trigger.run(tasks):
        counts["events"] += len(step.events)
        counts.update(e.outcome if isinstance(e, Done) else "failed" for e in step.ended)
        if event_log is not None:
            send(event_log, trigger.producer, step)
            queue.end(trigger.name, version, step.ended)
        if time.monotonic() - said > 60:
            said = time.monotonic()
            logger.info("%s: %s", trigger.name, dict(counts))
        if time.monotonic() >= until:
            counts["out of time"] = 1
            break
    return counts


def _args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", choices=sorted(TRIGGERS), help="run this trigger alone")
    parser.add_argument("--seed", choices=sorted(TRIGGERS),
                        help="queue everything the graph holds for this trigger, then run it")
    parser.add_argument("--again", choices=sorted(TRIGGERS),
                        help="queue everything this trigger ever did once more, then run it")
    parser.add_argument("--minutes", type=float, default=50.0,
                        help="start no new step after this long")
    parser.add_argument("--limit", type=int, default=BATCH,
                        help="seed and run at most this many (a sample, for shared)")
    parser.add_argument("--dry-run", action="store_true",
                        help="run what waits; send nothing and mark nothing")
    return parser.parse_args(argv)


def _prepare(args: argparse.Namespace, triggers: dict[str, Trigger], queue: TaskQueue) -> None:
    if args.seed:
        logger.info("%s: %d seeded", args.seed,
                    queue.add(args.seed, itertools.islice(triggers[args.seed].seed(), args.limit)))
    if args.again:
        logger.info("%s: %d queued again", args.again, queue.due_again(args.again))


def main(argv: list[str] | None = None) -> int:
    global LAST_SUMMARY  # pylint: disable=global-statement
    args = _args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    until = time.monotonic() + args.minutes * 60
    dsn = os.environ["EVENTS_DATABASE_URL"]
    only = args.only or args.seed or args.again
    queue = TaskQueue(dsn)
    try:
        if not queue.only_me():
            LAST_SUMMARY = "another run is busy"
            logger.info(LAST_SUMMARY)
            return 0
        triggers = {name: make() for name, make in TRIGGERS.items() if only in (None, name)}
        _prepare(args, triggers, queue)
        said = []
        # The watcher has one offset for all triggers, so it only reads with all.
        if only is None and not args.dry_run:
            said.append(_watch(dsn, triggers, queue, until))
        ran, failed = _run_all(triggers, queue, None if args.dry_run else dsn, until, args.limit)
        LAST_SUMMARY = "; ".join(said + ran)
        logger.info(LAST_SUMMARY)
        return 1 if failed else 0
    finally:
        queue.close()


def _watch(dsn: str, triggers: dict[str, Trigger], queue: TaskQueue, until: float) -> str:
    watcher = Watcher(dsn, list(triggers.values()), queue)
    behind = watcher.catch_up(until)
    return f"queued {watcher.queued}" + (f", {behind} events behind" if behind else "")


def _run_all(triggers: dict[str, Trigger], queue: TaskQueue, dsn: str | None,
             until: float, limit: int) -> tuple[list[str], bool]:
    """What each trigger did, and whether any failed."""
    from fontem_events import EventLog  # pylint: disable=import-outside-toplevel
    event_log = EventLog(dsn) if dsn else None
    said, failed = [], False
    try:
        for name, trigger in triggers.items():
            try:
                counts = run_trigger(trigger, queue, event_log, until, limit)
                said.append(f"{name}: {dict(counts) or 'nothing waiting'}")
            # One trigger's broken source must not keep the others from running.
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.exception("%s failed", name)
                said.append(f"{name} FAILED: {str(exc)[:200]}")
                failed = True
    finally:
        if event_log is not None:
            event_log.close()
    return said, failed


if __name__ == "__main__":
    sys.exit(main())
