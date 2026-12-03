"""A contract published twice — in TED and in a national register
(Portugal's BASE) — and where the two publications disagree.

The cover matcher links each BASE contract (a lot) to the TED contract (the
procedure) that reports it: ``(base)-[:COVERED_BY]->(ted)``. Aggregates count
the pair once; the contract page shows both and says where they differ, since
either source can be wrong (TED values have known scale and entry errors).

``TWINS_CLAUSE`` extends the detail query (one round-trip): from any contract
of a linked pair it reaches the TED contract and every BASE contract covered by
it, each with its winners and, per winner, the companies a SAME_AS joins it to
(1-2 hops) — so one company under two records is not reported as a different
winner. ``twins_block`` turns that into the API block.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

#: A value difference smaller than this share of the larger value, or than one
#: euro, is rounding, not a disagreement.
VALUE_TOLERANCE = 0.01

#: Legal forms and filler that say nothing about which company a name means.
_NAME_NOISE = frozenset("""
    s a sa lda l da unipessoal sgps epe ep ip crl sl slu sas sarl gmbh ag bv nv ltd limited
    plc inc spa srl sp z o oo co e de do da dos das del la le of and the sociedade anonima
    limitada sucursal em portugal
""".split())

#: TED codes that classify nothing (a legacy catch-all): not compared.
_UNCLASSIFIED_PROCEDURES = frozenset({"oth-single", "oth-mult"})

TWINS_CLAUSE = (
    "CALL (ct) { "
    "  OPTIONAL MATCH (ct)-[:COVERED_BY]->(up:Contract) "
    "  WITH ct, head(collect(up)) AS up "
    "  WITH coalesce(up, ct) AS ted "
    "  OPTIONAL MATCH (ted)<-[:COVERED_BY]-(b:Contract) "
    "  WITH ted, collect(b) AS bases "
    "  RETURN CASE WHEN size(bases) = 0 THEN [] ELSE "
    "    [x IN [ted] + bases | x {.contract_key, .ted_notice_id, .source, "
    "      .source_procedure_id, .title, .value_eur, .current_value, .publication_date, "
    "      .signed_date, .procedure_type, .tenders_received, "
    "      winners: [(x)-[:AWARDED_TO]->(w:Company) | w {.gmr_id, .name, .vat, "
    "        same_as: [(w)-[:SAME_AS*1..2]-(o:Company) | o.gmr_id]}]}] "
    "  END AS twins "
    "} "
)

#: What a national register's contract carries beyond a TED one; shown on its
#: page (the API's ``register`` block).
REGISTER_DETAIL_FIELDS: tuple[str, ...] = (
    "source", "source_id", "source_procedure_id", "signed_date", "decision_date",
    "contract_type", "procedure_type_raw", "base_price_eur", "effective_price_eur",
    "estimated_value_eur", "current_value", "contract_status", "notice_reference",
    "execution_days", "legal_basis", "direct_award_reason", "legal_regime",
    "is_centralised", "is_joint_procurement", "is_green", "framework_title",
    "closing_date", "end_reason", "price_change_reason", "duration_change_reason",
    "documents_url", "notice_url", "notice_publication_date", "submission_deadline",
    "submission_days", "lot_title", "modification_count", "modification_dates",
    "modification_values", "modification_grounds", "modified_execution_days",
)


def register_block(ct: Any) -> dict | None:
    """A register contract's own detail, or None for a TED contract."""
    if not ct.get("source"):
        return None
    out = {k: ct.get(k) for k in REGISTER_DETAIL_FIELDS}
    for k in ("modification_dates", "modification_values", "modification_grounds"):
        out[k] = list(out[k]) if out[k] is not None else None
    return out


def _fold(name: Any) -> str:
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def _vat(raw: Any) -> str:
    return re.sub(r"\W", "", str(raw or "")).upper()


def same_company(a: dict, b: dict) -> bool:
    """One company under two records: the same node, a SAME_AS between them,
    the same VAT, or the same name once case, accents and punctuation go."""
    ga, gb = a.get("gmr_id"), b.get("gmr_id")
    if ga and gb and (ga == gb or gb in (a.get("same_as") or []) or ga in (b.get("same_as") or [])):
        return True
    if _vat(a.get("vat")) and _vat(a.get("vat")) == _vat(b.get("vat")):
        return True
    ta, tb = _name_tokens(a.get("name")), _name_tokens(b.get("name"))
    if not ta or not tb:
        return False
    # One name inside the other once legal forms go: "Meo, SA" is "MEO -
    # Serviços de Comunicações e Multimédia, S.A."; a short name must still
    # carry a word of three letters or more.
    small, large = sorted((ta, tb), key=len)
    return small <= large and any(len(t) >= 3 for t in small)


def _name_tokens(name: Any) -> frozenset[str]:
    return frozenset(t for t in _fold(name).split() if t not in _NAME_NOISE)


def _side(row: dict) -> dict:
    return {
        "contract_key": row.get("contract_key"),
        "ted_notice_id": row.get("ted_notice_id"),
        "source": row.get("source"),
        "source_procedure_id": row.get("source_procedure_id"),
        "title": row.get("title"),
        "value_eur": row.get("value_eur"),
        "current_value": row.get("current_value"),
        "date": row.get("signed_date") or row.get("publication_date"),
        "procedure_type": row.get("procedure_type"),
        "tenders_received": row.get("tenders_received"),
        "winners": [w.get("name") for w in row.get("winners") or []],
    }


def conflicts(ted: dict, bases: list[dict]) -> list[dict]:
    """The fields TED and the register disagree on, each with both readings.
    The register's side of a procedure is all its lots: values summed,
    winners pooled."""
    checks = (_value_conflict, _winner_conflict, _procedure_conflict, _tenders_conflict)
    return [c for c in (check(ted, bases) for check in checks) if c]


def _value_conflict(ted: dict, bases: list[dict]) -> dict | None:
    tv = ted.get("value_eur")
    values = [b["value_eur"] for b in bases if b.get("value_eur") is not None]
    if not tv or not values:
        return None
    bv = sum(values)
    if abs(bv - tv) <= max(1.0, VALUE_TOLERANCE * max(abs(tv), abs(bv))):
        return None
    return {"field": "value_eur", "ted": tv, "base": bv,
            "difference_pct": round(100 * (bv - tv) / tv, 1)}


def _winner_conflict(ted: dict, bases: list[dict]) -> dict | None:
    tw = ted.get("winners") or []
    bw = [w for b in bases for w in b.get("winners") or []]
    if not tw or not bw:
        return None
    lone_ted = [w for w in tw if not any(same_company(w, x) for x in bw)]
    lone_base = [x for x in bw if not any(same_company(w, x) for w in tw)]
    if not lone_ted and not lone_base:
        return None
    return {"field": "winners", "ted": sorted({w.get("name") or "" for w in tw}),
            "base": sorted({w.get("name") or "" for w in bw})}


def _procedure_conflict(ted: dict, bases: list[dict]) -> dict | None:
    tp = ted.get("procedure_type")
    bp = sorted({b["procedure_type"] for b in bases if b.get("procedure_type")})
    if not tp or tp in _UNCLASSIFIED_PROCEDURES or not bp or tp in bp:
        return None
    return {"field": "procedure_type", "ted": tp, "base": bp}


def _tenders_conflict(ted: dict, bases: list[dict]) -> dict | None:
    """Tenders are per lot on both sides, so they compare only when the
    register has the procedure as one contract."""
    tt = ted.get("tenders_received")
    if len(bases) != 1 or tt is None:
        return None
    bt = bases[0].get("tenders_received")
    if bt is None or bt == tt:
        return None
    return {"field": "tenders_received", "ted": tt, "base": bt}


def twins_block(rows: Any) -> dict | None:
    """``{ted, base: [...], conflicts: [...]}`` for a contract of a linked
    pair, None otherwise. ``rows`` is the twins column: the TED contract
    first, then the register contracts it covers."""
    rows = [dict(r) for r in rows or [] if r]
    if len(rows) < 2:
        return None
    ted, bases = rows[0], rows[1:]
    return {"ted": _side(ted), "base": [_side(b) for b in bases],
            "conflicts": conflicts(ted, bases)}
