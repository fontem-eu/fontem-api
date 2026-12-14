"""One score for a company, a regulation and a data set.

    score = quality × (1 + lift × weight) × (1 + near)

* ``quality`` (0–1, text.py): how well the best of the entity's texts answers
  the query. The stores' own scores only pick the candidates: Lucene's and
  Virtuoso's are not on one scale, nor are two of Lucene's indexes.
* ``weight`` (0–1): how much the entity matters among its own kind, levelled
  off so a bank with 47,000 listings does not outweigh every better match.
* ``near``: the lift for the reader's region.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from src.search.model import Hit
from src.search.text import best_text

#: How far an entity's weight lifts it: one of the largest scores this much
#: more than one nothing links to, for the same match.
IMPORTANCE_LIFT = 2.0
#: The importance that counts for half. Importance is Σ ln(1 + count) over
#: relationship types: about 3 for a supplier with twenty contracts, 13 for a
#: large bank.
IMPORTANCE_HALF = 5.0

#: What being in the reader's NUTS 3 region, NUTS 2, NUTS 1 or country adds.
#: A quarter of search_lex.NEAR_BOOST: there few of the reader's own were among
#: the candidates, here their country's best always are, and at the old values
#: they were all of the first page. Of the first 20 near Lisbon (2026-12-14):
#: "bank" 2, "siemens" 5, "water supply" 3, "hospital" 19.
NEAR_BOOST = {"level3": 0.5, "level2": 0.35, "level1": 0.25, "country": 0.15}


@dataclass(frozen=True)
class Near:
    """The reader's region, in every NUTS version the data is coded in."""
    level3: frozenset[str] = frozenset()
    level2: frozenset[str] = frozenset()
    level1: frozenset[str] = frozenset()
    country: str | None = None  # ISO alpha-3

    def boost(self, hit: Hit) -> float:
        """The lift for ``hit``: the closest level they share."""
        nuts = hit.nuts or ""
        if nuts[:5] in self.level3:
            return NEAR_BOOST["level3"]
        if nuts[:4] in self.level2:
            return NEAR_BOOST["level2"]
        if nuts[:3] in self.level1:
            return NEAR_BOOST["level1"]
        if self.country and hit.country == self.country:
            return NEAR_BOOST["country"]
        return 0.0


def weight(importance: float) -> float:
    """``importance`` on a 0–1 scale that levels off."""
    return importance / (importance + IMPORTANCE_HALF) if importance > 0 else 0.0


def contract_importance(value_eur: float | None) -> float:
    """A contract by its value: 0.7 at €1M, 3.9 at €50M, 6.9 at €1bn. Beyond
    €10bn a value is an error, not the largest contract in Europe."""
    if not value_eur or value_eur <= 0:
        return 0.0
    return math.log1p(min(value_eur, 1e10) / 1e6)


@dataclass(frozen=True)
class Scored:
    """A hit and its score; ``matched`` is the text that matched best."""
    hit: Hit
    score: float
    quality: float
    matched: str | None


def score(query: str, hit: Hit, near: Near | None = None) -> Scored:
    """``hit`` scored for ``query``."""
    quality, matched = best_text(query, hit.texts)
    value = quality * (1 + IMPORTANCE_LIFT * weight(hit.importance))
    if near is not None:
        value *= 1 + near.boost(hit)
    return Scored(hit=hit, score=round(value, 4), quality=quality, matched=matched)
