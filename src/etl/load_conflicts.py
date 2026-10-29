"""Armed conflicts and territorial changes, the sourced events a country's
timeline marks.

Two published datasets, each cited on every event it yields:

  UCDP/PRIO Armed Conflict Dataset (Uppsala Conflict Data Program, CC BY
  4.0): every armed conflict since 1946 with at least 25 battle-related
  deaths in a year, one row per conflict and year. Released once a year;
  the monthly run reads UCDP's downloads page and loads the newest
  release, so a new one is picked up within a month of publication.
  -> UpsertArmedConflict, one per conflict, keyed by UCDP's conflict_id.

  Correlates of War Territorial Change v6 (Tir, Schafer, Diehl and Goertz
  1998; hosted by Steven V. Miller, Clemson University): territory changing
  hands between states since 1816, by conquest, annexation, cession,
  secession, unification or mandate. A static release, verified against
  its checksum. -> UpsertTerritorialChange, keyed by the change number.

Both identify states by numeric codes, Gleditsch-Ward (UCDP) and COW, and
the graph by ISO 3166 alpha-3. The crosswalk is the countrycode project's
codelist (Arel-Bundock, Enevoldsen and Yetman 2018), pinned to a commit:

  - A UCDP government is resolved by its name, which UCDP writes as
    "Government of <current name> (<former name>)": the current name is
    matched against the codelist's English name patterns. Codes cannot be
    used directly: UCDP lists a side's names and codes in different
    orders, and the codelist gives Gleditsch-Ward 678 to the Yemen Arab
    Republic, which has no ISO code, while UCDP uses 678 for Yemen today.
    A government whose state no longer exists (South Vietnam,
    Czechoslovakia) matches no ISO code and gets no country.
  - A COW gainer or loser is resolved by its COW code through the
    codelist; a code without an ISO code (a former state, a colony) gets
    no country.

Armed groups are named in each conflict's sides but are not countries.

A country the events name that the graph does not hold yet (Monaco is in
no trade data: Eurostat counts it with France) is created first, as an
UpsertTaxonomyCode labelled with the codelist's English name, in a batch
of its own ahead of the events. Otherwise the sink would stub it from an
edge, keyed by code alone, and the taxonomy node a later loader writes
would be a second Monaco.

Each source runs as its own cron job, so each has its own run record and
freshness monitor: etl-ucdp-conflicts (--source ucdp) and
etl-cow-territorial-changes (--source cow).

Usage:
    python -m src.etl.load_conflicts --source ucdp   # newest UCDP release
    python -m src.etl.load_conflicts --source cow    # COW Territorial Change v6
    python -m src.etl.load_conflicts --dry-run       # both, parse and report only
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import logging
import os
import re
import sys
import uuid
import zipfile
from collections import defaultdict
from dataclasses import dataclass

from fontem_event_schemas import builders
from fontem_events import EventLog
from neo4j import GraphDatabase

from src.etl._http_retry import get_with_retry
from src.etl.data_description import DataDescription

DESCRIPTION = DataDescription(
    producer="load_conflicts",
    label="Armed Conflicts and Territorial Changes",
    theme="geography",
    summary=(
        "Wars and other armed conflicts between governments and their "
        "opponents since 1946, and territory changing hands between states "
        "since 1816, with the countries on each side."
    ),
    entities=("ArmedConflict", "TerritorialChange", "Country"),
    coverage=(
        "Armed conflicts are those of the UCDP/PRIO Armed Conflict Dataset: "
        "a contested incompatibility over government or territory in which "
        "armed force between two parties, at least one of them a "
        "government, causes at least 25 battle-related deaths in a calendar "
        "year, from 1946 to the newest UCDP release (one a year, covering "
        "the year before). Years under 25 deaths are not recorded, so a "
        "conflict's gaps are not peace, and fighting that never reached "
        "the threshold, or an occupation without fighting, is absent. The "
        "governments on each side are linked to their countries, both the "
        "primary parties and the governments supporting one with troops; "
        "armed groups are named but are not countries. Territorial changes "
        "are those of the Correlates of War Territorial Change data set v6, "
        "1816 to 2015, dated to the month at best, with a change in a war "
        "dated by the treaty that confirmed it; nothing after 2015 is in "
        "it. States that no longer exist (the Soviet Union aside, which both datasets "
        "carry as Russia) have no country."
    ),
    upstream=(
        "Uppsala Conflict Data Program (UCDP/PRIO Armed Conflict Dataset); "
        "Correlates of War Project (Territorial Change, v6); countrycode "
        "codelist for the country codes"
    ),
    update_freq="monthly check; UCDP releases yearly",
    answers=(
        "Which armed conflicts has Russia been a party to since 1991",
        "When did the current phase of the war between Russia and Ukraine begin",
        "Which governments sent troops to support a side in the war in Yemen",
        "Which territorial changes involved Ukraine",
    ),
    use=("The armed conflicts and territorial changes marked on country timelines, with the "
         "countries on each side. UCDP's newest release and the COW data set are read monthly, "
         "each by its own job, through the event log into the graph; the codelist turns their "
         "country codes and names into ISO codes."),
    references=(
        {
            "name": "UCDP/PRIO Armed Conflict Dataset, version 26.1",
            "publisher": ("Uppsala Conflict Data Program (UCDP), Department of Peace and Conflict"
                          " Research, Uppsala University, with the Peace Research Institute Oslo "
                          "(PRIO)"),
            "maintainer": "Therese Pettersson (compiler of version 26.1)",
            "url": "https://ucdp.uu.se/downloads/",
            "licence": "CC BY 4.0",
            "licence_url": "https://creativecommons.org/licenses/by/4.0/",
            "citation": ("Shawn Davies, Therése Pettersson, Magnus Öberg, Organized violence "
                         "1989–2025, and violent political protests, Journal of Peace Research, "
                         "2026. https://doi.org/10.1093/jopres/xjag046. Gleditsch, Nils Petter, "
                         "Peter Wallensteen, Mikael Eriksson, Margareta Sollenberg, and Håvard "
                         "Strand (2002) Armed Conflict 1946-2001: A New Dataset. Journal of Peace"
                         " Research 39(5)."),
        },
        {
            "name": "Territorial Change, v6 (1816–2018)",
            "publisher": "The Correlates of War Project",
            "maintainer": "Steven V. Miller, Clemson University (host, COW Data Hosting Program)",
            "url": "https://correlatesofwar.org/data-sets/territorial-change/",
            "licence": ("COW data may be used provided it is properly cited and access is not "
                        "charged for"),
            "licence_url": "https://correlatesofwar.org/faq/",
            "citation": ("Tir, Jaroslav, Philip Schafer, Paul Diehl, and Gary Goertz. 1998. "
                         "“Territorial Changes, 1816-1996: Procedures and Data”, Conflict "
                         "Management and Peace Science 16:89-97."),
        },
        {
            "name": "countrycode codelist",
            "publisher": "Vincent Arel-Bundock, Nils Enevoldsen and CJ Yetman",
            "maintainer": "Vincent Arel-Bundock",
            "url": "https://vincentarelbundock.github.io/countrycode/",
            "licence": "GPL-3",
            "licence_url": "https://github.com/vincentarelbundock/countrycode/blob/main/r/LICENSE",
            "citation": ("Arel-Bundock, Vincent, Nils Enevoldsen, and CJ Yetman, (2018). "
                         "countrycode: An R package to convert country names and country codes. "
                         "Journal of Open Source Software, 3(28), 848, "
                         "https://doi.org/10.21105/joss.00848"),
        },
    ),
)

logger = logging.getLogger(__name__)

PRODUCER = "load_conflicts"
DOMAIN = "conflicts"
ID = "http://data.fontem.eu/id"

UCDP_DOWNLOADS = "https://ucdp.uu.se/downloads/"
_ACD_LINK = re.compile(
    r"https://ucdp\.uu\.se/downloads/ucdpprio/ucdp-prio-acd-(\d+)-csv\.zip")
COW_TC_URL = "https://correlatesofwar.org/wp-content/uploads/terr-changes-v6.zip"
COW_TC_SHA256 = "849341106d5536d0ded0c83a0fedf76e107161fd4d6e84b58c3e02a00729600e"
#: The release the pinned file is. A row's own `version` column is the
#: release that added or last changed that row, not the data set's.
COW_TC_VERSION = "6"
CODELIST_URL = (
    "https://raw.githubusercontent.com/vincentarelbundock/countrycode/"
    "9546912ab023a6445cbe7b5620f5103446d84e52/dictionary/"
    "codelist_without_cldr.csv")
CODELIST_SHA256 = "e7b7da2fc7d0195c72bac7ebed102ce391d4e31618595c68ad2f22a43bbfbde7"

_GOVERNMENT = "Government of "
# Splits "Government of Australia, Government of Austria" without cutting
# a name that has a comma of its own.
_PARTIES = re.compile(r",\s*(?=Government of )")
_FORMER_NAME = re.compile(r"\s*\(.*\)\s*$")
_SIDES = (("A", True, "side_a", "gwno_a"), ("A", False, "side_a_2nd", "gwno_a_2nd"),
          ("B", True, "side_b", "gwno_b"), ("B", False, "side_b_2nd", "gwno_b_2nd"))


class SourceError(RuntimeError):
    """A source answered with something other than what was pinned."""


def _get(url: str) -> bytes:
    resp = get_with_retry(url, timeout=120, follow_redirects=True)
    resp.raise_for_status()
    return resp.content


def _verified(content: bytes, sha256: str, url: str) -> bytes:
    actual = hashlib.sha256(content).hexdigest()
    if actual != sha256:
        raise SourceError(f"{url}: sha256 {actual}, pinned {sha256}")
    return content


def newest_acd(downloads_html: str) -> str:
    """The CSV zip of the newest Armed Conflict Dataset release linked from
    UCDP's downloads page ('261' is release 26.1)."""
    found = {m.group(0): int(m.group(1)) for m in _ACD_LINK.finditer(downloads_html)}
    if not found:
        raise SourceError("UCDP downloads page links no ucdp-prio-acd CSV")
    return max(found, key=found.get)


def _csv_rows(zipped: bytes, suffix: str) -> list[dict]:
    with zipfile.ZipFile(io.BytesIO(zipped)) as zf:
        name = next(n for n in zf.namelist() if n.lower().endswith(suffix))
        text = zf.read(name).decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


# ── Country codes ─────────────────────────────────────────────────────


@dataclass
class Crosswalk:
    """The countrycode codelist: name patterns, COW and Gleditsch-Ward
    codes to alpha-3."""
    patterns: list[tuple[re.Pattern, str]]
    by_cow: dict[int, str]
    cow_names: dict[int, str]
    by_gw: dict[int, str]
    names: dict[str, str]

    @classmethod
    def from_csv(cls, text: str) -> "Crosswalk":
        patterns, by_cow, cow_names, by_gw, names = [], {}, {}, {}, {}
        for row in csv.DictReader(io.StringIO(text)):
            iso = row.get("iso3c") or ""
            if iso and row.get("country.name.en"):
                names[iso] = row["country.name.en"]
            if row.get("country.name.en.regex"):
                patterns.append((re.compile(row["country.name.en.regex"], re.I), iso))
            if row.get("cown"):
                code = int(row["cown"])
                cow_names[code] = row.get("cow.name") or row["country.name.en"]
                if iso:
                    by_cow[code] = iso
            if row.get("gwn") and iso:
                by_gw[int(row["gwn"])] = iso
        return cls(patterns, by_cow, cow_names, by_gw, names)

    def government(self, name: str) -> str | None:
        """Alpha-3 of a UCDP government, by its current name; None unless
        exactly one country with an ISO code matches."""
        if not name.startswith(_GOVERNMENT):
            return None
        current = _FORMER_NAME.sub("", name[len(_GOVERNMENT):].strip())
        isos = {iso for pattern, iso in self.patterns if pattern.search(current)}
        if len(isos) != 1 or "" in isos:
            return None
        return isos.pop()

    def cow(self, code: int | None) -> str | None:
        return self.by_cow.get(code) if code is not None else None


# ── UCDP ──────────────────────────────────────────────────────────────


def _int(value: str) -> int | None:
    value = (value or "").strip()
    return int(value) if value and value.lstrip("-").isdigit() else None


def _gw_codes(row: dict, column: str) -> list[int]:
    return [int(c) for c in re.split(r"\s*,\s*", row[column] or "") if c.strip()]


def conflict_payloads(rows: list[dict], crosswalk: Crosswalk) -> tuple[list[dict], dict]:
    """One UpsertArmedConflict per conflict of the release, and counts of
    the governments resolved and not."""
    by_conflict: dict[int, list[dict]] = defaultdict(list)
    for row in rows:
        by_conflict[int(row["conflict_id"])].append(row)
    stats = {"conflicts": 0, "governments": 0, "unresolved": defaultdict(int)}
    payloads = []
    for cid, years in sorted(by_conflict.items()):
        years.sort(key=lambda r: int(r["year"]))
        payloads.append(_conflict(cid, years, crosswalk, stats))
        stats["conflicts"] += 1
    stats["unresolved"] = dict(stats["unresolved"])
    return payloads, stats


def _episodes(years: list[dict]) -> list[dict]:
    """An episode per distinct start_date2, ended by the row that has
    ep_end = 1."""
    episodes: dict[str, dict] = {}
    for r in years:
        start = r["start_date2"]
        ep = episodes.setdefault(start, {
            "start_date": start, "start_precision": _int(r["start_prec2"]),
            "end_date": None, "end_precision": None})
        if r["ep_end"].strip() == "1" and r["ep_end_date"]:
            ep["end_date"] = r["ep_end_date"]
            ep["end_precision"] = _int(r["ep_end_prec"])
    return list(episodes.values())


def _participants(years: list[dict], crosswalk: Crosswalk, stats: dict) -> list[dict]:
    """Every government on either side, keyed by country and role, with
    the years it had that role. The Gleditsch-Ward code goes with it when
    one of the side's codes agrees with the country."""
    roles: dict[tuple, dict] = {}
    for r in years:
        year = int(r["year"])
        for side, primary, names_col, codes_col in _SIDES:
            codes = _gw_codes(r, codes_col)
            for name in _PARTIES.split(r[names_col] or ""):
                name = name.strip()
                if not name.startswith(_GOVERNMENT):
                    continue
                iso = crosswalk.government(name)
                if iso is None:
                    stats["unresolved"][name] += 1
                    continue
                part = roles.setdefault((iso, side, primary), {
                    "country": iso, "side": side, "primary": primary,
                    "name": name, "gwno": _gw_for(iso, codes, crosswalk.by_gw),
                    "years": set()})
                part["years"].add(year)
    stats["governments"] += len(roles)
    return [{**p, "years": sorted(p["years"])} for p in roles.values()]


def _gw_for(iso: str, codes: list[int], by_gw: dict[int, str]) -> int | None:
    """The side's Gleditsch-Ward code that the codelist gives this
    country, if exactly one does (Yemen's 678 has none: the codelist gives
    it to the Yemen Arab Republic)."""
    matching = [c for c in codes if by_gw.get(c) == iso]
    return matching[0] if len(matching) == 1 else None


def _conflict(cid: int, years: list[dict], crosswalk: Crosswalk, stats: dict) -> dict:
    last = years[-1]
    return builders.upsert_armed_conflict(
        conflict_id=cid, location=last["location"],
        side_a=last["side_a"], side_b=last["side_b"],
        incompatibility=int(last["incompatibility"]),
        territory_name=last["territory_name"] or None,
        region=last["region"] or None,
        start_date=years[0]["start_date"] or None,
        start_precision=_int(years[0]["start_prec"]),
        years={int(r["year"]): (int(r["intensity_level"]), int(r["type_of_conflict"]),
                                r["side_a"], r["side_b"])
               for r in years},
        episodes=_episodes(years),
        participants=_participants(years, crosswalk, stats),
        version=last["version"], source="ucdp-prio-acd")


# ── COW ───────────────────────────────────────────────────────────────


def _known(value: str) -> str | None:
    """COW marks missing values -9 (and '.' for an unknown population)."""
    value = (value or "").strip()
    return None if value in ("", ".", "-9", "-9.00") else value


def change_payloads(rows: list[dict], crosswalk: Crosswalk) -> list[dict]:
    """One UpsertTerritorialChange per change of the data set."""
    out = []
    for r in rows:
        gainer, loser = _int(r["gainer"]), _int(r["loser"])
        month, procedure = _known(r["month"]), _known(r["procedur"])
        area, pop, portion = _known(r["area"]), _known(r["pop"]), _known(r["portion"])
        entity = _known(r["entity"])
        out.append(builders.upsert_territorial_change(
            change_id=int(r["number"]), year=int(r["year"]), version=COW_TC_VERSION,
            month=int(month) if month else None,
            procedure=int(procedure) if procedure else None,
            gainer=crosswalk.cow(gainer), gainer_code=gainer,
            gainer_name=crosswalk.cow_names.get(gainer),
            loser=crosswalk.cow(loser), loser_code=loser,
            loser_name=crosswalk.cow_names.get(loser),
            entity_code=int(entity) if entity else None,
            area_km2=float(area) if area else None,
            population=int(float(pop)) if pop else None,
            whole_unit=(portion == "1") if portion else None,
            independence=r["indep"].strip() == "1",
            military_conflict=r["conflict"].strip() == "1",
            source="cow-territorial-change"))
    return out


# ── Run ───────────────────────────────────────────────────────────────


SOURCES = ("ucdp", "cow")


def referenced_countries(conflicts: list[dict], changes: list[dict]) -> set[str]:
    """Every alpha-3 an event links to."""
    codes = {p["country"] for c in conflicts for p in c["participants"]}
    codes |= {c[side] for c in changes for side in ("gainer", "loser") if c.get(side)}
    return codes


def graph_countries(driver) -> set[str]:
    """Country codes the graph holds as real nodes, stubs left out: a stub
    is keyed by code alone and a taxonomy upsert would not land on it."""
    with driver.session() as session:
        return {r["code"] for r in session.run(
            "MATCH (c:Country) WHERE c._stub IS NULL RETURN c.code AS code")}


def country_events(codes: set[str], crosswalk: Crosswalk) -> list[dict]:
    """UpsertTaxonomyCode for countries the graph lacks, labelled with the
    codelist's English name."""
    return [builders.upsert_taxonomy_code(
                system="country", code=code, label=crosswalk.names.get(code, code),
                label_lang="en", level=0)
            for code in sorted(codes)]


def emit(log: EventLog, countries: list[dict], conflicts: list[dict],
         changes: list[dict]) -> None:
    """The missing countries in a batch of their own, so their nodes exist
    before an edge looks for them; then the events, each replacing its
    record whole."""
    if countries:
        with log.batch(uuid.uuid4(), producer=PRODUCER) as out:
            for p in countries:
                out.upsert("UpsertTaxonomyCode", domain=DOMAIN, payload=p,
                           iri=f"{ID}/Country/{p['code']}")
    with log.batch(uuid.uuid4(), producer=PRODUCER, chunk=500) as out:
        for p in conflicts:
            out.upsert("UpsertArmedConflict", domain=DOMAIN, payload=p,
                       iri=f"{ID}/ArmedConflict/{p['conflict_id']}")
        for p in changes:
            out.upsert("UpsertTerritorialChange", domain=DOMAIN, payload=p,
                       iri=f"{ID}/TerritorialChange/{p['change_id']}")


@dataclass
class Loaded:
    """What a run fetched and parsed."""
    crosswalk: Crosswalk
    conflicts: list[dict]
    changes: list[dict]
    stats: dict


def load(sources=SOURCES) -> Loaded:
    """Fetch and parse the named sources; return the payloads and a summary."""
    crosswalk = Crosswalk.from_csv(_verified(
        _get(CODELIST_URL), CODELIST_SHA256, CODELIST_URL).decode("utf-8"))
    conflicts, changes, stats = [], [], {}
    if "ucdp" in sources:
        acd_url = newest_acd(_get(UCDP_DOWNLOADS).decode("utf-8", "replace"))
        conflicts, stats = conflict_payloads(_csv_rows(_get(acd_url), ".csv"), crosswalk)
        stats["acd"] = acd_url
        logger.info("UCDP %s: %d conflicts, %d government roles; unresolved "
                    "governments: %s", acd_url, stats["conflicts"],
                    stats["governments"], stats["unresolved"] or "none")
    if "cow" in sources:
        tc = _verified(_get(COW_TC_URL), COW_TC_SHA256, COW_TC_URL)
        changes = change_payloads(_csv_rows(tc, "tc2018.csv"), crosswalk)
        stats.update(changes=len(changes), changes_without_country=sum(
            1 for c in changes if not (c.get("gainer") or c.get("loser"))))
        logger.info("COW: %d territorial changes, %d with no ISO country on "
                    "either side", stats["changes"], stats["changes_without_country"])
    return Loaded(crosswalk, conflicts, changes, stats)


def main(argv=None) -> int:
    """CLI entry point; returns the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", maxsplit=1)[0])
    parser.add_argument("--source", choices=SOURCES, action="append",
                        help="load this source only (repeatable); default both")
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch and parse, report, emit nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    run = load(tuple(args.source or SOURCES))
    if args.dry_run:
        return 0
    driver = GraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USER", "neo4j"), os.environ["NEO4J_PASSWORD"]))
    try:
        missing = referenced_countries(run.conflicts, run.changes) - graph_countries(driver)
    finally:
        driver.close()
    if missing:
        logger.info("countries new to the graph: %s", ", ".join(sorted(missing)))
    log = EventLog.from_env()
    try:
        emit(log, country_events(missing, run.crosswalk), run.conflicts, run.changes)
    finally:
        log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
