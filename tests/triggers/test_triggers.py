"""The trigger framework: who is queued, how tasks end, what a run sends."""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.triggers import __main__ as cli
from src.triggers.model import Done, Failed, Step, Subject, Task, Trigger
from src.triggers.watcher import Watcher


class Numbered(Trigger):  # pylint: disable=abstract-method
    """Qualifies a company once it has a number."""

    name = "numbered"
    events = frozenset({"UpsertCompany"})
    producer = "numbered_loader"
    ignores = frozenset({"other_loader"})

    def __init__(self, steps=(), version="v1"):
        self.steps, self._version, self.given = list(steps), version, []

    def subject(self, payload):
        number = payload.get("number")
        return Subject(number, {"gmr_id": payload["gmr_id"]}) if number else None

    def version(self):
        return self._version

    def run(self, tasks):
        self.given = tasks
        yield from self.steps


class Queue:
    """The queue in memory, as far as a run goes."""

    def __init__(self, tasks=()):
        self.tasks, self.rows, self.ended, self.asked_again = list(tasks), {}, [], []

    def add(self, trigger, subjects):
        new = {(trigger, s.key): s.data for s in subjects if (trigger, s.key) not in self.rows}
        self.rows.update(new)
        return len(new)

    def due_again(self, trigger, version=None):
        self.asked_again.append((trigger, version))
        return 0

    def waiting(self, _trigger, _limit):
        return self.tasks

    def secret(self, trigger):
        return f"secret of {trigger}"

    def end(self, trigger, version, ended):
        self.ended.append((trigger, version, list(ended)))


class Log:
    """An EventLog: the batches sent, in order."""

    def __init__(self, order=None):
        self.batches, self.order = [], order if order is not None else []

    def batch(self, _batch_id, producer):
        log = self

        class _Batch:
            def __init__(self):
                self.sent = []

            def __enter__(self):
                return self

            def __exit__(self, *_):
                log.batches.append((producer, self.sent))
                log.order.append("sent")

            def upsert(self, event_type, iri, domain, payload):
                self.sent.append((event_type, iri, domain, payload))
        return _Batch()


def _event(number, producer="load_ted_contracts", event_type="UpsertCompany"):
    return SimpleNamespace(event_type=event_type, producer=producer,
                           payload={"gmr_id": "g", "number": number})


@pytest.fixture
def watched():
    queue = Queue()
    return Watcher("postgresql://x", [Numbered()], queue), queue


def test_a_company_stated_again_is_queued_once(watched):
    watcher, queue = watched
    watcher.handle([_event("1"), _event("1"), _event(None)])
    watcher.handle([_event("1"), _event("2")])
    assert list(queue.rows) == [("numbered", "1"), ("numbered", "2")]
    assert watcher.queued == {"numbered": 2}


def test_a_trigger_does_not_set_itself_off(watched):
    """INPI names an officer's company; that must not look the company up,
    and its officers, and theirs."""
    watcher, queue = watched
    watcher.handle([_event("1", producer="numbered_loader"), _event("2", producer="other_loader")])
    assert not queue.rows
    watcher.handle([_event("1")])  # another source names it: now it counts
    assert list(queue.rows) == [("numbered", "1")]


def test_other_event_types_queue_nothing(watched):
    watcher, queue = watched
    watcher.handle([_event("1", event_type="UpsertContract")])
    assert not queue.rows


def _company(key):
    return ("UpsertCompany", f"iri/{key}", "company", {"gmr_id": key})


def test_events_are_sent_before_their_tasks_are_marked():
    order = []
    log, queue = Log(order), Queue([Task("1", {}), Task("2", {})])
    queue.end = lambda *_: order.append("marked")
    trigger = Numbered([Step([_company("a")], [Done("1", "loaded")]),
                        Step([], [Done("2", "absent")])])
    counts = cli.run_trigger(trigger, queue, log, until=1e12)
    assert order == ["sent", "marked", "marked"]
    assert log.batches == [("numbered_loader", [_company("a")])]
    assert counts == {"events": 1, "loaded": 1, "absent": 1}


def test_a_failed_task_is_told_apart():
    queue = Queue([Task("1", {})])
    failed = Failed("1", "unreadable")
    counts = cli.run_trigger(Numbered([Step([], [failed])]), queue, Log(), until=1e12)
    assert counts["failed"] == 1
    assert queue.ended == [("numbered", "v1", [failed])]


def test_a_new_version_puts_everything_back():
    queue = Queue()
    cli.run_trigger(Numbered(version="stock of May"), queue, Log(), until=1e12)
    assert queue.asked_again == [("numbered", "stock of May")]


def test_a_dry_run_sends_and_marks_nothing():
    queue = Queue([Task("1", {})])
    trigger = Numbered([Step([_company("a")], [Done("1", "loaded")])])
    assert cli.run_trigger(trigger, queue, None, until=1e12)["loaded"] == 1
    assert not queue.ended
    assert not queue.asked_again


def test_a_sample_queues_no_more_than_it_runs():
    """What is seeded and not run would be run by the next ordinary run."""
    trigger, queue = Numbered(), Queue()
    trigger.seed = lambda: [Subject(str(n)) for n in range(9)]
    args = cli._args(["--seed", "inpi-rne", "--limit", "2"])  # pylint: disable=protected-access
    cli._prepare(args, {"inpi-rne": trigger}, queue)  # pylint: disable=protected-access
    assert len(queue.rows) == 2


def test_a_run_out_of_time_stops_between_steps():
    queue = Queue([Task("1", {}), Task("2", {})])
    trigger = Numbered([Step([], [Done("1", "loaded")]), Step([], [Done("2", "loaded")])])
    counts = cli.run_trigger(trigger, queue, Log(), until=0)
    assert counts == {"events": 0, "loaded": 1, "out of time": 1}
    assert len(queue.ended) == 1


class _Offsets(Watcher):
    """A watcher over a log where seq 3 was rolled back: a batch comes back
    empty until the gap is settled."""

    def __init__(self, goal, batches):
        super().__init__("postgresql://x", [], Queue())
        self.at, self.goal, self.batches, self.polls = 0, goal, list(batches), 0

    def start_at_head(self):
        pass

    def _scalar(self, query, params=()):
        return self.at if params else self.goal

    def run_once(self):
        self.polls += 1
        n = self.batches.pop(0)
        self.at += n
        return n


def test_an_empty_batch_short_of_the_goal_is_waited_out(monkeypatch):
    monkeypatch.setattr("src.triggers.watcher.time.sleep", lambda _s: None)
    watcher = _Offsets(goal=5, batches=[2, 0, 0, 3])
    assert watcher.catch_up(until=1e12) == 0
    assert watcher.polls == 4


def test_a_watcher_out_of_time_says_how_far_behind_it_is():
    assert _Offsets(goal=50, batches=[]).catch_up(until=0) == 50
