"""One DECP contract, assembled from every record the feeds hold of it.

``assemble`` turns a group of records (decp_fr_identity.merge) into a
``Contract``: the fullest reading of each field, its modifications in order,
its holders, and what its amount is worth. ``procedures`` then groups a
buyer's contracts into procedures, which DECP does not name: the unit a TED
award notice reports, and what the cover matcher compares.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from src.etl import decp_fr_values as v
from src.etl.decp_fr_identity import Chain
from src.etl.decp_fr_records import Version

#: Above this, one contract's price is doubted: the platform's scorer trusts
#: a figure with nothing to check it against up to about this much.
_DOUBT_ABOVE = 1e9
#: A modification restates the total. One outside these bounds is the
#: amendment's own amount or one member's share (2% of them).
_RESTATED = (0.5, 5.0)
_GARBLED = "�"
_LOT_ONLY = re.compile(r"^lots?\b")
_LOT_MARK = re.compile(r"[\s\-/:,;.(]*\blots?\b.*$", re.IGNORECASE | re.DOTALL)
_PROCEDURE_DAYS = 45


@dataclass(frozen=True)
class Holder:
    """A company that holds the contract."""
    siren: str | None
    vat: str | None
    name: str | None
    size: str | None = None
    activity: str | None = None
    city: str | None = None
    department: str | None = None


@dataclass
class Modification:
    date: str | None
    amount: float | None
    months: int | None


@dataclass
class Contract:  # pylint: disable=too-many-instance-attributes  # a value record
    """A DECP contract; ``row`` is its award's fullest record."""
    key: str                      # the uid it is keyed by
    uids: list[str]
    feeds: list[str]
    row: dict[str, Any]
    title: str | None
    lot_title: str | None
    amount: float | None
    anomaly: str | None
    notified: dt.date | None
    holders: list[Holder]
    #: What stands in a holder's place, and why it names nobody.
    unnamed: list[tuple[str, str]]
    modifications: list[Modification] = field(default_factory=list)
    procedure: str | None = None
    repeats_a_ceiling: bool = False

    @property
    def framework(self) -> bool:
        return v.is_framework(self.row.get("nature"), self.row.get("techniques"))

    @property
    def restated(self) -> float | None:
        """The total after the last modification that states one."""
        if not self.amount:
            return None
        for mod in reversed(self.modifications):
            if mod.amount and _RESTATED[0] <= mod.amount / self.amount <= _RESTATED[1]:
                return mod.amount
        return None


def _fullness(version: Version) -> int:
    return sum(value is not None for value in version.row.values())


def _best_title(titles: Iterable[str | None]) -> str | None:
    """The fullest title that is not garbled: one feed gives "LOT 7 TOITURE
    TERRASSE", another the procurement and the lot."""
    found = [t for t in (v.text(raw) for raw in titles) if t]
    if not found:
        return None
    return max(found, key=lambda t: (_GARBLED not in t, not _LOT_ONLY.match(v.fold(t)), len(t), t))


def _lot_title(titles: Iterable[str | None], chosen: str | None) -> str | None:
    """What one feed names the lot where the chosen title names the whole
    procurement."""
    for raw in titles:
        title = v.text(raw)
        if title and title != chosen and _LOT_ONLY.match(v.fold(title)):
            return title
    return None


def holder_of(raw: dict[str, Any]) -> Holder | None:
    """The company a holder row names; None for an id that says nothing
    ('00001' outside the EU, 'Donnée protégée')."""
    siren = v.siren_of(raw.get("titulaire_id"))
    vat = None if siren else v.foreign_vat(raw.get("titulaire_id"))
    if not siren and not vat:
        return None
    return Holder(siren, vat, v.text(raw.get("titulaire_nom")),
                  v.text(raw.get("titulaire_categorie")),
                  v.text(raw.get("titulaire_activite_code")),
                  v.text(raw.get("titulaire_commune_nom")),
                  v.text(raw.get("titulaire_departement_code")))


def _holders(versions: Iterable[Version]) -> tuple[list[Holder], list[tuple[str, str]]]:
    """Every company that held the contract, its fullest row once; and what
    the register prints where it names none."""
    found: dict[str, Holder] = {}
    unnamed = set()
    for version in versions:
        for raw in version.holders:
            holder = holder_of(raw)
            if holder is None:
                if reason := v.unnamed_supplier(raw.get("titulaire_id")):
                    unnamed.add((v.text(raw["titulaire_id"]), reason))
                continue
            key = holder.siren or holder.vat or ""
            known = found.get(key)
            if known is None or (known.name is None and holder.name):
                found[key] = holder
    return [found[k] for k in sorted(found)], sorted(unnamed)


def _modifications(group: list[Chain]) -> list[Modification]:
    """The modifications of the record that follows the contract furthest:
    the numbered copies of one contract each repeat them up to their own."""
    longest = max(group, key=lambda c: (len(c.versions), c.key))
    return [Modification(m.notified.isoformat() if m.notified and m.notified.year >= 2000 else None,
                         v.number(m.row.get("montant")), v.months(m.row.get("dureeMois")))
            for m in longest.versions[1:]]


def assemble(group: list[Chain]) -> Contract:
    """A contract from its records. Each field is the fullest record's that
    has it; the amount and the date are the award's."""
    ranked = sorted((c.award for c in group), key=lambda a: (-_fullness(a), a.uid))
    row: dict[str, Any] = {}
    for award in ranked:
        for column, value in award.row.items():
            if row.get(column) is None and value is not None:
                row[column] = value
    titles = [a.row.get("objet") for a in ranked]
    amounts = Counter(round(float(a.row["montant"]), 2) for a in ranked
                      if v.number(a.row.get("montant")) is not None)
    anomalies = {a.row.get("montant_anomalie") for a in ranked}
    holders, unnamed = _holders(x for c in group for x in c.versions)
    title = _best_title(titles)
    return Contract(
        key=min(c.key for c in group), uids=sorted(c.key for c in group),
        feeds=sorted({c.feed for c in group if c.feed}), row=row, title=title,
        lot_title=_lot_title(titles, title),
        amount=max(amounts, key=lambda a: (amounts[a], a)) if amounts else None,
        anomaly=next((a for a in ("aberrant", "suspect") if a in anomalies), None),
        notified=min((c.date for c in group if c.date and c.date.year >= 2000), default=None),
        holders=holders, unnamed=unnamed,
        modifications=_modifications(group))


def value_marks(contract: Contract) -> dict[str, Any]:
    """The contract's money as the graph counts it, held to the rules a TED
    award value is (contract_confidence): nothing typed and 1 or less is
    non-disclosure; a negative price is a concession fee or a sign error; a
    placeholder or a figure the source itself calls aberrant is withheld; one
    it calls suspect, or above a billion, is kept and left out of totals, and
    so is a ceiling another holder's contract already counts."""
    amount = contract.amount
    if amount is None:
        return {"value_quality_flag": "no_awarded_value"}
    if amount <= 1 or v.is_placeholder(amount) or contract.anomaly == "aberrant":
        reason = ("concession_negative" if amount < 0 else
                  "zero_value" if amount <= 1 else "implausible_magnitude")
        return {"value_quality_flag": reason, "value_quarantined": True,
                "value_quarantine_reason": reason}
    marks: dict[str, Any] = {"value_eur": amount, "value_currency": "EUR",
                             "current_value": contract.restated}
    if contract.anomaly == "suspect" or amount > _DOUBT_ABOVE:
        marks |= {"value_low_confidence": True, "value_quality_flag": "implausible_magnitude"}
    elif contract.repeats_a_ceiling:
        marks |= {"value_low_confidence": True, "value_quality_flag": "repeated_ceiling"}
    return marks


def title_roots(title: str | None) -> set[str]:
    """What two lots of one procedure share in their titles: the title, what
    comes before "lot", and what comes before the last " - "."""
    if not title:
        return set()
    roots = {title, _LOT_MARK.sub("", title)}
    if " - " in title:
        roots.add(title.rsplit(" - ", 1)[0])
    folded = {v.fold(r) for r in roots}
    return {r for r in folded if len(r) >= 20 and not _LOT_ONLY.match(r)}


def procedures(contracts: list[Contract]) -> None:
    """Name each contract's procedure: the buyer's contracts notified within
    45 days of one another whose titles share a root. The name is the
    smallest key among them, so a contract on its own names itself."""
    parent = list(range(len(contracts)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    by_root: dict[str, list[int]] = defaultdict(list)
    for i, contract in enumerate(contracts):
        if contract.notified:
            for root in title_roots(contract.title):
                by_root[root].append(i)
    for members in by_root.values():
        members.sort(key=lambda i: (contracts[i].notified, contracts[i].key))
        for a, b in zip(members, members[1:]):
            if (contracts[b].notified - contracts[a].notified).days <= _PROCEDURE_DAYS:
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
    names: dict[int, str] = {}
    for i, contract in enumerate(contracts):
        root = find(i)
        names[root] = min(names.get(root, contract.key), contract.key)
    for i, contract in enumerate(contracts):
        contract.procedure = names[find(i)]
    _repeated_ceilings(contracts)


def _repeated_ceilings(contracts: list[Contract]) -> None:
    """A framework with several holders has one ceiling, and DECP repeats it
    on each holder's contract: 17,000 contracts, 99 billion too many. The
    first by key keeps it. An exact price repeated under one title is the
    same case: one contract listed once per member of its group."""
    counted: set[tuple] = set()
    for contract in sorted(contracts, key=lambda c: c.key):
        if not contract.amount or not (contract.framework or contract.amount % 100):
            continue
        ceiling = (contract.procedure, v.fold(contract.title), contract.amount)
        contract.repeats_a_ceiling = ceiling in counted
        counted.add(ceiling)
