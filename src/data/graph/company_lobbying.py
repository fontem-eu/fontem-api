"""A company's entries in the EU Transparency Register, across its records.

An organisation registered to lobby the EU institutions is a declaration
filed by it: ``(:Disclosure:Lobbyist {system: 'eu-lobbying'})-[:FILED_BY]->
(:Company)``. A company is often several records joined by SAME_AS, and a
registrant is soon to be filed by a record of its own, so the read is over the
whole class (company_ownership.CLASS): an entry filed by any record of the
company is on its page, once.

With each entry, the legislative files it says it follows (``FOLLOWS``): EU
legal acts by their CELEX number and the Parliament's procedures, newest first,
the first FOLLOWS_LIMIT of each with how many there are. A title is in the
reader's language where the graph has it, else in English.
"""
from __future__ import annotations

from typing import Any

from src.api.parliament_texts import procedure_url
from src.data.graph.company_ownership import CLASS
from src.data.graph.entity_pages import _act, read_title

#: Legal acts, and procedures, listed per entry at most; the totals say how many.
FOLLOWS_LIMIT = 50

REGISTRATIONS = f"""
MATCH (m) WHERE elementId(m) IN $ids
MATCH (l:Lobbyist {{system: 'eu-lobbying'}})-[:FILED_BY]->(m)
WITH l, collect(DISTINCT m.gmr_id) AS via
CALL (l) {{
  MATCH (l)-[:FOLLOWS]->(a:LegalAct)
  WITH a ORDER BY a.date_document DESC, a.celex
  RETURN collect({_act("a")}) AS acts
}}
CALL (l) {{
  MATCH (l)-[:FOLLOWS]->(p:LegislativeProcedure)
  WITH p ORDER BY p.process_id DESC
  RETURN collect(p {{.process_id, .label, .stage, .title_en,
                    title_lang: p['title_' + coalesce($lang, 'en')]}}) AS procedures
}}
RETURN l AS lobbyist, via, size(acts) AS act_total, acts[..$limit] AS acts,
       size(procedures) AS procedure_total, procedures[..$limit] AS procedures
ORDER BY coalesce(l.detail_active, false) DESC,
         coalesce(l.detail_cost_max, l.detail_cost_min, -1) DESC, l.detail_name, l.disclosure_id
"""


def _procedure(row: dict[str, Any], lang: str | None) -> dict[str, Any]:
    label = row.get("label")
    return {"process_id": row.get("process_id"), "label": label, "stage": row.get("stage"),
            "title": read_title(row, lang),
            "url": procedure_url(label, lang) if label else None}


def _entry(row: dict[str, Any], lang: str | None) -> dict[str, Any]:
    return {
        "lobbyist": dict(row["lobbyist"]),
        "filed_by": list(row["via"]),
        "legal_acts": {"total": row["act_total"], "items": list(row["acts"])},
        "procedures": {"total": row["procedure_total"],
                       "items": [_procedure(dict(p), lang) for p in row["procedures"]]},
    }


def company_lobbying(session, gmr_id: str, lang: str | None = None) -> dict[str, Any] | None:
    """Every Transparency Register entry filed by a record of the company, each
    with the legal acts and procedures it follows; None if there is no such
    company. An entry two records filed is listed once, as filed by both."""
    cls = session.run(CLASS, gid=gmr_id).single()
    if cls is None or not cls["ids"]:
        return None
    rows = session.run(REGISTRATIONS, ids=list(cls["ids"]), lang=lang, limit=FOLLOWS_LIMIT)
    entries: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry = _entry(row, lang)
        key = entry["lobbyist"].get("disclosure_id")
        if key in entries:
            seen = entries[key]["filed_by"]
            seen.extend(g for g in entry["filed_by"] if g not in seen)
        else:
            entries[key] = entry
    return {"name": cls["name"], "entries": list(entries.values())}
