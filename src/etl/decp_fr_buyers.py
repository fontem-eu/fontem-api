"""Which TED buyers are which French legal entities, by the contracts they share.

TED holds a third of France's large buyers without a SIREN: the platform
marches-publics.info publishes its own number for them ("57038" is Toulouse
Métropole), and others carry a mistyped or a pre-merger one. DECP knows every
buyer by SIRET, and the same platforms publish the same contracts in both
under the same title. So a TED buyer whose titles keep turning up under one
SIREN, at the right dates, is that SIREN.

Measured on 2026-12-12 over the buyers whose SIREN TED does give: the rule
below named the same one for 2,727 of 2,798, and of the 71 others all but a
handful are TED's number being wrong (Toulon, Angoulême, Université Grenoble
Alpes). Read one by one, what was wrong with the rest is what ``verdict``
now asks for: the names must agree unless the evidence is overwhelming
("SPL PariSeine" buys under the city's titles), and their numerals must not
contradict each other (Paris 1 is not Paris II).

``links`` names the pairs; the loader emits them as ``AssertSameAs`` between
the TED authority and the authority the buyer's DECP contracts hang off.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

from rapidfuzz import fuzz

from src.etl.decp_fr_contracts import title_roots
from src.etl.decp_fr_values import fold

METHOD = "decp_shared_contracts"
CONFIDENCE = 0.99
#: A title this long is one procurement's, not "Travaux de voirie".
_MIN_TITLE = 30
#: A TED award notice comes out up to this long after (or before) the holders
#: are notified.
_AFTER, _BEFORE = dt.timedelta(days=540), dt.timedelta(days=120)
_ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
          "viii": "8", "ix": "9", "x": "10", "xi": "11", "xii": "12", "xiii": "13"}


@dataclass
class TedBuyer:
    """A French authority as TED names it, and the titles it bought under."""
    authority_id: str
    name: str
    siren: str | None
    titles: list[tuple[str, dt.date]] = field(default_factory=list)  # folded


@dataclass(frozen=True)
class Link:
    """``authority_id`` (TED's) is the buyer ``siren``."""
    authority_id: str
    siren: str
    shared: int


def titles_wanted(buyers: Iterable[TedBuyer]) -> set[str]:
    """The TED titles worth looking for: long enough to name one procurement."""
    return {title for buyer in buyers for title, _ in buyer.titles if len(title) >= _MIN_TITLE}


def occurrences(path: Path, wanted: set[str]) -> dict[str, list[tuple[str, dt.date]]]:
    """Where DECP has those titles: title -> (SIREN, notification date). A
    lot's title counts as its procurement's (title_roots)."""
    import duckdb  # pylint: disable=import-outside-toplevel
    out: dict[str, set[tuple[str, dt.date]]] = defaultdict(set)
    with duckdb.connect() as con:
        found = con.execute("""
            SELECT DISTINCT left(regexp_replace(acheteur_id, '[^0-9]', '', 'g'), 9),
                   dateNotification, objet
            FROM read_parquet(?)
            WHERE modification_id = 0 AND objet IS NOT NULL AND acheteur_id IS NOT NULL
              AND dateNotification >= '2018-01-01'
            """, [str(path)])
        while rows := found.fetchmany(5000):
            for siren, day, title in rows:
                for root in title_roots(title) & wanted:
                    out[root].add((siren, day))
    return {title: sorted(where) for title, where in out.items()}


def evidence(buyer: TedBuyer, where: dict[str, list[tuple[str, dt.date]]]) -> Counter:
    """SIREN -> how many of the buyer's contracts only it bought."""
    votes: Counter = Counter()
    for title, published in buyer.titles:
        sirens = {siren for siren, day in where.get(title, ())
                  if -_BEFORE <= published - day <= _AFTER}
        if len(sirens) == 1:
            votes[sirens.pop()] += 1
    return votes


def _numerals(name: str) -> set[str]:
    return {_ROMAN.get(w, w.lstrip("0")) for w in fold(name).split() if w.isdigit() or w in _ROMAN}


def verdict(buyer: TedBuyer, votes: Counter, names: dict[str, str]) -> Link | None:
    """The buyer's SIREN when its contracts settle it, None otherwise."""
    if not votes:
        return None
    siren, shared = votes.most_common(1)[0]
    share = shared / sum(votes.values())
    if siren == buyer.siren:
        return None                              # TED says so itself
    ours, theirs = _numerals(buyer.name), _numerals(names.get(siren) or "")
    if ours and theirs and not ours & theirs:
        return None
    alike = fuzz.token_set_ratio(fold(buyer.name), fold(names.get(siren)))
    if buyer.siren:
        # It carries a number of its own: only a near-identical name overrules it.
        settled = shared >= 3 and share >= 0.9 and alike >= 80
    else:
        settled = ((shared >= 2 and share >= 0.8 and alike >= 80)
                   or (shared >= 3 and share >= 0.9 and alike >= 60)
                   or (shared >= 20 and share >= 0.95))
    return Link(buyer.authority_id, siren, shared) if settled else None


def buyer_names(path: Path) -> dict[str, str]:
    """SIREN -> the name most of its DECP rows carry, without INSEE's
    establishment in brackets."""
    import duckdb  # pylint: disable=import-outside-toplevel
    with duckdb.connect() as con:
        rows = con.execute("""
            SELECT siren, arg_max(name, (n, name)) FROM (
              SELECT left(regexp_replace(acheteur_id, '[^0-9]', '', 'g'), 9) AS siren,
                     trim(regexp_replace(acheteur_nom, '\\s*\\(.*$', '')) AS name, count(*) AS n
              FROM read_parquet(?)
              WHERE acheteur_nom IS NOT NULL AND acheteur_id IS NOT NULL GROUP BY 1, 2)
            GROUP BY siren
            """, [str(path)]).fetchall()
    return dict(rows)


def links(buyers: list[TedBuyer], path: Path) -> Iterator[Link]:
    """Every TED buyer whose contracts settle which legal entity it is."""
    where = occurrences(path, titles_wanted(buyers))
    names = buyer_names(path)
    for buyer in sorted(buyers, key=lambda b: b.authority_id):
        link = verdict(buyer, evidence(buyer, where), names)
        if link is not None:
            yield link
