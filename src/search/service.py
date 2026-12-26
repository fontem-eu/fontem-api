"""One search: ask every engine, score, merge, page."""
from __future__ import annotations

import logging
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as Late
from dataclasses import dataclass

from src.api.ttl_cache import KeyedStore
from src.search.datasets import DatasetsEngine
from src.search.graph import KEEP, GraphEngine
from src.search.model import Filters, Found
from src.search.scoring import Near, Scored, score
from src.search.text import fold, has_every_word, lucene_terms, stem, words

logger = logging.getLogger(__name__)

#: How long a search waits for its engines. One that is late is named in the
#: answer (``partial``) instead of holding up the others.
DEADLINE_S = 3.0
#: Results kept per kind at most, however deep the reader pages.
MAX_KEEP = 1_000
#: The same search again, a page further or in a shared link.
CACHE_S = 120.0
_CACHE = KeyedStore(maxsize=64)
_POOL = ThreadPoolExecutor(max_workers=12, thread_name_prefix="search")

#: A match on less than this is noise: a word that merely starts like one of
#: several asked for.
MIN_QUALITY = 0.05
#: How much of a longer text a card quotes around the match.
SNIPPET = 160


@dataclass(frozen=True)
class Asked:  # pylint: disable=too-many-instance-attributes
    """A search as the router understood it."""
    query: str
    types: tuple[str, ...] | None = None
    filters: Filters = Filters()
    near: Near | None = None
    near_code: str | None = None
    lang: str | None = None
    limit: int = 20
    offset: int = 0
    #: The last word is still being typed (the header's suggestions): it
    #: matches as a beginning, however short.
    typing: bool = False


@dataclass(frozen=True)
class Answer:
    """Every result in order; the router cuts the page out of it."""
    results: list[dict]
    counts: dict[str, int]
    partial: list[str]
    timing_ms: dict[str, float]


class SearchService:  # pylint: disable=too-few-public-methods
    """Searches every store for one query."""

    def __init__(self, graph: GraphEngine, datasets: DatasetsEngine) -> None:
        self._graph = graph
        self._datasets = datasets

    def search(self, asked: Asked) -> Answer:
        """Everything that matches, best first."""
        keep = _depth(asked)
        key = (" ".join(asked.query.casefold().split()), asked.types, asked.filters,
               asked.near_code, asked.lang, keep, asked.typing)
        return _CACHE.get_or_compute(
            key, CACHE_S, lambda: self._ask(asked, keep), keep=lambda a: not a.partial)

    def _ask(self, asked: Asked, keep: int) -> Answer:
        types = list(asked.types) if asked.types is not None else None
        started = time.perf_counter()
        running = {"datasets": _POOL.submit(self._datasets.search, types, asked.filters)}
        if terms := lucene_terms(asked.query, typing=asked.typing):
            running["graph"] = _POOL.submit(
                self._graph.search, terms, types, asked.filters, keep, asked.near)
        found, timing = _gather(running, started)
        merged = merge([s for s in (score(asked.query, h, asked.near) for h in found.hits)
                        if s.quality >= MIN_QUALITY])
        # What the graph counted, whoever asks: its own count does not depend on
        # the reader's region, the list does. The list, for what nothing counts.
        counts = {**Counter(one.hit.type for one in merged), **found.counts}
        timing["total"] = round((time.perf_counter() - started) * 1000, 1)
        return Answer(results=[card(s, asked) for s in merged], counts=counts,
                      partial=sorted(set(found.partial)), timing_ms=timing)


def _depth(asked: Asked) -> int:
    """How many results of each kind to look at. The same for the first pages,
    so that they are cut out of one list and nothing repeats or goes missing
    between them, and four times as many whenever that list would run out. A
    narrow choice of kinds gets more of each from the start."""
    depth = KEEP * (5 if asked.types is not None and len(asked.types) <= 3 else 1)
    while depth < min(MAX_KEEP, asked.offset + asked.limit):
        depth *= 4
    return min(MAX_KEEP, depth)


def _gather(running: dict[str, Future], started: float) -> tuple[Found, dict[str, float]]:
    """Every engine's answer that came by the deadline, and when each did."""
    found, timing = Found(), {}
    for name, future in running.items():
        left = DEADLINE_S - (time.perf_counter() - started)
        try:
            part = future.result(timeout=max(0.0, left))
        except Late:
            logger.warning("search: %s is later than %.1f s", name, DEADLINE_S)
            part = Found(partial=[name])
        timing[name] = round((time.perf_counter() - started) * 1000, 1)
        found.hits += part.hits
        found.partial += part.partial
        found.counts.update(part.counts)
    return found, timing


def merge(scored: list[Scored]) -> list[Scored]:
    """One result per entity, best first.

    Hits that stand for a common record are one: a company matched under two
    of its names, a public body by its own name and by Wikidata's. It ranks by
    the best of them and shows that one, but a public body before a company.
    """
    return sorted((_as_one(group) for group in _groups(scored)),
                  key=lambda s: (-s.score, s.hit.key))


def _groups(scored: list[Scored]) -> list[list[Scored]]:
    """``scored`` by entity: those that share a member, directly or through
    another."""
    groups: dict[int, list[Scored]] = {}
    group_of: dict[str, int] = {}      # member -> group
    for number, one in enumerate(scored):
        joined = {group_of[m] for m in one.hit.members if m in group_of}
        groups[number] = [one, *(s for other in joined for s in groups.pop(other))]
        group_of.update((m, number) for s in groups[number] for m in s.hit.members)
    return list(groups.values())


def _as_one(group: list[Scored]) -> Scored:
    """The result an entity's hits make: the best one's score and match, on
    the public body's card if there is one, and never on a lobbying register
    entry's when the organisation that filed it is there: the entry is one of
    the things its company's page shows."""
    top = max(group, key=lambda s: s.score)
    shown = min(group, key=lambda s: (s.hit.type != "authority", s.hit.type == "eu_lobbying",
                                      -s.score, s.hit.key))
    for other in group:
        for lang, title in other.hit.titles.items():
            shown.hit.titles.setdefault(lang, title)
        shown.hit.said_by.update(other.hit.said_by)
    return Scored(hit=shown.hit, score=top.score, quality=top.quality, matched=top.matched)


def card(one: Scored, asked: Asked) -> dict:
    """A result as the page reads it."""
    hit = one.hit
    title = (hit.titles.get(asked.lang) if asked.lang else None) or hit.title
    out = {
        "type": hit.type, "id": hit.id, "title": title, "subtitle": hit.subtitle,
        "context": hit.context, "country": hit.country, "date": hit.date, "score": one.score,
        "meta": {"nuts": hit.nuts, **hit.meta},
    }
    if title != hit.title:
        out["title_original"] = hit.title
    if hit.other_names:
        out["other_names"] = hit.other_names
    # Why this is here, when the title shown does not say so: the reader of a
    # translated title does not see that the original has the word.
    if one.matched and fold(one.matched) != fold(title) \
            and not has_every_word(asked.query, title):
        speaker = hit.said_by.get(one.matched)
        out["matched"] = (f"{speaker}: " if speaker else "") + snippet(asked.query, one.matched)
    return out


def snippet(query: str, text: str) -> str:
    """The part of ``text`` around the first word that matches ``query``."""
    flat = " ".join(text.split())
    if len(flat) <= SNIPPET:
        return flat
    stems = {stem(w) for w in words(query)}
    position = 0
    for word in flat.split():
        if any(any(w.startswith(s) for s in stems) for w in words(word)):
            break
        position += len(word) + 1
    else:
        position = 0
    start = max(0, position - SNIPPET // 3)
    if start:
        start = flat.find(" ", start) + 1
    piece = flat[start:start + SNIPPET]
    if start + SNIPPET < len(flat):
        piece = piece.rsplit(" ", 1)[0] + "…"
    return ("…" if start else "") + piece
