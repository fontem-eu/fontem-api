"""
Country Events API Router
=========================
The dated events a country's timeline marks, each from a published dataset
and returned with its source, so a page can say where every mark comes
from:

  armed_conflict      an episode of a UCDP/PRIO armed conflict the
                      country's government was a party to: a primary
                      party on side A or B, or a government supporting a
                      side with troops (load_conflicts)
  territorial_change  a change of the Correlates of War Territorial Change
                      data set the country gained or lost territory in
                      (load_conflicts)
  sanctions           the acts of an EU sanctions regime concerning the
                      country, adopted on one day: the regime's basic acts,
                      or the acts amending, implementing, renewing or
                      correcting them (materialize_legal_acts, from the EU
                      Sanctions Map and the CELLAR mirror)

``prominent`` says which events a chart marks; the rest are for a list.
A conflict episode is prominent where the country's years in it include
an interstate year or a year of war (1,000 battle-related deaths or
more). A day of sanctions acts is prominent when it established the
regime or amended one of its basic acts by Council regulation, which is
how the EU changes the measures themselves; implementing acts (listings),
renewals and corrections are not. A territorial change is prominent when
the data set codes it a conquest, annexation, secession or unification,
fought over, or an independence; a cession without fighting (most are
border adjustments of a few km²) is for the list.

A conflict's event is dated by the episode's start, UCDP's date for when
it reached 25 battle-related deaths in a year, when the country took part
from its first year; a government that joined later is dated by the year
it joined, the finest the dataset records.
"""
from __future__ import annotations

from typing import Any

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter

from src.api.routers.countries import _cached, _normalise
from src.data.graph.neo4j_client import Neo4jClient

router = APIRouter(prefix="/countries", tags=["countries"])

SOURCES = {
    "ucdp": {
        "name": "UCDP/PRIO Armed Conflict Dataset",
        "publisher": "Uppsala Conflict Data Program",
        "licence": "CC BY 4.0",
        "url": "https://ucdp.uu.se/downloads/",
    },
    "cow": {
        "name": "Correlates of War Territorial Change, v6",
        "publisher": "Correlates of War Project",
        "citation": "Tir, Schafer, Diehl and Goertz (1998), Territorial Changes, "
                    "1816-1996: Procedures and Data, Conflict Management and "
                    "Peace Science 16:89-97",
        "url": "https://correlatesofwar.org/data-sets/territorial-change/",
    },
    "eu_sanctions": {
        "name": "EU Sanctions Map and EUR-Lex",
        "publisher": "European Commission; Publications Office of the European Union",
        "url": "https://www.sanctionsmap.eu",
    },
}

_ROLES = {"ON_SIDE_A": ("A", True), "ON_SIDE_B": ("B", True),
          "SUPPORTS_SIDE_A": ("A", False), "SUPPORTS_SIDE_B": ("B", False)}

_CONFLICTS = (
    "MATCH (c:ArmedConflict)-[r:ON_SIDE_A|ON_SIDE_B|SUPPORTS_SIDE_A|SUPPORTS_SIDE_B]"
    "->(:Country {code: $code}) "
    "RETURN c.conflict_id AS id, c.side_a AS side_a, c.side_b AS side_b, "
    "c.location AS location, c.territory_name AS territory, "
    "c.incompatibility AS incompatibility, c.years AS years, "
    "c.intensity_levels AS intensity, c.conflict_types AS types, "
    "c.side_a_names AS side_a_names, c.side_b_names AS side_b_names, "
    "c.episode_starts AS starts, c.episode_start_precisions AS start_precisions, "
    "c.episode_ends AS ends, c.version AS version, "
    "type(r) AS role, r.name AS party, r.years AS role_years")

_CHANGES = (
    "MATCH (t:TerritorialChange)-[r:GAINED_BY|LOST_BY]->(:Country {code: $code}) "
    "RETURN t {.*} AS t, type(r) AS role")

_SANCTIONS = (
    "MATCH (s:SanctionsRegime)-[:CONCERNS]->(:Country {code: $code}) "
    "MATCH (s)-[:ESTABLISHED_BY]->(b:LegalAct) "
    "OPTIONAL MATCH (a:LegalAct)-[l:AMENDS|BASED_ON|EXTENDS_VALIDITY_OF"
    "|EXTENDS_APPLICATION_OF|CORRECTS]->(b) "
    "WITH s, b, collect(CASE WHEN a IS NULL THEN NULL ELSE "
    "  {celex: a.celex, date: a.date_document, in_force: a.date_entry_into_force, "
    "   type: a.resource_type, author: a.author, title: a.title_en, eli: a.eli, "
    "   relation: type(l)} END) AS linked "
    "RETURN s.regime_id AS regime, s.title AS title, s.url AS url, "
    "s.adopted_by AS adopted_by, "
    "{celex: b.celex, date: b.date_document, in_force: b.date_entry_into_force, "
    " type: b.resource_type, author: b.author, title: b.title_en, eli: b.eli} AS basic, "
    "linked")


# ── Armed conflicts ───────────────────────────────────────────────────


def _episode_years(years: list[int], start: str, end: str) -> list[int]:
    first = int(start[:4])
    last = int(end[:4]) if end else max(years)
    return [y for y in years if first <= y <= last]


def _sides(row: dict) -> dict[int, tuple[str, str]]:
    """Each year's primary parties; the newest year's for a conflict loaded
    before the loader carried them."""
    names = list(zip(row.get("side_a_names") or [], row.get("side_b_names") or []))
    if len(names) != len(row["years"]):
        names = [(row["side_a"], row["side_b"])] * len(row["years"])
    return dict(zip(row["years"], names))


def conflict_events(rows: list[dict]) -> list[dict[str, Any]]:
    """One event per conflict episode and role the country had in it, its
    sides named as of the country's first year in it: side B of a long
    intrastate episode is whoever fought that year."""
    events = []
    for row in rows:
        side, primary = _ROLES[row["role"]]
        kind = dict(zip(row["years"], zip(row["intensity"], row["types"])))
        sides = _sides(row)
        for start, precision, end in zip(row["starts"], row["start_precisions"], row["ends"]):
            episode = _episode_years(row["years"], start, end)
            taking_part = sorted(set(episode) & set(row["role_years"]))
            if not taking_part:
                continue
            from_start = taking_part[0] == episode[0]
            events.append({
                "kind": "armed_conflict",
                "date": start if from_start else str(taking_part[0]),
                "precision": precision if from_start else None,
                "end_date": end or None,
                "conflict_id": row["id"],
                "side_a": sides[taking_part[0]][0], "side_b": sides[taking_part[0]][1],
                "location": row["location"], "territory": row["territory"],
                "incompatibility": row["incompatibility"],
                "side": side, "primary": primary, "party": row["party"],
                "years": taking_part,
                "interstate": any(kind[y][1] == 2 for y in taking_part),
                "war": any(kind[y][0] == 2 for y in taking_part),
                "prominent": any(kind[y][1] == 2 or kind[y][0] == 2 for y in taking_part),
                "url": f"https://ucdp.uu.se/conflict/{row['id']}",
                "source": "ucdp", "version": row["version"],
            })
    return events


# ── Territorial changes ───────────────────────────────────────────────


#: COW procedures a chart marks: conquest, annexation, secession,
#: unification. Cession (3) and mandated territory (6) only when fought over
#: or an independence.
_MARKED_PROCEDURES = {1, 2, 4, 5}


def change_events(rows: list[dict]) -> list[dict[str, Any]]:
    events = []
    for row in rows:
        t = row["t"]
        gained = row["role"] == "GAINED_BY"
        month = t.get("month")
        events.append({
            "kind": "territorial_change",
            "date": f"{t['year']}-{month:02d}" if month else str(t["year"]),
            "change_id": t["change_id"],
            "role": "gainer" if gained else "loser",
            "other": t.get("loser") if gained else t.get("gainer"),
            "other_name": t.get("loser_name") if gained else t.get("gainer_name"),
            "procedure": t.get("procedure"),
            "area_km2": t.get("area_km2"), "population": t.get("population"),
            "independence": t.get("independence"),
            "military_conflict": t.get("military_conflict"),
            "prominent": bool(t.get("procedure") in _MARKED_PROCEDURES
                              or t.get("military_conflict") or t.get("independence")),
            "source": "cow", "version": t.get("version"),
        })
    return events


# ── Sanctions ─────────────────────────────────────────────────────────


def act_url(act: dict) -> str:
    """The act's ELI, which resolves to EUR-Lex; its CELEX page otherwise."""
    return act.get("eli") or (
        f"https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:{act['celex']}")


def act_kind(act: dict, relations: set[str]) -> str:
    """What an act does to the regime, from CDM's links and the act's type."""
    if "ESTABLISHED" in relations:
        return "established"
    if "EXTENDS_VALIDITY_OF" in relations:
        return "renewed"
    if "CORRECTS" in relations:
        return "corrected"
    if "AMENDS" in relations and not (act.get("type") or "").endswith("_IMPL"):
        return "amended"
    return "implementing"


def _changes_measures(act: dict) -> bool:
    return act["kind"] == "established" or (
        act["kind"] == "amended" and act.get("type") == "REG")


def sanctions_events(rows: list[dict]) -> list[dict[str, Any]]:
    """One event per regime and day, its acts listed."""
    regimes: dict[int, dict] = {}
    for row in rows:
        reg = regimes.setdefault(row["regime"], {
            "title": row["title"], "url": row["url"],
            "adopted_by": row["adopted_by"], "acts": {}})
        for act, relation in [(row["basic"], "ESTABLISHED")] + [
                (a, a["relation"]) for a in row["linked"] if a]:
            entry = reg["acts"].setdefault(act["celex"], {**act, "relations": set()})
            entry["relations"].add(relation)
    events = []
    for regime_id, reg in regimes.items():
        by_day: dict[str, list[dict]] = {}
        for act in reg["acts"].values():
            if not act.get("date"):
                continue
            relations = act.pop("relations")
            act.pop("relation", None)
            act["kind"] = act_kind(act, relations)
            act["url"] = act_url(act)
            by_day.setdefault(act["date"], []).append(act)
        for day, acts in by_day.items():
            acts.sort(key=lambda a: a["celex"])
            kinds: dict[str, int] = {}
            for act in acts:
                kinds[act["kind"]] = kinds.get(act["kind"], 0) + 1
            events.append({
                "kind": "sanctions", "date": day,
                "regime_id": regime_id, "regime": reg["title"],
                "regime_url": reg["url"], "adopted_by": reg["adopted_by"],
                "acts": acts, "counts": kinds,
                "prominent": any(_changes_measures(a) for a in acts),
                "source": "eu_sanctions",
            })
    return events


@router.get("/{code}/events", responses={
    422: {"description": "the country code is not alpha-3"}})
@inject
def country_events(code: str, *, neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """Armed conflicts, territorial changes and EU sanctions concerning the
    country, oldest first, with the datasets they come from."""
    code = _normalise(code)

    def compute():
        with neo4j.session() as session:
            conflicts = session.run(_CONFLICTS, code=code).data()
            changes = session.run(_CHANGES, code=code).data()
            sanctions = session.run(_SANCTIONS, code=code).data()
        events = conflict_events(conflicts) + change_events(changes) + sanctions_events(sanctions)
        events.sort(key=lambda e: (e["date"], e["kind"]))
        used = {e["source"] for e in events}
        return {"code": code, "events": events,
                "sources": {k: v for k, v in SOURCES.items() if k in used}}
    return _cached(("events", code), compute)
