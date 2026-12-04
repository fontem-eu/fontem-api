"""A contract's framework agreement block: the grouping key, its TED link,
the terms the notice published, and the other contracts under the same key.

Moved out of graph_contract_source (which keeps re-exporting the names) so
that module stays readable; see GraphContractSource.get_contract_detail.
"""

from __future__ import annotations

import re

from ...api.lang import contract_title_expr, title_original_expr
from ...services.ted_lookup import detail_url_for
from ._value_quality import listed_value

#: How many of a framework's other award notices the detail page carries.
#: Of 176 real frameworks sampled, 121 (68.8%) have a single award notice
#: and the mean cluster is 6.04, so ten covers all but the long tail — and
#: the tail is what `sibling_count` is for.
FRAMEWORK_SIBLING_LIMIT = 10

#: The publication-number form of the OPT-100 grouping key ("536632-2024").
#: TED's per-notice routes are keyed by publication number and by nothing
#: else: /en/notice/536632-2024/xml answers 200, while the other form the
#: key takes — an eForms notice UUID — 404s there and renders the known
#: blank 202 page under /en/notice/-/detail/ (see services/ted_lookup).
#: So a UUID-form key gets no link at all rather than a broken one.
_PUBLICATION_NUMBER = re.compile(r"\d+-\d{4}")


def framework_ted_url(framework_id: str | None) -> str | None:
    """The TED page for a framework grouping key, or None when the key
    is in the UUID form TED cannot resolve to a page."""
    if framework_id and _PUBLICATION_NUMBER.fullmatch(framework_id):
        return detail_url_for(framework_id)
    return None


def framework_block(ct, session, lang: str | None) -> dict | None:
    """What this contract says about the framework agreement it is
    part of, or None when it says nothing.

    Null, not an empty object: a contract with no grouping key is not
    a contract with no framework. Coverage of OPT-100 on
    framework-flagged award notices runs 28.8% (2024), 89.4% (2025),
    98.3% (2026), and pre-eForms notices carry neither the key nor
    ``is_framework``, so "absent" has to render as nothing rather
    than as "no framework".

    Every term here is what THIS notice published. ``is_framework``
    (the lot's ContractingSystemTypeCode starting `fa`) means the
    notice belongs to a framework procedure — 344 of 351 sampled
    CALL-OFFS carry it too — so nothing may be read out of this block
    as "this contract IS the framework", and the ceiling is the
    procedure's capacity, never money paid.
    """
    framework_id = ct.get("framework_id")
    if not framework_id and not ct.get("is_framework"):
        return None
    siblings, sibling_count = (
        framework_siblings(session, framework_id, ct, lang)
        if framework_id else ([], 0)
    )
    return {
        "framework_id": framework_id,
        "ted_url": framework_ted_url(framework_id),
        "max_value_eur": ct.get("framework_max_value_eur"),
        "reestimated_value_eur": ct.get("framework_reestimated_value_eur"),
        "duration_months": ct.get("framework_duration_months"),
        "max_operators": ct.get("framework_max_operators"),
        "sibling_count": sibling_count,
        "siblings": siblings,
    }

def framework_siblings(
    session, framework_id: str, ct, lang: str | None,
) -> tuple[list[dict], int]:
    """The other award notices carrying the same grouping key, newest
    first, capped at FRAMEWORK_SIBLING_LIMIT, with the total.

    Both statements are equality seeks on the `contract_framework_id`
    index (fontem-neo4j-sink#162). Without it the planner falls back
    to scanning every :Contract: PROFILEd on fontem-prod on 2026-09-23
    (3,606,471 contracts) the page read cost 7,212,943 DbHits / 3.9 s
    and the count 7,212,943 DbHits / 3.8–52.8 s across runs, i.e. past
    the 8 s transaction budget on a cold page cache. With the index
    the same shape is a NodeIndexSeek: 20 DbHits / 1 ms for a one-row
    cluster and 2,387 DbHits / 5 ms for a 1,136-row one, ~7x the
    largest framework observed (148 award notices).

    LIMIT lands before the supplier expansion so the OPTIONAL MATCH
    only ever touches ten contracts, and the suppliers are ordered
    before they are collected so a multi-supplier award always shows
    the same name rather than reshuffling between requests.

    Self-exclusion is on the contract's OWN key, not the id the caller
    asked for: a detail page reached through a superseded notice would
    otherwise list the contract as its own sibling. The key is its
    contract_key, which every contract entity carries and a national
    register's contract (Portugal's BASE: no TED notice id, so a
    notice-id comparison would be null and drop every one of its call-off
    siblings) has as its only id; a row without one falls back to the
    current notice id.
    """
    key = ct.get("contract_key")
    exclude = "s.contract_key <> $key" if key else "s.ted_notice_id <> $nid"
    params = {"fid": framework_id, "key": key, "nid": ct.get("ted_notice_id")}
    title_expr = contract_title_expr("s", lang)
    rows = session.run(
        "MATCH (s:Contract {framework_id: $fid}) "
        f"WHERE {exclude} "
        "WITH s ORDER BY s.publication_date IS NULL, "
        "  s.publication_date DESC, s.ted_notice_id "
        "LIMIT $limit "
        "OPTIONAL MATCH (s)-[:AWARDED_TO]->(co:Company) "
        "WITH s, co ORDER BY co.name "
        "WITH s, head(collect(co.name)) AS supplier "
        "RETURN s.ted_notice_id AS ted_notice_id, s.contract_key AS contract_key, "
        "  s.source AS source, "
        f"  {title_expr} AS title, {title_original_expr('s', lang)} AS title_original, "
        "  s.country AS country, "
        f"  {listed_value('s')} AS value_eur, "
        "  s.publication_date AS publication_date, supplier "
        "ORDER BY publication_date IS NULL, publication_date DESC, "
        "  ted_notice_id",
        **params, limit=FRAMEWORK_SIBLING_LIMIT,
    ).data()
    total = session.run(
        "MATCH (s:Contract {framework_id: $fid}) "
        f"WHERE {exclude} "
        "RETURN count(s) AS sibling_count",
        **params,
    ).single()
    siblings = [{
        "ted_notice_id": r["ted_notice_id"],
        "contract_key": r.get("contract_key"),
        "source": r.get("source"),
        "title": r.get("title"),
        "title_original": r.get("title_original"),
        "country": r.get("country"),
        "value_eur": r.get("value_eur"),
        "publication_date": r.get("publication_date"),
        "supplier": r.get("supplier"),
    } for r in rows]
    return siblings, (total["sibling_count"] if total else len(siblings))
