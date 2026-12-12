"""What a trigger is made of (the package docstring says how it works)."""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any, ClassVar, Iterable, Iterator

#: (event type, iri, domain, payload), as the loaders pass events around.
Event = tuple[str, str, str, dict]


@dataclass(frozen=True)
class Subject:
    """An entity that qualifies: what identifies it to the trigger, and what
    the trigger needs to act on it."""

    key: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Task:
    """A subject waiting to be run; ``result`` is what its last run left."""

    key: str
    data: dict[str, Any]
    result: dict[str, Any] | None = None


@dataclass(frozen=True)
class Done:
    """A task that ended: in a word, and what the next run should know."""

    key: str
    outcome: str
    result: dict[str, Any] | None = None


@dataclass(frozen=True)
class Failed:
    """A task that could not be done this time; it is tried again later."""

    key: str
    error: str


@dataclass
class Step:
    """Some tasks finished together. The events are sent first, in one
    transaction, and only then are the tasks marked, so a run cut short
    sends some events twice and loses none."""

    events: list[Event] = field(default_factory=list)
    ended: list[Done | Failed] = field(default_factory=list)


class Trigger(abc.ABC):
    """Subclass, and list an instance in ``registry.py``."""

    #: Names the trigger in the queue, on the command line and in the log.
    name: ClassVar[str]
    #: The event types it watches.
    events: ClassVar[frozenset[str]]
    #: The producer its own events are sent under.
    producer: ClassVar[str]
    #: Other producers whose events queue nothing.
    ignores: ClassVar[frozenset[str]] = frozenset()
    #: Random text of this trigger's own, the same on every run in an
    #: environment (queue.secret), for ids that must not give away what they
    #: were made from. Set before ``run``.
    secret: str = ""

    @abc.abstractmethod
    def subject(self, payload: dict[str, Any]) -> Subject | None:
        """The subject an event's payload names, or None."""

    @abc.abstractmethod
    def version(self) -> str:
        """What a run's answer depends on besides the subject: the source's
        edition and the mapping's. When it changes, everything is due again."""

    @abc.abstractmethod
    def run(self, tasks: list[Task]) -> Iterator[Step]:
        """Do the tasks, in whatever order suits the source, a step at a
        time. Tasks it never mentions stay in the queue."""

    def seed(self) -> Iterable[Subject]:
        """Everything the graph already holds that qualifies."""
        raise NotImplementedError(f"{self.name} cannot be seeded")
