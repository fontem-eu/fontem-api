"""What the entity pages read beyond the profile endpoints that came first.

A company's page shows everything the graph knows about it on one page
(the owner's call, 2026-12-20). Besides its profile, contracts and
ownership, that is:

  filings     the regulated information it filed with France's AMF, from
              DILA's info-financière (``(:Disclosure)-[:FILED_BY]->``)
  listings    its securities and the venue each trades on
              (``LISTED_AS``, ``TRADED_ON``), and the venues it operates
              (``(:Venue)-[:OPERATED_BY]->``)
  sanctions   the EU sanctions list entries matched to it (``SANCTIONED``)

Those reads fold the company's ``SAME_AS`` twins as the ownership tab does
(src/data/graph/company_ownership.py): a filing filed by the LEI record
belongs on the register record's page too. An investment fund is read the
same way, by its gmr_id.

And the pages of the entities that had none: an investment fund, a trading
venue, a legal act and a sanctioned entity.
"""
from __future__ import annotations

from typing import Any

from src.api.parliament_texts import title_of
from src.data.graph.company_ownership import CLASS, _party

#: Rows per list at most; each answer says how many there are.
LIST_LIMIT = 200
#: Acts related to an act, per relation, at most.
RELATED_LIMIT = 100
#: Votes shown per procedure.
VOTES_PER_PROCEDURE = 20

FILINGS_SYSTEM = "fr-info-financiere"

#: What DILA writes for a subtype it has no English for.
_NO_TEXT = ("", "NULL")


def _title(alias: str) -> str:
    """Cypher for a title in ``$lang``, else English, else French."""
    return (f"coalesce({alias}['title_' + coalesce($lang, 'en')], {alias}.title_en, "
            f"{alias}.title_fr, {alias}.title_de, {alias}.title)")


def _act(alias: str) -> str:
    """Cypher for an act as a row of a list."""
    return (f"{{celex: {alias}.celex, title: {_title(alias)}, doc_type: {alias}.doc_type, "
            f"date: {alias}.date_document, in_force: {alias}.in_force}}")


def eurlex_url(celex: str, lang: str | None) -> str:
    """The act's text on EUR-Lex, in ``lang`` where EUR-Lex has it."""
    return (f"https://eur-lex.europa.eu/legal-content/{(lang or 'en').upper()}"
            f"/TXT/?uri=CELEX:{celex}")


def _identity(session, gmr_id: str) -> dict[str, Any] | None:
    """The company's or fund's identity class, or None if there is none."""
    cls = session.run(CLASS, gid=gmr_id).single()
    if cls is None or not cls["ids"]:
        return None
    return dict(cls)


# ── A company's filings ────────────────────────────────────────────────

_FILING_ROWS = """
MATCH (m) WHERE elementId(m) IN $ids
MATCH (d:Disclosure {system: $system})-[:FILED_BY]->(m)
WITH DISTINCT d
WITH d, CASE WHEN d.detail_subtype_en IS NULL OR d.detail_subtype_en IN $no_text
             THEN d.detail_subtype_fr ELSE d.detail_subtype_en END AS kind
"""

FILING_KINDS = _FILING_ROWS + """
RETURN kind, CASE WHEN $lang = 'fr' THEN coalesce(d.detail_subtype_fr, kind) ELSE kind END
       AS label, count(*) AS count
ORDER BY count DESC, kind
"""

FILINGS = _FILING_ROWS + """
WITH d, kind WHERE $kind IS NULL OR kind = $kind
ORDER BY d.filed_date DESC, d.disclosure_id DESC
WITH collect({id: d.disclosure_id, date: d.filed_date, kind: kind,
              kind_label: CASE WHEN $lang = 'fr' THEN coalesce(d.detail_subtype_fr, kind)
                               ELSE kind END,
              category: CASE WHEN $lang = 'fr' THEN coalesce(d.detail_type_fr, d.detail_type_en)
                             ELSE coalesce(d.detail_type_en, d.detail_type_fr) END,
              title: d.title, title_lang: d.title_lang, url: d.url,
              format: d.detail_format, amends: d.detail_amends}) AS rows
RETURN size(rows) AS total, rows[$offset..$offset + $limit] AS rows
"""


def company_filings(session, gmr_id: str, *, kind: str | None = None,  # pylint: disable=too-many-arguments
                    lang: str | None = None,
                    limit: int = 20, offset: int = 0) -> dict[str, Any] | None:
    """The regulated information filed by the company (its twins included),
    newest first, and how many of each kind; None if there is no such
    company. ``kind`` narrows the list to one kind (its English name)."""
    cls = _identity(session, gmr_id)
    if cls is None:
        return None
    params = {"ids": cls["ids"], "system": FILINGS_SYSTEM, "no_text": list(_NO_TEXT),
              "lang": lang}
    kinds = [dict(r) for r in session.run(FILING_KINDS, **params).data()]
    page = session.run(FILINGS, kind=kind, limit=limit, offset=offset, **params).single()
    return {
        "gmr_id": gmr_id,
        "name": cls["name"],
        "source": {"name": "DILA info-financière (AMF regulated information)",
                   "url": "https://www.info-financiere.gouv.fr/"},
        "total": sum(k["count"] for k in kinds),
        "kinds": kinds,
        "kind": kind,
        "matching": page["total"] if page else 0,
        "items": page["rows"] if page else [],
        "limit": limit,
        "offset": offset,
    }


# ── A company's listings and the venues it operates ────────────────────

LISTINGS = f"""
MATCH (m) WHERE elementId(m) IN $ids
MATCH (m)-[:LISTED_AS]->(l:Listing)
WITH DISTINCT l
OPTIONAL MATCH (l)-[:TRADED_ON]->(v:Venue)
OPTIONAL MATCH (v)-[:OPERATED_BY]->(op)
WITH l, v, op
ORDER BY l.active DESC, l.isin, coalesce(v.mic, l.mic)
WITH collect({{isin: l.isin, ticker: l.ticker, currency: l.currency, active: l.active,
              mic: coalesce(v.mic, l.mic), venue: v.name, venue_country: v.country,
              venue_known: v IS NOT NULL,
              operator: CASE WHEN op IS NULL THEN null ELSE {_party("op")} END}}) AS rows
RETURN size(rows) AS total, rows[..$limit] AS rows
"""

OPERATED = """
MATCH (m) WHERE elementId(m) IN $ids
MATCH (v:Venue)-[:OPERATED_BY]->(m)
WITH DISTINCT v
RETURN v.mic AS mic, v.name AS name, v.acronym AS acronym, v.country AS country,
       v.market_category AS category, v.status AS status, v.level AS level,
       COUNT { (v)<-[:TRADED_ON]-() } AS listings
ORDER BY listings DESC, mic
"""

SANCTIONED = """
MATCH (m) WHERE elementId(m) IN $ids
MATCH (m)-[:SANCTIONED]-(s:SanctionedEntity)
WITH DISTINCT s
RETURN s.entity_id AS entity_id, s.name AS name, s.subject_type AS subject_type,
       s.sanction_regime AS regime, s.designation_date AS designated,
       s.eu_reference AS eu_reference
ORDER BY designated DESC, name
"""


def _distinct_listings(rows: list[dict]) -> list[dict]:
    """One row per security and venue: two sources' records of one listing
    (``Listing`` nodes joined by SAME_AS) read as one."""
    seen, out = set(), []
    for row in rows:
        key = (row.get("isin"), row.get("mic"), row.get("ticker"))
        if key not in seen:
            seen.add(key)
            out.append(row)
    return out


def company_market(session, gmr_id: str) -> dict[str, Any] | None:
    """The company's (or fund's) listings with their venues, the venues it
    operates and the sanctions entries matched to it; None if there is no
    such company."""
    cls = _identity(session, gmr_id)
    if cls is None:
        return None
    ids = cls["ids"]
    listed = session.run(LISTINGS, ids=ids, limit=LIST_LIMIT).single()
    return {
        "gmr_id": gmr_id,
        "name": cls["name"],
        "listings": {"total": listed["total"] if listed else 0,
                     "rows": _distinct_listings(listed["rows"] if listed else [])},
        "operated_venues": session.run(OPERATED, ids=ids).data(),
        "sanctions": session.run(SANCTIONED, ids=ids).data(),
    }


# ── An investment fund ─────────────────────────────────────────────────

FUND = """
MATCH (f:InvestmentFund {gmr_id: $gid})
RETURN f {.gmr_id, .name, .lei, .legal_form, .jurisdiction, .country, .city, .address,
          .postal_code, .region, .registration_status, .registered_at, .registered_as,
          .entity_creation_date, .entity_kind, .fund_type, .aliases, .active,
          .hq_address, .hq_city, .hq_country} AS fund,
       COLLECT { MATCH (f)-[:LOCATED_IN]->(r:NUTSRegion) RETURN r {.code, .name} } AS regions,
       COUNT { (f)-[:LISTED_AS]->() } AS listings,
       COUNT { (f)<-[:SUBSIDIARY_OF]-() } AS sub_funds,
       COUNT { (f)<-[:DIRECTOR_OF|DIRECTS]-() } AS directors
"""


def fund_profile(session, gmr_id: str) -> dict[str, Any] | None:
    """Who an investment fund is (GLEIF's record) and how much hangs off it;
    None if there is no such fund."""
    record = session.run(FUND, gid=gmr_id).single()
    if record is None:
        return None
    return {**record["fund"], "regions": record["regions"],
            "counts": {"listings": record["listings"], "sub_funds": record["sub_funds"],
                       "directors": record["directors"]}}


# ── A trading venue ────────────────────────────────────────────────────

VENUE = f"""
MATCH (v:Venue {{mic: $mic}})
OPTIONAL MATCH (v)-[:OPERATED_BY]->(op)
OPTIONAL MATCH (parent:Venue {{mic: v.operating_mic}}) WHERE v.operating_mic <> v.mic
RETURN v {{.mic, .name, .acronym, .operating_mic, .level, .market_category, .status,
          .country, .city, .website, .created, .updated, .expires, .comments,
          .operator_name, .operator_lei}} AS venue,
       CASE WHEN op IS NULL THEN null ELSE {_party("op")} END AS operator,
       CASE WHEN parent IS NULL THEN null ELSE parent {{.mic, .name}} END AS operating_venue,
       COUNT {{ (v)<-[:TRADED_ON]-() }} AS listings
"""

SEGMENTS = """
MATCH (s:Venue {operating_mic: $mic}) WHERE s.mic <> $mic
RETURN s.mic AS mic, s.name AS name, s.market_category AS category, s.status AS status,
       COUNT { (s)<-[:TRADED_ON]-() } AS listings
ORDER BY listings DESC, mic
"""

ISSUERS = f"""
MATCH (:Venue {{mic: $mic}})<-[:TRADED_ON]-(l:Listing)<-[:LISTED_AS]-(c)
WITH c, count(DISTINCT l) AS listings
ORDER BY listings DESC, c.name
WITH collect({{party: {_party("c")}, listings: listings}}) AS rows
RETURN size(rows) AS total, rows[$offset..$offset + $limit] AS rows
"""


def venue_profile(session, mic: str) -> dict[str, Any] | None:
    """A trading venue (ISO 10383): who operates it, the market it belongs
    to or its segments, and how many listings trade on it; None if the MIC
    is not one."""
    record = session.run(VENUE, mic=mic).single()
    if record is None:
        return None
    return {**record["venue"], "operator": record["operator"],
            "operating_venue": record["operating_venue"], "listings": record["listings"],
            "segments": session.run(SEGMENTS, mic=mic).data()}


def venue_issuers(session, mic: str, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """The companies and funds whose securities trade on the venue, those
    with the most listings there first."""
    record = session.run(ISSUERS, mic=mic, limit=limit, offset=offset).single()
    return {"mic": mic, "total": record["total"] if record else 0,
            "rows": record["rows"] if record else [], "limit": limit, "offset": offset}


# ── A legal act ────────────────────────────────────────────────────────

ACT = """
MATCH (a:LegalAct {celex: $celex})
RETURN a {.celex, .eli, .doc_type, .date_document, .date_entry_into_force, .in_force,
          .author, .resource_type} AS act,
       """ + _title("a") + """ AS title,
       a.title_en AS title_en
"""

#: Act-to-act relations as EUR-Lex states them, and the names of both ends.
RELATIONS = {
    "AMENDS": ("amends", "amended_by"),
    "BASED_ON": ("based_on", "basis_for"),
    "CORRECTS": ("corrects", "corrected_by"),
    "EXTENDS_VALIDITY_OF": ("extends_validity_of", "validity_extended_by"),
    "EXTENDS_APPLICATION_OF": ("extends_application_of", "application_extended_by"),
}

RELATED = f"""
MATCH (a:LegalAct {{celex: $celex}})-[r:{'|'.join(RELATIONS)}]-(o:LegalAct)
WITH type(r) AS rel, startNode(r) = a AS outgoing, o
ORDER BY o.date_document DESC, o.celex
WITH rel, outgoing, collect({_act("o")}) AS rows
RETURN rel, outgoing, size(rows) AS total, rows[..$limit] AS rows
"""

PROCEDURES = """
MATCH (p:LegislativeProcedure)-[:PRODUCED]->(:LegalAct {celex: $celex})
CALL (p) {
  MATCH (v:ParliamentVote)-[:ABOUT]->(p)
  WITH v ORDER BY v.sitting_date DESC, v.vote_id DESC
  RETURN collect({vote_id: v.vote_id, date: v.sitting_date, outcome: v.outcome,
                  final: v.final, votes_for: v.votes_for, votes_against: v.votes_against,
                  votes_abstention: v.votes_abstention,
                  title_en: v.title_en, title_lang: v['title_' + coalesce($lang, 'en')]})
         AS votes
}
RETURN p.process_id AS process_id, p.label AS label, p.stage AS stage,
       p.procedure_type AS procedure_type, p.title_en AS title_en,
       p['title_' + coalesce($lang, 'en')] AS title_lang,
       size(votes) AS vote_total, votes[..$votes] AS votes
ORDER BY process_id DESC
"""

FOLLOWERS = """
MATCH (l:Lobbyist)-[:FOLLOWS]->(:LegalAct {celex: $celex})
WITH l ORDER BY coalesce(l.detail_ep_passes, 0) DESC, l.detail_name
WITH collect({id: l.disclosure_id, name: coalesce(l.detail_name, l.title),
              country: l.detail_country_iso, category: l.detail_category}) AS rows
RETURN size(rows) AS total, rows[..$limit] AS rows
"""

DESIGNATED = """
MATCH (s:SanctionedEntity)-[:DESIGNATED_BY]->(:LegalAct {celex: $celex})
WITH s ORDER BY s.subject_type, s.name
WITH collect({entity_id: s.entity_id, name: s.name, subject_type: s.subject_type,
              regime: s.sanction_regime, nationality: s.nationality,
              designated: s.designation_date}) AS rows
RETURN size(rows) AS total, rows[..$limit] AS rows
"""

REGIMES = """
MATCH (g:SanctionsRegime)-[:ESTABLISHED_BY]->(:LegalAct {celex: $celex})
RETURN g.regime_id AS regime_id, g.title AS title, g.country AS country,
       g.adopted_by AS adopted_by, g.url AS url
ORDER BY title
"""

PETITIONS = """
MATCH (p:Petition)-[r:REGISTERED_BY|ANSWERED_BY]->(:LegalAct {celex: $celex})
RETURN p.petition_id AS petition_id,
       coalesce(p['title_' + coalesce($lang, 'en')], p.title_en, p.title) AS title,
       p.status AS status,
       CASE type(r) WHEN 'REGISTERED_BY' THEN 'registration' ELSE 'answer' END AS decision
ORDER BY petition_id DESC
"""


def read_title(node: dict[str, Any], lang: str | None) -> str | None:
    """A procedure's or vote's title as the site shows it (parliament_texts.title_of),
    from the ``title_en`` and ``title_lang`` (its title in ``$lang``) a query read."""
    texts = {"title_en": node.get("title_en")}
    if lang and lang != "en" and node.get("title_lang"):
        texts[f"title_{lang}"] = node["title_lang"]
    return title_of(texts, lang)


def _procedure(row: dict, lang: str | None) -> dict[str, Any]:
    return {"process_id": row["process_id"], "label": row["label"], "stage": row["stage"],
            "procedure_type": row["procedure_type"], "title": read_title(row, lang),
            "vote_total": row["vote_total"],
            "votes": [{**{k: v for k, v in vote.items() if k not in ("title_en", "title_lang")},
                       "title": read_title(vote, lang)} for vote in row["votes"]]}


def legal_act(session, celex: str, lang: str | None = None) -> dict[str, Any] | None:
    """A legal act with everything the graph ties to it: the acts it amends,
    is based on or corrects and those that do so to it, the procedure that
    produced it and Parliament's votes on that, the lobbyists who follow it,
    the sanctions designated under it, the sanctions regimes it established,
    and the citizens' initiatives it registered or answered. None if the
    graph holds no such act."""
    record = session.run(ACT, celex=celex, lang=lang).single()
    if record is None:
        return None
    related: dict[str, Any] = {}
    for row in session.run(RELATED, celex=celex, lang=lang, limit=RELATED_LIMIT):
        name = RELATIONS[row["rel"]][0 if row["outgoing"] else 1]
        related[name] = {"total": row["total"], "rows": row["rows"]}
    followers = session.run(FOLLOWERS, celex=celex, limit=LIST_LIMIT).single()
    designated = session.run(DESIGNATED, celex=celex, limit=LIST_LIMIT).single()
    return {
        **record["act"],
        "title": record["title"],
        "eurlex_url": eurlex_url(celex, lang),
        "related": related,
        "procedures": [_procedure(dict(r), lang) for r in
                       session.run(PROCEDURES, celex=celex, lang=lang,
                                   votes=VOTES_PER_PROCEDURE)],
        "lobbyists": dict(followers) if followers else {"total": 0, "rows": []},
        "sanctions": dict(designated) if designated else {"total": 0, "rows": []},
        "regimes": session.run(REGIMES, celex=celex).data(),
        "petitions": session.run(PETITIONS, celex=celex, lang=lang).data(),
    }


# ── A sanctioned person or entity ──────────────────────────────────────

SANCTION = f"""
MATCH (s:SanctionedEntity {{entity_id: $id}})
RETURN s {{.entity_id, .name, .aliases, .subject_type, .sanction_regime, .designation_date,
          .eu_reference, .legal_basis, .listing_reason, .nationality}} AS entry,
       COLLECT {{ MATCH (s)-[:DESIGNATED_BY]->(a:LegalAct)
                 RETURN {_act("a")} AS act ORDER BY act.date DESC }} AS acts,
       COLLECT {{ MATCH (s)-[:DESIGNATED_BY]->(:LegalAct)<-[:ESTABLISHED_BY]-(g:SanctionsRegime)
                 RETURN DISTINCT g {{.regime_id, .title, .country, .adopted_by, .url}} }}
         AS regimes,
       COLLECT {{ MATCH (s)-[:CONCERNS]->(c:Country)
                 RETURN DISTINCT c {{.code, name: c.label}} }} AS countries,
       COLLECT {{ MATCH (s)-[:SANCTIONED]-(x) WHERE NOT x:SanctionedEntity
                 RETURN DISTINCT {_party("x")} }} AS matched
"""


def sanction_entry(session, entity_id: str, lang: str | None = None) -> dict[str, Any] | None:
    """One entry of the EU sanctions list: who, under which regime and acts,
    which countries it concerns, and the companies or people in the graph
    matched to it. None if there is no such entry."""
    record = session.run(SANCTION, id=entity_id, lang=lang).single()
    if record is None:
        return None
    return {**record["entry"], "acts": record["acts"], "regimes": record["regimes"],
            "countries": record["countries"], "matched": record["matched"]}
