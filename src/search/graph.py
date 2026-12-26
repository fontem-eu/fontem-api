"""The graph's engine: Neo4j full-text indexes, ranked by connectedness.

One index per kind of thing people look for, over its name or title in every
language the graph holds. A query goes to all of them at once, each in its
own session.

For each kind:

1. The index hands back its best CANDIDATES by its own text score.
2. Those are weighted by how connected they are, read from the node's live
   relationship counts (prod, 2026-12-14: 5,000 companies with their counts
   in 4–20 ms warm, 40–150 ms cold), and the best KEEP go on.
3. Each is returned with its texts, and for a company or a public body with
   every record SAME_AS joins it to: a match on any of their names is a match
   for the entity, and its importance is theirs together.

scoring.py then scores them against the other stores' hits.
"""
from __future__ import annotations

import logging
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable

from neo4j import READ_ACCESS, Query
from neo4j.exceptions import DriverError, Neo4jError

from src.api.parliament_texts import title_of
from src.data.graph._value_quality import canonical_predicate, trusted_value
from src.search.model import Filters, Found, Hit
from src.search.scoring import NEAR_BOOST, Near, contract_importance
from src.search.text import Term, Text

logger = logging.getLogger(__name__)

#: The languages a text is stored in, as ``<property>_<lang>``.
LANGUAGES = ("bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr", "ga", "hr", "hu",
             "it", "lt", "lv", "mt", "nl", "pl", "pt", "ro", "sk", "sl", "sv")

#: Candidates the index hands back per kind, and what goes on to be scored.
CANDIDATES = 5_000
KEEP = 60
#: Where a filter cannot be asked of the index and is applied after it:
#: enough that what passes is among them.
CANDIDATES_FILTERED = 20_000
#: A date filter wider than this many years is applied after the index.
MAX_YEARS = 30
#: Matches are counted up to here; more read as "this many or more".
COUNT_CAP = 10_000
#: Fewer matches for every word than this, and any of the words will do.
ENOUGH = 10

#: A match in a translation, or in a longer text about the entity, is worth
#: less than one in its own name.
TRANSLATED, ALIAS, BODY = 0.97, 0.95, 0.5

#: Relationships that say something about an entity's place in the world
#: (entity_ranks.RANK_TYPES). Two kinds read fewer.
_LINKS = ("AWARDED_TO", "AWARDED", "BID_ON", "LISTED_AS", "SUBSIDIARY_OF", "REPORTED",
          "FILED_BY", "SANCTIONED", "HAS_WIKI", "OWNS", "DIRECTS", "DIRECTOR_OF")


#: The kind that finds other kinds' entities, by their names on Wikidata.
WIKIDATA = "wikidata"
DESCRIBES = frozenset({"company", "authority", "eu_lobbying"})


def _links(node: str, types: tuple[str, ...] = _LINKS) -> str:
    return " + ".join(f"log(1 + COUNT {{ ({node})-[:{t}]-() }})" for t in types)


def _languages_of(prop: str) -> tuple[str, ...]:
    """``prop`` in each language, English first, where there is no original."""
    return (f"{prop}_en", *(f"{prop}_{lang}" for lang in LANGUAGES if lang != "en"))


def _in_languages(prop: str) -> tuple[str, ...]:
    return (prop, *(f"{prop}_{lang}" for lang in LANGUAGES))


@dataclass(frozen=True)
class Kind:  # pylint: disable=too-many-instance-attributes
    """One kind of result, and how the graph holds it."""
    type: str
    label: str
    key: str
    index: str
    #: The properties its index covers: names and titles, then longer texts.
    names: tuple[str, ...]
    body: tuple[str, ...] = ()
    #: Whether its names are words, which have forms, or people's names.
    inflects: bool = True
    #: The properties the filters read, indexed with the texts so a filter is
    #: part of the lookup instead of a second pass over its matches: 7.2M
    #: contracts, "hospital" in one region since 2024, 2.5 s after the index.
    country_in: str | None = None
    nuts_in: str | None = None
    date_in: str | None = None
    #: Cypher for a candidate ``n``.
    importance: str = "0.0"
    where: str = ""
    nuts: str = "null"
    sector: str = "null"
    #: Extra columns, ``name: expression``, for the card.
    extra: tuple[tuple[str, str], ...] = ()
    #: SAME_AS joins its records.
    clustered: bool = False
    #: For a kind that only finds another: the way from it, ``n``, to ``t``,
    #: that kind's type, and what its texts are worth as a name of it.
    leads: str = ""
    to: str = ""
    worth: float = 1.0
    shape: Callable[["Kind", dict], Hit] = field(default=None, repr=False)  # type: ignore

    @property
    def texts(self) -> tuple[str, ...]:
        """The properties a query's words are looked for in."""
        return self.names + self.body

    @property
    def country(self) -> str:
        """Cypher for the country a card shows."""
        return f"n.{self.country_in}" if self.country_in else "null"

    @property
    def date(self) -> str:
        """Cypher for its date."""
        return f"n.{self.date_in}" if self.date_in else "null"

    @property
    def indexed(self) -> tuple[str, ...]:
        """Everything its index covers: the texts, and what the filters read."""
        return self.texts + tuple(
            p for p in (self.country_in, self.nuts_in, self.date_in) if p)

    def create_index(self) -> str:
        """The statement that creates its index."""
        each = ", ".join(f"n.{p}" for p in self.indexed)
        return (f"CREATE FULLTEXT INDEX {self.index} IF NOT EXISTS FOR (n:{self.label}) "
                f"ON EACH [{each}] OPTIONS {{indexConfig: "
                "{`fulltext.analyzer`: 'standard-folding'}}")


# ── From a row to a hit ────────────────────────────────────────────────

def _flat(value: Any) -> list[str]:
    if not value:
        return []
    return [v for v in value if v] if isinstance(value, list) else [value]


def _texts(kind: Kind, node: dict) -> list[Text]:
    """A node's own texts, weighted by what they are."""
    out = []
    for prop in kind.names:
        if prop == kind.names[0]:
            worth = 1.0
        else:
            worth = ALIAS if prop == "aliases" else TRANSLATED
        out += [Text(v, worth, kind.inflects) for v in _flat(node.get(prop))]
    for prop in kind.body:
        out += [Text(v, BODY) for v in _flat(node.get(prop))]
    return out


def _hit(kind: Kind, row: dict) -> Hit:
    node = row["node"]
    title = next((v for p in kind.names for v in _flat(node.get(p))), "")
    return Hit(
        type=kind.type, id=row["id"], title=title, texts=_texts(kind, node),
        importance=row["importance"] or 0.0, country=row.get("country"),
        nuts=row.get("nuts"), date=row.get("date"),
        members=frozenset({f"{kind.type}:{row['id']}"}),
        titles={p[-2:]: node[p] for p in kind.names if p[-3:-2] == "_" and p[-2:] in LANGUAGES
                and node.get(p)},
    )


def _lobbyist(kind: Kind, row: dict) -> Hit:
    """A register entry: one with the company records it is filed under."""
    hit = _hit(kind, row)
    hit.members |= {f"company:{g}" for g in row["node"].get("filed_by") or () if g}
    return hit


def _organisation(kind: Kind, row: dict) -> Hit:
    """A company or a public body, with every record it is joined to."""
    hit = _hit(kind, row)
    members = [m for m in row.get("members") or [] if m.get("id")]
    hit.subtitle = row["node"].get("city") or ""
    if len(members) < 2:
        hit.other_names = _flat(row["node"].get("aliases"))[:3]
        return hit
    hit.members = frozenset(f"{m['type']}:{m['id']}" for m in members)
    hit.importance = _together(members)
    if kind.type == "company":
        _shown_as_public_body(hit, members)
    named = {hit.title.casefold()}
    for text in _names(members):
        if text.value.casefold() not in named:
            named.add(text.value.casefold())
            hit.texts.append(text)
            hit.other_names.append(text.value)
    hit.other_names = hit.other_names[:3]
    return hit


def _together(members: list[dict]) -> float:
    """The importance of an entity's records as one: relationship by
    relationship, so two of them on Wikidata is still one thing known."""
    return sum(math.log1p(sum(counts)) for counts in zip(*(m["links"] for m in members)))


def _shown_as_public_body(hit: Hit, members: list[dict]) -> None:
    """A public body the Recovery Fund lists as a company is SAME_AS its
    :Authority, and the two are a public body (fontem/gitops#765)."""
    bodies = [m for m in members if m["type"] == "authority" and m.get("name")]
    if bodies:
        body = max(bodies, key=lambda m: sum(m["links"]))
        hit.type, hit.id, hit.title = "authority", body["id"], body["name"]
        hit.nuts = hit.nuts or body.get("nuts")


def _names(members: list[dict]) -> list[Text]:
    """What an entity's records are called, aliases after the name."""
    return [text for m in members for text in (
        *(Text(name) for name in _flat([m.get("name")])),
        *(Text(alias, ALIAS) for alias in _flat(m.get("aliases"))))]


def _contract(kind: Kind, row: dict) -> Hit:
    """A contract; one a national register and TED both publish is TED's."""
    hit = _hit(kind, row)
    twin = row.get("twin")
    if twin:
        hit.members |= {f"contract:{twin}"}
        hit.id = twin
    # One contract published again is the same title by the same buyer.
    if row.get("buyer"):
        hit.members |= {f"again:{row['buyer']}:{' '.join(hit.title.casefold().split())}"}
    value = row.get("value_eur")
    hit.importance = contract_importance(value)
    hit.meta = {"value_eur": value, "cpv": row["node"].get("cpv"),
                "authority_id": row.get("buyer")}
    return hit


def _legal_act(kind: Kind, row: dict) -> Hit:
    hit = _hit(kind, row)
    return describe_act(hit, row["node"].get("doc_type"), row["node"].get("in_force") == "true",
                        row["node"].get("eli"))


EURLEX = "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:{celex}"


def describe_act(hit: Hit, doc_type: str | None, in_force: bool, eli: str | None) -> Hit:
    """A legal act's card, the same from either store."""
    doc_type = doc_type or "Legal act"
    hit.subtitle = ", ".join(p for p in (doc_type, hit.date) if p)
    hit.context = f"CELEX {hit.id}"
    hit.meta = {"celex": hit.id, "eli": eli, "doc_type": doc_type, "in_force": in_force,
                "eurlex_url": EURLEX.format(celex=hit.id)}
    return hit


def _sanctioned(kind: Kind, row: dict) -> Hit:
    hit = _hit(kind, row)
    node = row["node"]
    hit.subtitle = node.get("subject_type") or ""
    hit.context = node.get("sanction_regime") or ""
    hit.other_names = [n for n in _flat(node.get("aliases")) if n != hit.title][:3]
    hit.meta = {k: node.get(k) for k in ("eu_reference", "legal_basis", "sanction_regime")
                if node.get(k)}
    return hit


def _fund(kind: Kind, row: dict) -> Hit:
    """An investment fund: its city, and the names it also goes by."""
    hit = _hit(kind, row)
    node = row["node"]
    hit.subtitle = node.get("city") or ""
    hit.context = node.get("fund_type") or node.get("legal_form") or ""
    hit.other_names = [n for n in _flat(node.get("aliases")) if n != hit.title][:3]
    return hit


def _venue(kind: Kind, row: dict) -> Hit:
    """A trading venue: its MIC, city and kind of market."""
    hit = _hit(kind, row)
    node = row["node"]
    hit.subtitle = ", ".join(p for p in (node.get("city"), node.get("market_category")) if p)
    hit.context = f"MIC {hit.id}"
    hit.meta = {k: node.get(k) for k in ("mic", "operating_mic", "market_category", "status")
                if node.get(k)}
    return hit


def _described(kind: Kind, row: dict) -> Hit:
    """The entity a Wikidata item describes, found by the item's names."""
    labels = [Text(v, ALIAS) for p in kind.names for v in _flat(row["node"].get(p))]
    linked = [m for m in row["linked"] if m and m.get("id") and m.get("name")]
    shown = max(linked, key=lambda m: (m["type"] == "authority", sum(m["links"])), default=None)
    if shown is None:
        return Hit(type=WIKIDATA, id=row["id"], title="", texts=[])
    return Hit(
        type=shown["type"], id=shown["id"], title=shown["name"],
        texts=[*labels, *(Text(m["name"]) for m in linked)],
        importance=_together(linked), country=shown.get("country"),
        nuts=shown.get("nuts"), meta={"qid": row["id"]},
        members=frozenset(f"{m['type']}:{m['id']}" for m in linked),
    )


#: What a politician's card says of them.
POLITICIAN_FIELDS = ("group", "group_name", "party", "party_name", "role", "is_member",
                     "in_office")


def _politician(kind: Kind, row: dict) -> Hit:
    hit = _hit(kind, row)
    hit.meta = {k: row["node"].get(k) for k in POLITICIAN_FIELDS
                if row["node"].get(k) is not None}
    return hit


def _debate(kind: Kind, row: dict) -> Hit:
    """A debate, by its title without the number it had on the agenda."""
    hit = _titled(_hit(kind, row), row["node"])
    hit.meta = {"speeches": row["node"].get("speeches"), "report_id": row["node"].get("report_id")}
    return hit


def _procedure(kind: Kind, row: dict) -> Hit:
    """A legislative procedure: a proposal and every vote on it."""
    hit = _titled(_hit(kind, row), row["node"])
    label = row["node"].get("label") or ""
    hit.texts.append(Text(label))
    hit.context = label
    hit.meta = {"label": label, "votes": row["node"].get("votes")}
    return hit


def _titled(hit: Hit, node: dict) -> Hit:
    """``hit`` under its titles as the site shows them (parliament_texts)."""
    hit.titles = {lang: title_of(node, lang) for lang in hit.titles}
    hit.title = title_of(node, "en") or hit.title
    hit.texts = [Text(hit.title), *(Text(t, TRANSLATED) for t in hit.titles.values() if t)]
    return hit


def _found_by(kind: Kind, row: dict) -> Hit:
    """The debate a speech was made in, the procedure a vote was on: their own
    card, found by the speech's or the vote's words."""
    target = BY_TYPE[kind.to]
    hit = target.shape(target, row)
    for found in row["found"]:
        speaker = found.get("speaker_name")
        for text in dict.fromkeys(v for p in kind.names for v in _flat(found.get(p))):
            hit.texts.append(Text(text, kind.worth))
            if speaker:
                hit.said_by[text] = speaker
    return hit


def _petition(kind: Kind, row: dict) -> Hit:
    hit = _hit(kind, row)
    hit.meta = {k: row["node"].get(k) for k in ("status", "total_supporters")
                if row["node"].get(k) is not None}
    return hit


# ── The kinds ──────────────────────────────────────────────────────────

_COMPANY_NUTS = "[(n)-[:LOCATED_IN]->(r:NUTSRegion) WHERE r.level = 3 | r.code][0]"
#: How much an act weighs. One Parliament and Council adopted together is law
#: people know by name (the GDPR); the thousands of decisions and implementing
#: regulations around it mention the same words. One that only amends another
#: opens with it: "… of 13 March 2024 amending Regulation …". A corrigendum
#: adds nothing of its own.
#: Read at the start: an implementing act names the law it implements further
#: on, in the same words.
_LAW = ("left(n.title_en, 100) CONTAINS 'of the European Parliament and of the Council'"
        " AND NOT n.title_en STARTS WITH 'Commission' AND NOT n.title_en STARTS WITH 'Council'")
_AMENDS = r"n.title_en =~ '(?s).{0,160}Council of \\d+ \\w+ \\d{4}\\s+(amending|repealing).*'"
ACT_WEIGHT = ("CASE WHEN n.celex CONTAINS '(' THEN 0.0"
              " WHEN NOT coalesce(n.in_force, '') = 'true' THEN 0.7"
              f" WHEN {_LAW} AND NOT {_AMENDS} THEN 8.0"
              " WHEN n.doc_type IN ['Regulation', 'Directive'] THEN 2.0 ELSE 1.1 END")

#: The city a card shows under an organisation's name.
_CITY = (("city", "n.city"),)

KINDS: tuple[Kind, ...] = (
    Kind("company", "Company", "gmr_id", "search_company", ("name", "aliases"),
         importance=f"{_links('n')} + log(1 + COUNT {{ (n)-[:SAME_AS]-() }})",
         country_in="country", nuts=_COMPANY_NUTS, extra=_CITY,
         clustered=True, shape=_organisation),
    Kind("authority", "Authority", "authority_id", "search_authority", _in_languages("name"),
         importance=f"{_links('n')} + log(1 + COUNT {{ (n)-[:SAME_AS]-() }})",
         country_in="country", nuts_in="nuts", nuts="n.nuts", sector="n.authority_type",
         extra=_CITY, clustered=True, shape=_organisation),
    # People national registers name: a name and a country, never the id
    # number or the birth date the register publishes.
    Kind("person", "Person", "gmr_id", "search_person", ("name", "aliases"),
         inflects=False,
         importance=_links("n", ("OWNS", "DIRECTS", "DIRECTOR_OF", "SANCTIONED")),
         country_in="country", shape=_hit),
    # Who speaks and votes in the European Parliament. Being in office is what
    # makes one matter among namesakes, speeches or none.
    Kind("politician", "Politician", "person_id", "search_politician", ("name",),
         inflects=False,
         importance="2.0 + log(1 + COUNT { (n)<-[:SPOKEN_BY]-() })",
         country_in="country",
         extra=(*((p, f"n.{p}") for p in POLITICIAN_FIELDS if p != "in_office"),
                ("in_office", "n.is_member AND last(n.mandate_ends) = ''")),
         shape=_politician),
    Kind("contract", "Contract", "contract_key", "search_contract", _in_languages("title"),
         importance=f"log(1 + coalesce({trusted_value('n')}, 0.0) / 1e6)",
         where=f"({canonical_predicate('n')} OR coalesce(n.covered, false))",
         country_in="country", nuts_in="nuts", nuts="n.nuts", date_in="publication_date",
         sector="left(n.cpv, 2)",
         extra=(("cpv", "n.cpv"),), shape=_contract),
    Kind("eu_cohesion", "CohesionProject", "disclosure_id", "search_cohesion",
         _in_languages("title"), ("detail_description",),
         importance="log(1 + coalesce(n.detail_total_budget, 0.0) / 1e6)",
         country_in="detail_country", nuts_in="detail_nuts_code", nuts="n.detail_nuts_code",
         shape=_hit),
    # A registrant is its own record since 2026-12 (fontem-api load_eu_lobbying), and that
    # record the consolidator's lobbying lane links to the company it is: the entry and the
    # company are one result, on the company's card (service.merge).
    Kind("eu_lobbying", "Lobbyist", "disclosure_id", "search_lobbyist",
         ("detail_name", "detail_name_latin", "detail_acronym"), _in_languages("detail_goals"),
         importance=_links("n", ("FILED_BY", "HAS_WIKI"))
         + " + log(1 + coalesce(n.detail_ep_passes, 0))",
         country_in="detail_country_iso",
         extra=(("filed_by", "[(n)-[:FILED_BY]->(c:Company) | c.gmr_id]"),), shape=_lobbyist),
    Kind("petition", "Petition", "petition_id", "search_petition", _in_languages("title"),
         _in_languages("objectives"),
         importance="log(1 + coalesce(toInteger(n.total_supporters), 0) / 10000)",
         date_in="registration_date",
         extra=(("status", "n.status"), ("total_supporters", "n.total_supporters")),
         shape=_petition),
    Kind("sanction", "SanctionedEntity", "entity_id", "search_sanction", ("name", "aliases"),
         # Being on the EU's list is what makes it matter, links or none.
         importance="3.0 + " + _links("n", ("SANCTIONED",)), inflects=False,
         country_in="nationality",
         date_in="designation_date", sector="n.sanction_regime",
         extra=tuple((p, f"n.{p}") for p in
                     ("subject_type", "sanction_regime", "eu_reference", "legal_basis")),
         shape=_sanctioned),
    Kind("legislation", "LegalAct", "celex", "search_legal_act",
         _languages_of("title"),
         importance=ACT_WEIGHT, date_in="date_document", sector="n.doc_type",
         extra=tuple((p, f"n.{p}") for p in ("doc_type", "in_force", "eli")), shape=_legal_act),
    # The European Parliament. A debate is what was said in it as well, and a
    # procedure the votes on it: those lead to it instead of being results of
    # their own, a hundred for one debate.
    Kind("debate", "Debate", "debate_id", "search_debate", _languages_of("title"),
         importance="1.0 + log(1 + COUNT { (n)<-[:MADE_IN]-() })",
         # Order of business, approval of the minutes: items nobody spoke to.
         where="EXISTS { (n)<-[:MADE_IN]-() }", date_in="sitting_date",
         extra=(("report_id", "n.report_id"),
                ("speeches", "COUNT { (n)<-[:MADE_IN]-() }")), shape=_debate),
    Kind("speech", "Speech", "speech_id", "search_speech", ("text", "text_en"),
         date_in="sitting_date", extra=(("speaker_name", "n.speaker_name"),),
         leads="(n)-[:MADE_IN]->(t:Debate)", to="debate", worth=BODY, shape=_found_by),
    Kind("procedure", "LegislativeProcedure", "process_id", "search_procedure",
         ("label", *_languages_of("title")),
         importance="log(1 + COUNT { (n)<-[:ABOUT]-(:ParliamentVote) })"
         " + COUNT { (n)-[:PRODUCED]->() } * 2.0",
         extra=(("votes", "COUNT { (n)<-[:ABOUT]-(:ParliamentVote) }"),), shape=_procedure),
    # A vote goes by the name people know, where the procedure's own title is
    # "Amending Regulation (EU) 2023/956 as regards …".
    Kind("vote", "ParliamentVote", "vote_id", "search_vote", _languages_of("title"),
         date_in="sitting_date", leads="(n)-[:ABOUT]->(t:LegislativeProcedure)",
         to="procedure", worth=TRANSLATED, shape=_found_by),
    # An investment fund GLEIF registers (an ETF, a UCITS sub-fund). Listed,
    # owned and managed ones first: a bare registration matters least.
    Kind("fund", "InvestmentFund", "gmr_id", "search_fund", ("name", "aliases"),
         inflects=False,
         importance=_links("n", ("LISTED_AS", "OWNS", "DIRECTOR_OF", "DIRECTS")),
         country_in="country", extra=_CITY, shape=_fund),
    # A trading venue (ISO 10383), by its name, acronym or MIC; the ones
    # most traded on first.
    Kind("venue", "Venue", "mic", "search_venue", ("name", "acronym", "mic"),
         inflects=False, importance="1.0 + log(1 + COUNT { (n)<-[:TRADED_ON]-() })",
         country_in="country", shape=_venue),
    # What Wikidata calls the entity an item describes: a way to find the
    # entity, not a result of its own.
    Kind(WIKIDATA, "WikidataItem", "qid", "search_wikidata_names",
         # "mul" is Wikidata's for the same name in every language.
         ("label_en", "label_mul", *(f"label_{x}" for x in LANGUAGES if x != "en")),
         importance="COUNT { (n)<-[:HAS_WIKI]-() } * 1.0", shape=_described),
)

BY_TYPE = {kind.type: kind for kind in KINDS}


#: Indexes this engine no longer reads. "IF NOT EXISTS" goes by the name, so a
#: kind that gains a property needs an index of a new name; the old goes here.
RETIRED_INDEXES = ("search_wikidata",)


def index_statements() -> list[str]:
    """The indexes this engine reads (graph_schema creates them at startup)."""
    return [*(kind.create_index() for kind in KINDS),
            *(f"DROP INDEX {name} IF EXISTS" for name in RETIRED_INDEXES)]


def expected_indexes() -> dict[str, frozenset[str]]:
    """Index name -> the properties it has to cover, for the check that they do."""
    return {kind.index: frozenset(kind.indexed) for kind in KINDS}


# ── The queries ────────────────────────────────────────────────────────

def lucene(kind: Kind, terms: list[Term], filters: Filters, *, every: bool) -> str:
    """The query for ``kind``'s index: the words, and the filters it holds."""
    clauses = []
    for term in terms:
        forms = term.forms
        if term.script:
            # In its own language's field or an original's, nowhere else; and
            # a Greek word is asked for in so many spellings that all of a
            # petition's fields would pass Lucene's limit of 1,024 clauses.
            fields = [p for p in kind.texts
                      if p[-2:] == term.script or p[-3:-2] != "_" or p[-2:] not in LANGUAGES]
            forms = [f"{prop}:{form}" for prop in fields for form in forms]
        elif term.code:
            forms = [f"{prop}:{form}" for prop in kind.texts for form in forms]
        clauses.append(("+" if every else "") + "(" + " ".join(forms) + ")")
    asked = " ".join(clauses)
    facets = _indexed_filters(kind, filters)
    return f"+({asked}) {' '.join(facets)}" if facets else asked


def _indexed_filters(kind: Kind, filters: Filters) -> list[str]:
    """The filters the index answers, as Lucene clauses."""
    out = []
    if filters.country and kind.country_in:
        out.append(f"+{kind.country_in}:{filters.country.lower()}")
    if filters.nuts and kind.nuts_in:
        inside = f"{kind.nuts_in}:{filters.nuts.lower()}*"
        # A whole country: also what is coded with the country alone.
        if filters.nuts_country and kind.country_in:
            inside = f"({inside} {kind.country_in}:{filters.nuts_country.lower()})"
        out.append("+" + inside)
    if years := _years(kind, filters):
        out.append(f"+{kind.date_in}:({' '.join(years)})")
    return out


def _years(kind: Kind, filters: Filters) -> list[str]:
    """The years a date filter spans: "2024-03-01" is indexed as 2024, 03, 01."""
    if not kind.date_in or not filters.date_from:
        return []
    first = int(filters.date_from[:4])
    last = int((filters.date_to or f"{date.today().year + 1}")[:4])
    return [str(y) for y in range(first, last + 1)] if last - first < MAX_YEARS else []


def _conditions(kind: Kind, filters: Filters) -> list[str]:
    """What is left for Cypher to check."""
    out = [kind.where] if kind.where else []
    if filters.country and not kind.country_in:
        out.append("false")
    if filters.nuts and not kind.nuts_in:
        # A company's region is the one it is LOCATED_IN.
        inside = f"{kind.nuts} STARTS WITH $nuts"
        out.append(f"({inside} OR {kind.country} = $nuts_country)"
                   if filters.nuts_country else inside)
    if filters.sector:
        out.append(f"{kind.sector} = $sector")
    if filters.date_from:
        out.append(f"{kind.date} >= $date_from")
    if filters.date_to:
        out.append(f"{kind.date} <= $date_to")
    return out


#: Every record of the entity ``n`` is one of, with its links counted.
_MEMBERS = """
CALL (n) {
  WITH n WHERE EXISTS { (n)-[:SAME_AS]-() }
  CALL apoc.path.subgraphNodes(n, {relationshipFilter: 'SAME_AS', maxLevel: 4, limit: 60})
  YIELD node AS m
  WITH m WHERE m:Company OR m:Authority
  RETURN collect({
    type: CASE WHEN m:Authority THEN 'authority' ELSE 'company' END,
    id: coalesce(m.authority_id, m.gmr_id), name: m.name, aliases: m.aliases, nuts: m.nuts,
    links: [%s]}) AS members
}
""" % ", ".join(f"COUNT {{ (m)-[:{t}]-() }}" for t in _LINKS)


#: The lift for the reader's region, as scoring.Near gives it.
_NEAR = (f"CASE WHEN left(%s, 5) IN $near3 THEN {1 + NEAR_BOOST['level3']}"
         f" WHEN left(%s, 4) IN $near2 THEN {1 + NEAR_BOOST['level2']}"
         f" WHEN left(%s, 3) IN $near1 THEN {1 + NEAR_BOOST['level1']} ELSE 1.0 END")


def candidates_query(kind: Kind, filters: Filters, *, near: bool = False) -> str:
    """The best KEEP matches of ``kind``, with what their card and score need.
    ``near``: those of the reader's country, the closest to their region first."""
    lift = f" * ({_NEAR % ((kind.nuts,) * 3)})" if near else ""
    if kind.leads:
        return _leading_query(kind, filters)
    where = _conditions(kind, filters)
    columns = ", ".join(f".{p}" for p in kind.texts)
    extra = "".join(f", {name}: {expr}" for name, expr in kind.extra)
    tail = ""
    if kind.type == "contract":
        tail = (f", {trusted_value('n')} AS value_eur,"
                " [(n)-[:COVERED_BY]->(t:Contract) | coalesce(t.ted_notice_id, t.contract_key)][0]"
                " AS twin,"
                " [(a:Authority)-[:AWARDED]->(n) | a.authority_id][0] AS buyer")
    # A contract goes by its TED notice, or its register's key where it has none.
    elif kind.type == WIKIDATA:
        tail = (", [(n)<-[:HAS_WIKI]-(m) WHERE m:Company OR m:Authority OR m:Lobbyist | {"
                "type: CASE WHEN m:Authority THEN 'authority' WHEN m:Lobbyist THEN 'eu_lobbying'"
                " ELSE 'company' END, id: coalesce(m.authority_id, m.disclosure_id, m.gmr_id),"
                " name: coalesce(m.name, m.detail_name), nuts: m.nuts,"
                " country: coalesce(m.country, m.detail_country_iso), links: ["
                + ", ".join(f"COUNT {{ (m)-[:{t}]-() }}" for t in _LINKS) + "]}][..20] AS linked")
    key = "coalesce(n.ted_notice_id, n.contract_key)" if kind.type == "contract" \
        else f"n.{kind.key}"
    return (
        f"CALL db.index.fulltext.queryNodes('{kind.index}', $ft, {{limit: $candidates}}) "
        "YIELD node AS n, score\n"
        + (f"WITH n, score WHERE {' AND '.join(where)}\n" if where else "")
        + f"WITH n, score, {kind.importance} AS importance\n"
        f"ORDER BY score * (1 + importance / 2){lift} DESC LIMIT $keep\n"
        + (_MEMBERS if kind.clustered else "")
        + f"RETURN {key} AS id, importance, {kind.country} AS country, {kind.nuts} AS nuts, "
        f"{kind.date} AS date, n{{{columns}{extra}}} AS node"
        + (", members" if kind.clustered else "") + tail
    )


#: Speeches or votes kept per debate or procedure: the best is what its score
#: is made of, the next is there in case the reader's words are in two.
_FOUND = 2


def _leading_query(kind: Kind, filters: Filters) -> str:
    """The best KEEP of the kind ``kind`` leads to, each with the texts that
    found it. The same columns as that kind's own query, and ``found``."""
    target = BY_TYPE[kind.to]
    where = _conditions(kind, filters)
    columns = ", ".join(f".{p}" for p in kind.names)
    extra = "".join(f", {name}: {expr}" for name, expr in kind.extra)
    shown = ", ".join(f".{p}" for p in target.texts)
    card = "".join(f", {name}: {expr}" for name, expr in target.extra)
    return (
        f"CALL db.index.fulltext.queryNodes('{kind.index}', $ft, {{limit: $candidates}}) "
        "YIELD node AS n, score\n"
        + (f"WITH n, score WHERE {' AND '.join(where)}\n" if where else "")
        + f"MATCH {kind.leads}\n"
        "WITH t, n, score ORDER BY score DESC\n"
        # Texts are read for the ones kept only: a speech is a page of it.
        f"WITH t AS n, collect(n)[..{_FOUND}] AS best, max(score) AS score\n"
        f"WITH n, best, score, {target.importance} AS importance\n"
        "ORDER BY score * (1 + importance / 2) DESC LIMIT $keep\n"
        f"RETURN n.{target.key} AS id, importance, {target.country} AS country, "
        f"{target.nuts} AS nuts, {target.date} AS date, n{{{shown}{card}}} AS node, "
        f"[n IN best | n{{{columns}{extra}}}] AS found"
    )


def count_query(kind: Kind, filters: Filters) -> str:
    """How many of ``kind`` match, up to the cap."""
    where = _conditions(kind, filters)
    return (
        f"CALL db.index.fulltext.queryNodes('{kind.index}', $ft, {{limit: $candidates}}) "
        "YIELD node AS n\n"
        + (f"WITH n WHERE {' AND '.join(where)}\n" if where and filters.active else "")
        + "RETURN count(*) AS n"
    )


def _count_what_was_led_to(found: Found, kinds: set[str]) -> None:
    """A debate is counted whether its title matched or only a speech did."""
    for kind in kinds:
        if listed := len({h.id for h in found.hits if h.type == kind}):
            found.counts[kind] = max(listed, found.counts.get(kind, 0))


#: One pool for every search in the process: how many queries searches have
#: on the graph at once, whatever the traffic.
_POOL = ThreadPoolExecutor(max_workers=24, thread_name_prefix="search-graph")


class GraphEngine:  # pylint: disable=too-few-public-methods
    """Searches the graph, one query per kind, side by side."""

    def __init__(self, neo4j, timeout: float = 2.5) -> None:
        self._neo4j = neo4j
        self._timeout = timeout

    def search(self, terms: list[Term], types: list[str] | None, filters: Filters,
               keep: int = KEEP, near: Near | None = None) -> Found:
        """The best matches of each wanted kind."""
        wanted = [k for k in KINDS if types is None or k.type in types or k.to in types
                  or (k.type == WIKIDATA and DESCRIBES & set(types))]
        running = {k: _POOL.submit(self._kind, k, terms, filters, keep, near) for k in wanted}
        found = Found()
        for kind, future in running.items():
            try:
                hits, count = future.result(timeout=self._timeout * 2)
            except (Neo4jError, DriverError, TimeoutError) as exc:
                # One kind missing is said, not hidden: the page names it.
                logger.warning("search: %s did not answer: %s", kind.type, exc)
                found.partial.append(kind.type)
                continue
            if kind.type == WIKIDATA:
                # What an item describes may be of a kind nobody asked for.
                found.hits += [h for h in hits if types is None or h.type in types]
                continue
            found.hits += hits
            if count and not kind.leads:
                found.counts[kind.type] = count
        _count_what_was_led_to(found, {k.to for k in wanted if k.leads})
        return found

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _kind(self, kind: Kind, terms: list[Term], filters: Filters, keep: int,
              near: Near | None) -> tuple[list[Hit], int]:
        with self._neo4j.session(default_access_mode=READ_ACCESS) as session:
            asking = _Asking(session, kind, terms, filters, keep, self._timeout)
            every = True
            rows = asking.best(every=True)
            count = len(rows)
            if count < ENOUGH and len(terms) > 1:
                # Not every word is in one text ("school cleaning contracts"):
                # also what has any of them, and the score says how many. Those
                # that have them all stay, or a common word's best matches
                # would push them out; and they are what is counted.
                every = False
                rows += asking.best(every=False)
                count = count or len(rows)
            if count >= keep and not kind.leads:
                count = asking.count(every=every)
            if len(rows) >= keep and near and near.country and kind.country_in \
                    and not filters.country:
                rows += asking.near(near, every=every)
        hits = {row["id"]: kind.shape(kind, row) for row in reversed(rows) if row["id"]}
        return list(hits.values()), min(count, COUNT_CAP)


@dataclass(frozen=True)
class _Asking:
    """One kind's queries for one search, in one session."""
    session: Any
    kind: Kind
    terms: list[Term]
    filters: Filters
    keep: int
    timeout: float

    def _run(self, statement: str, asked: str, **params):
        f = self.filters
        after = f.active and _conditions(self.kind, f)
        given = {"keep": self.keep, "nuts": f.nuts, "nuts_country": f.nuts_country,
                 "sector": f.sector, "date_from": f.date_from, "date_to": f.date_to,
                 "candidates": CANDIDATES_FILTERED if after else CANDIDATES, **params}
        return self.session.run(Query(statement, timeout=self.timeout), ft=asked, **given)

    def best(self, *, every: bool) -> list[dict]:
        """The best matches for every word, or for any."""
        return self._run(candidates_query(self.kind, self.filters),
                         lucene(self.kind, self.terms, self.filters, every=every)).data()

    def count(self, *, every: bool) -> int:
        """How many match, up to the cap."""
        return self._run(count_query(self.kind, self.filters),
                         lucene(self.kind, self.terms, self.filters, every=every),
                         candidates=max(COUNT_CAP, CANDIDATES_FILTERED)
                         if self.filters.active else COUNT_CAP).single()["n"]

    def near(self, near: Near, *, every: bool) -> list[dict]:
        """The best matches of the reader's country. Of thousands, the best in
        Europe are not the reader's own; with these too, the score decides."""
        local = self.filters.within(near.country or "")
        return self._run(candidates_query(self.kind, self.filters, near=True),
                         lucene(self.kind, self.terms, local, every=every),
                         near3=list(near.level3), near2=list(near.level2),
                         near1=list(near.level1)).data()
