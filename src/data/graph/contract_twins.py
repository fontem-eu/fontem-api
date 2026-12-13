"""One contract published twice — in TED and in a national register
(Portugal's BASE) — shown as one, with every field the two disagree on
marked.

The cover matcher links each BASE contract (a lot) to the TED contract (the
procedure) that reports it: ``(base)-[:COVERED_BY]->(ted)``. Such a group is
one contract with one page, whichever member a link names: ``ANCHOR_CLAUSE``
moves the detail query to the TED contract, and ``TWINS_CLAUSE`` brings the
register contracts it covers, each with its buyer and winners and, per party,
the entities a SAME_AS joins it to (1-2 hops), so one company under two
records is not reported as a disagreement. Aggregates count the group once
(``uncovered_predicate``).

``unify`` lays the register's reading over the TED detail. Where the two
disagree the register's value is the one shown, and ``conflicts`` names the
field with both readings, so the page can mark it and show the other on
request; either source can be wrong (TED values have known scale and entry
errors). Where they agree the TED detail stands, and a field only one of them
states is taken from the one that states it. The price is the exception: the
register's is shown whenever it states one, as in every list and total
(``_value_quality``, point 4), so the page and the lists name one figure.

``register_priced`` does the same for a list row: the register's price in
place of TED's, and TED's marks about its own value (currency, confidence,
quarantine, a modification's before-value) cleared, since they describe a
figure the row no longer shows.

France's DECP names no procedure, so the contracts linked to a TED award may
be only some of its lots (``PARTIAL_SOURCES``). There TED's price and winners
stand, and the register fills in what TED does not state or does not trust;
the two are compared only where each side is one contract, and never on the
price: neo4j-sink's ``register_values`` carries DECP's price over on the same
terms, so the page and the lists still name one figure.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable
from urllib.parse import quote

from fontem_event_schemas.integrity import UNCLASSIFIED_PROCEDURES, contract_red_flags

#: A value difference smaller than this share of the larger value, or than one
#: euro, is rounding, not a disagreement.
VALUE_TOLERANCE = 0.01

#: Legal forms and filler that say nothing about which company a name means.
_NAME_NOISE = frozenset("""
    s a sa lda l da unipessoal sgps epe ep ip crl sl slu sas sarl gmbh ag bv nv ltd limited
    plc inc spa srl sp z o oo co e de do da dos das del la le of and the sociedade anonima
    limitada sucursal em portugal companhia cia ca
""".split())

#: What a buyer's name says about its kind, not about which buyer it is:
#: "Câmara Municipal de Sintra" is "Município de Sintra".
_BUYER_NOISE = _NAME_NOISE | frozenset("""
    camara municipal municipio
""".split())

#: The register's public page for one of its contracts, by its own id.
SOURCE_URLS = {
    "base-pt": "https://www.base.gov.pt/Base4/pt/detalhe/?type=contratos&id={id}",
    "decp-fr": "https://colibre.fr/marches/{id}",
}

#: Registers that name no procedure: what is linked to a TED award may be a
#: part of it (module doc).
PARTIAL_SOURCES = frozenset({"decp-fr"})

#: From a register contract to the contract it duplicates, if any: the page
#: of a linked group is the TED contract's.
ANCHOR_CLAUSE = (
    "OPTIONAL MATCH (ct)-[:COVERED_BY]->(up:Contract) "
    "WITH ct, head(collect(up)) AS up "
    "WITH coalesce(up, ct) AS ct "
)

_PARTIES = (
    "buyers: [(pa:Authority)-[:AWARDED]->(x) | pa {.authority_id, .name, .vat, .country, "
    "  same_as: [(pa)-[:SAME_AS*1..2]-(o:Authority) | o.authority_id]}], "
    "winners: [(x)-[:AWARDED_TO]->(w:Company) | w {.gmr_id, .name, .vat, .country, "
    "  same_as: [(w)-[:SAME_AS*1..2]-(o:Company) | o.gmr_id]}]"
)

TWINS_CLAUSE = (
    "CALL (ct) { "
    "  OPTIONAL MATCH (ct)<-[:COVERED_BY]-(b:Contract) "
    "  WITH ct, collect(b) AS bases "
    "  RETURN CASE WHEN size(bases) = 0 THEN [] ELSE "
    "    [x IN [ct] | x {.contract_key, .ted_notice_id, .value_eur, .procedure_type, "
    "      .tenders_received, .award_criterion_type, .cpv, " + _PARTIES + "}] + "
    "    [x IN bases | x {.*, " + _PARTIES + "}] "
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
    # France's DECP: the contract's clauses, and the ids its feeds give it.
    "price_form", "price_types", "purchasing_techniques", "execution_terms",
    "general_terms", "social_considerations", "environmental_considerations",
    "is_innovative", "has_advance", "advance_rate", "subcontracting_declared",
    "group_type", "eu_origin_share", "national_origin_share",
    "source_ids", "source_feeds",
)

_LIST_FIELDS = ("modification_dates", "modification_values", "modification_grounds",
                "source_ids", "source_feeds")


def source_url(ct: Any) -> str | None:
    """The register's own page for a contract it publishes. DECP's contract
    ids are cleaned for our URLs; its page goes by the id as published, the
    first of ``source_ids`` without the date that tells two contracts of one
    id apart (load_decp_fr)."""
    pattern = SOURCE_URLS.get(ct.get("source") or "")
    published = next(iter(ct.get("source_ids") or ()), None) or ct.get("source_id")
    if not pattern or not published:
        return None
    return pattern.format(id=quote(str(published).split("@", 1)[0], safe=""))


def register_block(ct: Any) -> dict | None:
    """A register contract's own detail, or None for a TED contract."""
    if not ct.get("source"):
        return None
    out = {k: ct.get(k) for k in REGISTER_DETAIL_FIELDS}
    for k in _LIST_FIELDS:
        out[k] = list(out[k]) if out[k] is not None else None
    out["source_url"] = source_url(ct)
    return out


def _shared_register(lots: list[dict]) -> dict:
    """The register detail of several lots of one procedure: what they all
    state alike (legal basis, regime, notice ...) is the procedure's; what
    differs per lot is left to the lot list."""
    blocks = [register_block(b) or {} for b in lots]
    first = blocks[0]
    out = {k: (v if all(b.get(k) == v for b in blocks[1:]) else None) for k, v in first.items()}
    out["source_url"] = None
    return out


def _fold(name: Any) -> str:
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def _vat(raw: Any) -> str:
    return re.sub(r"\W", "", str(raw or "")).upper()


def _words(name: Any) -> list[tuple[str, bool]]:
    """Folded words, each with whether it is a run of initials joined
    ("J.C.N.F" is "jcnf"): a run may name the company or only its legal
    form ("S.P., R.L."), so it matches when it can and is not required."""
    out: list[tuple[str, bool]] = []
    run = ""
    for word in _fold(name).split() + [""]:
        if len(word) == 1:
            run += word
            continue
        if len(run) > 1:
            out.append((run, True))
        run = ""
        if word:
            out.append((word, False))
    return out


def _edits_within(a: str, b: str, limit: int) -> bool:
    """Levenshtein distance of a and b is at most ``limit``."""
    if abs(len(a) - len(b)) > limit:
        return False
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (ca != cb))
        if min(row) > limit:
            return False
    return row[-1] <= limit


def _abbreviates(short: str, long_: str) -> bool:
    """``short`` is ``long_`` cut short ("dist." for "distribuição") or with
    letters left out ("sta." for "santa")."""
    if long_.startswith(short):
        return True
    if short[0] != long_[0] or short[-1] != long_[-1]:
        return False
    rest = iter(long_)
    return all(ch in rest for ch in short)


def _word_matches(word: str, other: str) -> bool:
    """The same word, an abbreviation of it, or a variant spelling of it
    ("projetos" / "projectos", "construção" / "construções", "sofware")."""
    if word == other:
        return True
    short, long_ = sorted((word, other), key=len)
    if len(short) >= 3 and _abbreviates(short, long_):
        return True
    if len(short) < 5:
        return False
    return (_common_prefix(short, long_) >= 0.75 * len(short)
            or _edits_within(word, other, 1 if len(short) < 9 else 2))


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for ca, cb in zip(a, b):
        if ca != cb:
            break
        n += 1
    return n


def _found_in(word: str, other: list[str]) -> bool:
    """``word`` is in the other name: as a word or a variant of one, as two
    of its words run together ("VPDOIS" for "VP Dois"), or as the initials
    of a run of them ("GE" for "General Electric")."""
    if any(_word_matches(word, o) for o in other):
        return True
    if any(a + b == word for a, b in zip(other, other[1:])):
        return True
    return 2 <= len(word) <= 5 and any(
        "".join(o[0] for o in other[i:i + len(word)]) == word for i in range(len(other)))


def _named_within(words: list[tuple[str, bool]], noise: frozenset[str],
                  other: list[tuple[str, bool]]) -> bool:
    """Every distinctive word of one name is found in the other. A name must
    carry a word of three letters or more to say anything."""
    core = [w for w, initials in words if not initials and w not in noise]
    if not any(len(w) >= 3 for w in core):
        return False
    plain = [w for w, _ in other]
    return all(_found_in(w, plain) for w in core)


def _same_party(a: dict, b: dict, id_key: str, noise: frozenset[str]) -> bool:
    ia, ib = a.get(id_key), b.get(id_key)
    if ia and ib and (ia == ib or ib in (a.get("same_as") or []) or ia in (b.get("same_as") or [])):
        return True
    if _vat(a.get("vat")) and _vat(a.get("vat")) == _vat(b.get("vat")):
        return True
    # One name inside the other once legal forms go: "Meo, SA" is "MEO -
    # Serviços de Comunicações e Multimédia, S.A.".
    wa, wb = _words(a.get("name")), _words(b.get("name"))
    return _named_within(wa, noise, wb) or _named_within(wb, noise, wa)


def same_company(a: dict, b: dict) -> bool:
    """One company under two records: the same node, a SAME_AS between them,
    the same VAT, or one name inside the other once case, accents,
    punctuation and legal forms go."""
    return _same_party(a, b, "gmr_id", _NAME_NOISE)


def same_buyer(a: dict, b: dict) -> bool:
    """One buyer under two records, on the same terms as ``same_company``,
    with the words that only name a buyer's kind ignored too."""
    return _same_party(a, b, "authority_id", _BUYER_NOISE)


def _cpv_stem(code: Any) -> str:
    digits = re.sub(r"\D", "", str(code or ""))[:8]
    while len(digits) > 2 and digits.endswith("0"):
        digits = digits[:-1]
    return digits


def cpv_related(a: Any, b: Any) -> bool:
    """Two CPV codes on one branch: the same, or one a broader heading of the
    other (45000000 holds 45233140). Granularity is not a disagreement."""
    sa, sb = _cpv_stem(a), _cpv_stem(b)
    return bool(sa and sb) and (sa.startswith(sb) or sb.startswith(sa))


def _pooled(parties: list[dict], same: Callable[[dict, dict], bool]) -> list[dict]:
    out: list[dict] = []
    for p in parties:
        if not any(same(p, q) for q in out):
            out.append(p)
    return out


def _parties_conflict(field: str, ted: list[dict], base: list[dict],
                      same: Callable[[dict, dict], bool]) -> dict | None:
    if not ted or not base:
        return None
    lone_ted = [p for p in ted if not any(same(p, q) for q in base)]
    lone_base = [q for q in base if not any(same(p, q) for p in ted)]
    if not lone_ted and not lone_base:
        return None
    return {"field": field, "ted": sorted({p.get("name") or "" for p in ted}),
            "base": sorted({p.get("name") or "" for p in base})}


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
    return _parties_conflict("winners", ted.get("winners") or [],
                             [w for b in bases for w in b.get("winners") or []], same_company)


def _buyer_conflict(ted: dict, bases: list[dict]) -> dict | None:
    return _parties_conflict("buyer", ted.get("buyers") or [],
                             [a for b in bases for a in b.get("buyers") or []], same_buyer)


def _procedure_conflict(ted: dict, bases: list[dict]) -> dict | None:
    tp = ted.get("procedure_type")
    bp = sorted({b["procedure_type"] for b in bases if b.get("procedure_type")})
    if not tp or tp in UNCLASSIFIED_PROCEDURES or not bp or tp in bp:
        return None
    return {"field": "procedure_type", "ted": tp, "base": bp}


def _single_lot_conflict(field: str, differ: Callable[[Any, Any], bool]):
    """A field both sides state per lot: compared only when the register
    has the procedure as one contract."""
    def check(ted: dict, bases: list[dict]) -> dict | None:
        tv = ted.get(field)
        if len(bases) != 1 or tv is None:
            return None
        bv = bases[0].get(field)
        if bv is None or not differ(tv, bv):
            return None
        return {"field": field, "ted": tv, "base": bv}
    return check


_CHECKS = (
    _value_conflict, _buyer_conflict, _winner_conflict, _procedure_conflict,
    _single_lot_conflict("tenders_received", lambda a, b: a != b),
    _single_lot_conflict("award_criterion_type", lambda a, b: a != b),
    _single_lot_conflict("cpv", lambda a, b: not cpv_related(a, b)),
)


def conflicts(ted: dict, bases: list[dict]) -> list[dict]:
    """The fields TED and the register disagree on, each with both readings.
    The register's side of a procedure is all its lots: values summed,
    buyers and winners pooled. A register that may hold a part of the award
    is compared only as one contract against one, and not on the price."""
    found = [c for c in (check(ted, bases) for check in _CHECKS) if c]
    if not _partial(bases):
        return found
    if len(bases) > 1 or len(ted.get("winners") or []) > 1:
        return []
    return [c for c in found if c["field"] != "value_eur"]


def _partial(bases: list[dict]) -> bool:
    return any(b.get("source") in PARTIAL_SOURCES for b in bases)


def _prices(detail: dict, bases: list[dict]) -> bool:
    """Whether the register's price is the one shown."""
    return (not _partial(bases) or detail.get("value_eur") is None
            or bool(detail.get("value_low_confidence")))


def _lot(b: dict) -> dict:
    return {
        "contract_key": b.get("contract_key"),
        "source_id": b.get("source_id"),
        "source_url": source_url(b),
        "title": b.get("title"),
        "lot_title": b.get("lot_title"),
        "value_eur": b.get("value_eur"),
        "current_value": b.get("current_value"),
        "modification_count": b.get("modification_count"),
        "signed_date": b.get("signed_date"),
        "tenders_received": b.get("tenders_received"),
        "winners": [{"gmr_id": w.get("gmr_id"), "name": w.get("name")}
                    for w in b.get("winners") or []],
    }


def _party(p: dict, id_key: str) -> dict:
    return {id_key: p.get(id_key), "name": p.get("name"), "country": p.get("country")}


def _base_reading(field: str, bases: list[dict]) -> Any:
    """The register's reading of a scalar field, or None when it has none
    (or its lots state several). A price the register's own record doubts is
    none."""
    if field == "value_eur":
        values = [b["value_eur"] for b in bases if b.get("value_eur") is not None
                  and not b.get("value_low_confidence")]
        return sum(values) if values else None
    readings = {b.get(field) for b in bases if b.get(field) is not None}
    if field in ("tenders_received", "award_criterion_type", "cpv") and len(bases) != 1:
        return None
    return readings.pop() if len(readings) == 1 else None


def _shown(field: str, ted_value: Any, bases: list[dict], disputed: set[str]) -> Any:
    """The value the page shows: the register's where the two disagree, else
    TED's, else the register's where only it states one. A procedure TED
    files as "other" states none. Not the price: ``register_priced`` (module
    doc)."""
    base = _base_reading(field, bases)
    says_nothing = ted_value is None or (
        field == "procedure_type" and ted_value in UNCLASSIFIED_PROCEDURES)
    if base is not None and (says_nothing or field in disputed):
        return base
    return ted_value


#: What a row or page says about TED's own value. None of it describes the
#: register's price, so it is cleared where that price is shown.
TED_VALUE_MARKS = (
    "value_currency", "value_original", "value_before_eur", "value_before_original",
    "value_confidence", "value_quarantined", "value_quarantine_reason",
    "value_low_confidence", "value_quality_flag", "value_payable_discrepancy",
)


def register_priced(row: dict, register_value: Any) -> dict:
    """``row`` with the register's price (``register_value``, None when no
    register contract covering it states one) in place of TED's, and TED's
    value marks it carries cleared. Returns ``row``."""
    if register_value is None:
        return row
    row["value_eur"] = register_value
    for mark in TED_VALUE_MARKS:
        if mark in row:
            row[mark] = None
    return row


def unify(detail: dict, rows: Any) -> dict:
    """Lay the register's reading over a TED contract's ``detail`` (the
    module doc); ``rows`` is the twins column: the TED contract first, then
    the register contracts it covers. A contract with no twin is returned
    with ``sources`` and empty ``conflicts``/``lots``."""
    rows = [dict(r) for r in rows or [] if r]
    if len(rows) < 2:
        detail.setdefault("sources", [detail.get("source") or "ted"])
        detail.setdefault("winners", None)
        detail.setdefault("conflicts", [])
        detail.setdefault("lots", [])
        return detail
    ted, bases = rows[0], rows[1:]
    found = conflicts(ted, bases)
    disputed = {c["field"] for c in found}
    integrity = dict(detail.get("integrity") or {})
    for field in ("procedure_type", "tenders_received", "award_criterion_type"):
        integrity[field] = _shown(field, integrity.get(field), bases, disputed)
    integrity.update(contract_red_flags(integrity))
    detail.update({
        "sources": ["ted", bases[0].get("source") or "base-pt"],
        "conflicts": found,
        "lots": [_lot(b) for b in bases],
        "register": register_block(bases[0]) if len(bases) == 1 else _shared_register(bases),
        "procedure_type": integrity["procedure_type"],
        "cpv_main": _shown("cpv", detail.get("cpv_main"), bases, disputed),
        "integrity": integrity,
    })
    if _prices(detail, bases):
        register_priced(detail, _base_reading("value_eur", bases))
    _unify_parties(detail, ted, bases, disputed)
    return detail


def _unify_parties(detail: dict, ted: dict, bases: list[dict], disputed: set[str]) -> None:
    base_buyers = _pooled([a for b in bases for a in b.get("buyers") or []], same_buyer)
    if base_buyers and ("buyer" in disputed or not detail.get("authority")):
        detail["authority"] = {**_party(base_buyers[0], "authority_id"), "name_original": None}
    base_winners = _pooled([w for b in bases for w in b.get("winners") or []], same_company)
    ted_winners = _pooled(ted.get("winners") or [], same_company)
    winners = base_winners if ("winners" in disputed or not ted_winners) else ted_winners
    detail["winners"] = [_party(w, "gmr_id") for w in winners]
    if winners:
        detail["contractor"] = detail["winners"][0]
        detail["supplier_not_disclosed"] = False
