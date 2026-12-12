"""Which DECP records are one contract.

Some 70 platforms feed DECP and number the same contract differently, so one
contract arrives two to five times, and one id sometimes covers several
contracts. Measured on the file of 2026-12-11: 1,909,659 ids, 1.59M
contracts. Counting the ids would count a sixth of the money twice.

**Split** (``chains``). A modification restates the contract under its uid.
The marches-publics.info and DUME feeds cut the id's end off ("2025M" ->
"202"), so different contracts share a uid and read as modifications of one
another: a third of those feeds' "modifications" name another holder, 0-4%
of any other feed's. There, a version whose holders are all different starts
a contract of its own; in a feed with sound ids it is a transfer, unless the
title changed as well.

**Merge** (``merge``), within one buyer:

1. *Numbered copies in one feed.* The 2019 format ends an id with a
   two-digit modification number and republishes the contract under each
   ("...00", "...01"). Same holders, date, amount and title, ids alike but
   for that number -- or any ids, where the place is the same too and the
   amount is to the euro, which two lots do not share.
2. *Copies in other feeds.* Same date and amount, a holder in common (or
   none named and the same title). One to one, the most alike first: a group
   never takes two records of one feed, so two lots a feed lists apart stay
   apart whatever the other feeds call them.
3. *One id family* whose date or amount one feed lacks or typed otherwise:
   the id with and without its two-digit number, the same title, a holder
   in common.

An amount of 1 or less says nothing and ties nothing.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property

from rapidfuzz import fuzz

from src.etl.decp_fr_records import Version
from src.etl.decp_fr_values import fold, siren_of

_ALNUM = re.compile(r"[^0-9A-Za-z]")
#: Feeds that cut ids short, so one uid may be several contracts.
_CUT_IDS = re.compile(r"aws_marches-publics\.info$|^scrap_marches-publics|aife_dume")
#: A title shared by unrelated contracts: what a buyer writes to withhold it.
_REDACTED = frozenset({"", "donnee protegee", "donnees protegees", "confidentiel"})
_NAME_ALIKE = 0.9
_NAME_NEAR = 0.6
_DAYS = 60


def _holder_key(holder: dict) -> str:
    raw = str(holder.get("titulaire_id") or "")
    return siren_of(raw) or _ALNUM.sub("", raw).upper()


@dataclass
class Chain:
    """One contract as one uid publishes it: its award, then its
    modifications. ``key`` is the uid, with the date it starts on when the
    uid covers several contracts."""
    key: str
    versions: list[Version]

    @property
    def award(self) -> Version:
        return self.versions[0]

    @cached_property
    def feed(self) -> str:
        return str(self.award.row.get("sourceDataset") or "")

    @cached_property
    def number(self) -> str:
        """The buyer's contract id, letters and digits only."""
        return _ALNUM.sub("", str(self.award.row.get("id") or "")).upper()

    @cached_property
    def title(self) -> str:
        return fold(self.award.row.get("objet"))

    @cached_property
    def holders(self) -> frozenset[str]:
        return frozenset(_holder_key(h) for h in self.award.holders) - {""}

    @property
    def date(self) -> dt.date | None:
        return self.award.notified

    @cached_property
    def amount(self) -> float | None:
        raw = self.award.row.get("montant")
        return round(float(raw), 2) if raw is not None and raw > 1 else None

    @cached_property
    def cpv(self) -> str:
        return str(self.award.row.get("codeCPV") or "")[:8]


def chains(versions: list[Version]) -> list[Chain]:
    """The buyer's versions as contracts per uid (see the module doc, Split)."""
    out: list[Chain] = []
    held: set[str] = set()
    for version in versions:
        names = {_holder_key(h) for h in version.holders} - {""}
        last = out[-1] if out else None
        if last is None or last.award.uid != version.uid:
            out.append(Chain(version.uid, [version]))
            held = names
            continue
        if names and held and not names & held and _is_another(last, version):
            day = version.notified.isoformat() if version.notified else "undated"
            out.append(Chain(f"{version.uid}@{day}", [version]))
            held = names
            continue
        last.versions.append(version)
        held = names or held
    return out


def _is_another(chain: Chain, version: Version) -> bool:
    """Holders all differ: another contract, or the same one transferred?"""
    feed = str(version.row.get("sourceDataset") or "")
    return bool(_CUT_IDS.search(feed)) or fold(version.row.get("objet")) != chain.title


def _numbered_alike(a: str, b: str) -> bool:
    """Two ids that differ only by a two-digit modification number."""
    if a == b:
        return bool(a)
    short, long_ = sorted((a, b), key=len)
    if len(long_) - len(short) == 2 and len(short) >= 4:
        return long_.startswith(short) and long_[-2:].isdigit()
    return (len(a) == len(b) >= 6 and a[:-2] == b[:-2]
            and a[-2:].isdigit() and b[-2:].isdigit())


def _id_score(a: str, b: str) -> float:
    """How alike two feeds' ids of a contract are, 0 to 3."""
    if not a or not b:
        return 0.0
    if a == b:
        return 3.0
    short, long_ = sorted((a, b), key=len)
    if len(long_) - len(short) <= 2 and len(short) >= 3 and long_.startswith(short):
        return 2.5
    return 2.0 if _numbered_alike(a, b) else 0.0


class _Groups:
    """Union-find over the buyer's chains that keeps each group's feeds."""

    def __init__(self, items: list[Chain]) -> None:
        self._parent = list(range(len(items)))
        self._feeds = [{c.feed} for c in items]

    def find(self, i: int) -> int:
        while self._parent[i] != i:
            self._parent[i] = self._parent[self._parent[i]]
            i = self._parent[i]
        return i

    def join(self, a: int, b: int) -> None:
        a, b = sorted((self.find(a), self.find(b)))
        if a != b:
            self._parent[b] = a
            self._feeds[a] |= self._feeds[b]

    def share_a_feed(self, a: int, b: int) -> bool:
        return bool(self._feeds[self.find(a)] & self._feeds[self.find(b)])


def merge(items: list[Chain]) -> list[list[Chain]]:
    """The buyer's chains grouped by contract (see the module doc, Merge)."""
    groups = _Groups(items)
    same_day: dict[tuple, list[int]] = defaultdict(list)
    for i, chain in enumerate(items):
        if chain.date and chain.amount:
            same_day[(chain.date, chain.amount)].append(i)
    for block in same_day.values():
        if len(block) > 1:
            _numbered_copies(items, block, groups)
            _copies_across_feeds(items, block, groups)
    _id_families(items, groups)
    out: dict[int, list[Chain]] = defaultdict(list)
    for i, chain in enumerate(items):
        out[groups.find(i)].append(chain)
    return list(out.values())


def _pairs(block: list[int]):
    for n, i in enumerate(block):
        for j in block[n + 1:]:
            yield i, j


def _numbered_copies(items: list[Chain], block: list[int], groups: _Groups) -> None:
    for i, j in _pairs(block):
        a, b = items[i], items[j]
        if a.feed == b.feed and _same_work(a, b) and (
                _numbered_alike(a.number, b.number) or _to_the_euro(a, b)):
            groups.join(i, j)


def _same_work(a: Chain, b: Chain) -> bool:
    """One title, which says something, and a holder in common."""
    return a.title == b.title and a.title not in _REDACTED and bool(a.holders & b.holders)


def _to_the_euro(a: Chain, b: Chain) -> bool:
    """A price no framework ceiling would be, for work in one place."""
    place = "lieuExecution_code"
    return bool(a.amount and a.amount % 100) and a.award.row.get(place) == b.award.row.get(place)


def _likeness(a: Chain, b: Chain) -> float | None:
    """How alike two feeds' records of one day and amount are; None when
    nothing but the day and the amount ties them."""
    shared = a.holders & b.holders
    words = fuzz.token_set_ratio(a.title, b.title) / 100 if a.title and b.title else 0.0
    if not shared and (a.holders and b.holders or words < _NAME_ALIKE):
        return None
    ids = _id_score(a.number, b.number)
    same_cpv = bool(a.cpv) and a.cpv == b.cpv
    # A round price (a framework's ceiling) is shared by unrelated lots.
    if a.amount and a.amount % 1000 == 0 and words < _NAME_NEAR and not ids and not same_cpv:
        return None
    whole = fuzz.ratio(a.title, b.title) / 100 if a.title and b.title else 0.0
    union = a.holders | b.holders
    return (ids + words + whole + 0.5 * same_cpv
            + 0.25 * (a.cpv[:2] == b.cpv[:2] and bool(a.cpv))
            + (len(shared) / len(union) if union else 0.0))


def _copies_across_feeds(items: list[Chain], block: list[int], groups: _Groups) -> None:
    scored = []
    for i, j in _pairs(block):
        if items[i].feed != items[j].feed and groups.find(i) != groups.find(j):
            likeness = _likeness(items[i], items[j])
            if likeness is not None:
                scored.append((-likeness, items[i].key, items[j].key, i, j))
    for _, _, _, i, j in sorted(scored):
        if groups.find(i) != groups.find(j) and not groups.share_a_feed(i, j):
            groups.join(i, j)


def _near(a: Chain, b: Chain) -> bool:
    """One id family's two records agree on what both of them state."""
    if a.date and b.date and abs((a.date - b.date).days) > _DAYS:
        return False
    same_amount = not a.amount or not b.amount or abs(a.amount - b.amount) <= 1
    return same_amount or (a.date is not None and a.date == b.date)


def _id_families(items: list[Chain], groups: _Groups) -> None:
    families: dict[str, list[int]] = defaultdict(list)
    for i, chain in enumerate(items):
        if len(chain.number) >= 8 and not _CUT_IDS.search(chain.feed):
            families[chain.number].append(i)
            if chain.number[-2:].isdigit():
                families[chain.number[:-2]].append(i)
    for base, block in families.items():
        for i, j in _pairs(block):
            a, b = items[i], items[j]
            if base in (a.number, b.number) and _same_work(a, b) and _near(a, b):
                groups.join(i, j)
