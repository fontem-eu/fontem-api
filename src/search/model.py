"""What a search asks of an engine, and what an engine answers."""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from src.search.text import Text


@dataclass(frozen=True)
class Filters:
    """The facets. An entity without the fact a filter reads is left out."""
    country: str | None = None       # ISO alpha-3
    nuts: str | None = None          # a NUTS code: everything inside it
    nuts_country: str | None = None  # the alpha-3 of ``nuts`` when it is a country
    sector: str | None = None
    date_from: str | None = None
    date_to: str | None = None

    @property
    def active(self) -> bool:
        """Whether any is set."""
        return any((self.country, self.nuts, self.sector, self.date_from, self.date_to))

    def within(self, country: str) -> "Filters":
        """These, and in ``country``."""
        return replace(self, country=country)


@dataclass
class Hit:  # pylint: disable=too-many-instance-attributes
    """One entity that matched, before it is scored.

    ``members`` are the records it stands for, by "type:id": those SAME_AS
    joins, a contract and its register twin. Two hits that share one are one
    result.
    """
    type: str
    id: str
    title: str
    texts: list[Text]
    importance: float = 0.0
    subtitle: str = ""
    context: str = ""
    country: str | None = None
    nuts: str | None = None
    date: str | None = None
    meta: dict = field(default_factory=dict)
    #: The title by language, where the store has translations.
    titles: dict[str, str] = field(default_factory=dict)
    other_names: list[str] = field(default_factory=list)
    members: frozenset[str] = frozenset()
    #: Who said a text, by the text: a debate is found by its speeches.
    said_by: dict[str, str] = field(default_factory=dict)

    @property
    def key(self) -> str:
        """The record shown, as ``members`` names it."""
        return f"{self.type}:{self.id}"


@dataclass
class Found:
    """An engine's answer: its hits, and how many matched per type.

    ``partial``: types one of whose queries did not answer in time.
    """
    hits: list[Hit] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    partial: list[str] = field(default_factory=list)
