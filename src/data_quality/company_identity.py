"""Is this one company? Official numbers that contradict each other.

Two records joined by SAME_AS, directly or through others, are read as one
company everywhere: its contracts, owners and officers are shown together.
So a class of them must not hold two official numbers. Nor must one record:
a VAT number of one company on the node of another joins them for good.

Compared are the countries whose VAT number is, by law, the company's
register number (sources in the consolidator's ``identifiers.py``): Belgium,
Czechia, Finland, France, Latvia, Portugal, Sweden. Elsewhere a company may
rightly have both and they differ (Italy's codice fiscale, Denmark's SE
numbers), so a difference proves nothing.

Numbers are typed in by buyers. One whose check digit fails is no evidence,
nor is one that differs from the other by a slip of the keys.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from rapidfuzz.distance import Levenshtein

#: Country -> VAT prefix, the part of the VAT that is the register number,
#: and the register number's own shape.
_COUNTRIES: dict[str, tuple[str, re.Pattern, re.Pattern]] = {
    "BEL": ("BE", re.compile(r"^([01]\d{9})$"), re.compile(r"^([01]\d{9})$")),
    "CZE": ("CZ", re.compile(r"^([0-8]\d{7})$"), re.compile(r"^([0-8]\d{7})$")),
    "FIN": ("FI", re.compile(r"^(\d{8})$"), re.compile(r"^(\d{8})$")),
    "FRA": ("FR", re.compile(r"^\d{2}(\d{9})$"), re.compile(r"^(\d{9})(?:\d{5})?$")),
    "LVA": ("LV", re.compile(r"^([4-9]\d{10})$"), re.compile(r"^([4-9]\d{10})$")),
    "PRT": ("PT", re.compile(r"^([5-9]\d{8})$"), re.compile(r"^([5-9]\d{8})$")),
    "SWE": ("SE", re.compile(r"^(\d{10})01$"), re.compile(r"^(\d{10})$")),
}
_BY_PREFIX = {prefix: (iso3, vat, reg) for iso3, (prefix, vat, reg) in _COUNTRIES.items()}


def _luhn(number: str) -> bool:
    total = 0
    for i, digit in enumerate(reversed(number)):
        n = int(digit) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _weighted(number: str, weights: Iterable[int]) -> int:
    return sum(int(d) * w for d, w in zip(number, weights))


def _czech(number: str) -> bool:
    return (11 - _weighted(number[:7], range(8, 1, -1)) % 11) % 10 == int(number[7])


def _finnish(number: str) -> bool:
    return _weighted(number, (7, 9, 10, 5, 8, 4, 2, 1)) % 11 == 0


def _latvian(number: str) -> bool:
    return _weighted(number, (9, 1, 4, 8, 3, 10, 2, 5, 7, 6, 1)) % 11 == 3


def _portuguese(number: str) -> bool:
    return (11 - _weighted(number[:8], range(9, 1, -1)) % 11) % 11 % 10 == int(number[8])


#: A number its check digit confirms. The published rule of each register.
_CHECK: dict[str, Callable[[str], bool]] = {
    "BE": lambda n: 97 - int(n[:8]) % 97 == int(n[8:]),
    "CZ": _czech, "FI": _finnish, "FR": _luhn, "LV": _latvian, "PT": _portuguese, "SE": _luhn,
}
#: La Poste: the one SIREN that fails the check INSEE gives the others.
_EXEMPT = {("FR", "356000000")}


def _compact(raw: Any) -> str:
    return re.sub(r"[^0-9A-Z]", "", str(raw or "").upper())


def _checked(prefix: str, shape: re.Pattern, raw: str) -> tuple[str, str] | None:
    if prefix == "BE" and len(raw) == 9:
        raw = "0" + raw
    match = shape.match(raw)
    if not match:
        return None
    number = match.group(1)
    if (prefix, number) not in _EXEMPT and not _CHECK[prefix](number):
        return None
    return prefix, number


def official_numbers(country: str | None, vat: str | None,
                     registered_as: str | None) -> set[tuple[str, str]]:
    """The (VAT prefix, register number) pairs that surely name a company."""
    found = set()
    compact = _compact(vat)
    if compact[:2] in _BY_PREFIX:
        found.add(_checked(compact[:2], _BY_PREFIX[compact[:2]][1], compact[2:]))
    if country in _COUNTRIES:
        prefix, _, register = _COUNTRIES[country]
        found.add(_checked(prefix, register, _compact(registered_as)))
    return found - {None}


def _slip(a: str, b: str) -> bool:
    """Two strokes of the keys apart: digits swapped, or one too many here
    and one too few there (Olympus Iberia: 980047471 and 980474710). One
    mistyped number in ten still passes its check."""
    return Levenshtein.distance(a, b, score_cutoff=2) <= 2


def contradiction(numbers: Iterable[tuple[str, str]]) -> tuple[str, str, str] | None:
    """(prefix, one, another): two numbers of one country that cannot be one
    company's. None where there is nothing to hold against it."""
    by_prefix: dict[str, set[str]] = defaultdict(set)
    for prefix, number in numbers:
        by_prefix[prefix].add(number)
    for prefix in sorted(by_prefix):
        held = sorted(by_prefix[prefix])
        for i, one in enumerate(held):
            for another in held[i + 1:]:
                if not _slip(one, another):
                    return prefix, one, another
    return None


GRAPH = "dq_same_as_classes"
_DROP = "CALL gds.graph.drop($graph, false) YIELD graphName RETURN graphName"
_PROJECT = (
    "MATCH (a:Company)-[:SAME_AS]->(b:Company) "
    "WITH gds.graph.project($graph, a, b, {}, {undirectedRelationshipTypes: ['*']}) AS g "
    "RETURN g.nodeCount AS nodes")
#: The members that may have an official number of the countries compared.
_MEMBERS = (
    "CALL gds.wcc.stream($graph) YIELD nodeId, componentId "
    "WITH componentId AS class, gds.util.asNode(nodeId) AS c "
    "WHERE left(c.vat, 2) IN $prefixes OR (c.country IN $countries "
    "AND c.registered_as IS NOT NULL) "
    "RETURN class, c.name AS name, c.country AS country, c.vat AS vat, "
    "c.registered_as AS registered_as")
#: With an LEI: GLEIF gave the register number, a notice the VAT. A national
#: register that gives both (121,000 Portuguese companies) cannot disagree
#: with itself, and would hide the others.
_NODES = (
    "MATCH (c:Company) WHERE c.vat STARTS WITH $prefix AND c.registered_as IS NOT NULL "
    "AND c.lei IS NOT NULL "
    "RETURN c.name AS name, c.country AS country, c.vat AS vat, c.registered_as AS registered_as")


def _result(checked: int, bad: list[str]) -> dict[str, Any]:
    return {"total": checked, "hits": len(bad), "detail": "; ".join(sorted(bad)[:3])}


def _name(row: Mapping[str, Any]) -> str:
    return str(row["name"] or "?")


def judge_classes(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Of the classes with two members that surely have a number: how many
    hold two companies."""
    members: dict[Any, list[tuple[str, set]]] = defaultdict(list)
    for row in rows:
        numbers = official_numbers(row["country"], row["vat"], row["registered_as"])
        if numbers:
            members[row["class"]].append((_name(row), numbers))
    checked, bad = 0, []
    for held in members.values():
        if len(held) < 2:
            continue
        checked += 1
        found = contradiction(set().union(*(numbers for _, numbers in held)))
        if found:
            prefix, *pair = found
            names = [next(n for n, numbers in held if (prefix, x) in numbers) for x in pair]
            bad.append(f"{names[0]} ({prefix} {pair[0]}) = {names[1]} ({pair[1]})")
    return _result(checked, bad)


def judge_nodes(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Of the companies with a VAT and a register number: how many carry two
    companies'."""
    checked, bad = 0, []
    for row in rows:
        vat = official_numbers(None, row["vat"], None)
        register = official_numbers(row["country"], None, row["registered_as"])
        if not vat or not register or {p for p, _ in vat} != {p for p, _ in register}:
            continue
        checked += 1
        if contradiction(vat | register):
            bad.append(_name(row))
    return _result(checked, bad)


def same_as_classes(client, query) -> dict[str, Any]:
    """``judge_classes`` over the graph. Its classes are the connected parts
    of SAME_AS, found in memory by the graph library: following the edges
    from each company would not end within prod's 90 s."""
    with client.session() as session:
        session.run(_DROP, graph=GRAPH).consume()
        try:
            session.run(query(_PROJECT), graph=GRAPH).consume()
            return judge_classes(session.run(
                query(_MEMBERS), graph=GRAPH, countries=sorted(_COUNTRIES),
                prefixes=sorted(_BY_PREFIX)))
        finally:
            session.run(_DROP, graph=GRAPH).consume()


def company_nodes(client, query) -> dict[str, Any]:
    """``judge_nodes`` over the graph, a country at a time (the VAT index)."""
    with client.session() as session:
        return judge_nodes(row for prefix in sorted(_BY_PREFIX)
                           for row in session.run(query(_NODES), prefix=prefix))
