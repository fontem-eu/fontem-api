"""Who holds a French listed company, into the graph (gitops#823).

From the ``amf`` schema (src/amf/store.py), each holder's latest declared
stake in each company: the figures after its latest crossing, or its line in
the latest table that names it. That becomes one ``owns`` edge from the
holder (a :Company, or a :Person for "M. …", "Mme …") to the issuer, with
the shares, votes, both percentages, the date and the notice number. A
stake declared at zero ends the edge (``valid_to``, ``current`` false), and
so does a later one it can't stand beside (``_ended``): a holder bought out
declares nothing more.

Read from the store, not from the notice being loaded, so a notice read
again (a new parser) can never overwrite a newer stake.

Identity, few false links (the owner's rule for SAME_AS):
- the issuer by its ISIN, through the graph's (:Company)-[:LISTED_AS]->
  (:Listing {isin}); else the consolidator's exact matches on its name in
  France; else a new company keyed by that name;
- a company holder by the consolidator's exact matches (name, and the
  country its legal form says: "de droit suisse", a French form); fuzzy
  candidates are never taken; else a new company keyed by its name
  (``holder_key``: case, accents and a trailing legal form aside), so the
  same name in two notices, however spelt, is one node;
- a person by name (the notices give no other identifier); families,
  concerts, totals and "public" lines are groups, not holders, and stay in
  SQL only.

An unchanged stake is not emitted again (src/etl/registers/common: the
per-environment record of what was emitted, dataset ``amf-bdif``).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import unicodedata
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace

from src.amf import parse as amf_parse
from src.etl import gmr_id
from src.etl.load_ftm import Org, company_payload, edge_iri, resolve_org

DATASET = "amf-bdif"
_COMPANY, _PERSON_KIND = "Company", "person"
IRI = "http://data.fontem.eu/id/"

#: Holders that are groups or remainders, not one legal or natural person
#: ("Total S.A." and "Groupe Industriel Marcel Dassault" are companies).
_GROUP = re.compile(
    r"^(?:total(?!\s+(?:S\.?A\.?|SE)\s*$|\s+Gas & Power)|sous-total|famille|"
    r"groupe(?=\s+(?:famil|de concert|d[’']actionnaires|"
    r"\w[’']?\s*$)|\s*$)|concert|public|flottant|autodétention|"
    r"auto-détention|actions? (?:propres|auto-détenues)|autocontrôle|salariés|personnel|"
    r"divers|autres|dont|fonds gérés|fcpe|flottant|nominatif|porteur|investisseurs|assimilation|"
    r"autorité des marchés)\b", re.I)
_PERSON = re.compile(r"^(?:M\.|Mme|Mmes|MM\.|Mlle|Monsieur|Madame|Mademoiselle)\s+", re.I)
_DE_DROIT = {
    "suisse": "CHE", "luxembourgeois": "LUX", "luxembourgeoise": "LUX", "américain": "USA",
    "américaine": "USA", "britannique": "GBR", "anglais": "GBR", "anglaise": "GBR",
    "néerlandais": "NLD", "néerlandaise": "NLD", "belge": "BEL", "allemand": "DEU",
    "allemande": "DEU", "espagnol": "ESP", "espagnole": "ESP", "italien": "ITA",
    "italienne": "ITA", "irlandais": "IRL", "irlandaise": "IRL", "canadien": "CAN",
    "canadienne": "CAN", "japonais": "JPN", "japonaise": "JPN", "norvégien": "NOR",
    "norvégienne": "NOR", "danois": "DNK", "danoise": "DNK", "suédois": "SWE",
    "suédoise": "SWE", "autrichien": "AUT", "autrichienne": "AUT", "monégasque": "MCO",
    "jersiais": "JEY", "jersiaise": "JEY", "guernesiais": "GGY", "caïmanais": "CYM",
}
_DE_DROIT_PLACE = (("iles caïmans", "CYM"), ("îles caïmans", "CYM"), ("jersey", "JEY"),
                   ("guernesey", "GGY"), ("bermudes", "BMU"), ("delaware", "USA"),
                   ("luxembourg", "LUX"), ("pays-bas", "NLD"), ("royaume-uni", "GBR"),
                   ("etats-unis", "USA"), ("états-unis", "USA"), ("suisse", "CHE"))
_FRENCH_FORM = re.compile(
    r"\b(?:société (?:anonyme|par actions simplifiée|en commandite|civile|à responsabilité "
    r"limitée|européenne)|SAS|SASU|SCA|SARL|SA|SCI|SC|SE|fonds commun de placement|FCP)\b",
    re.I)

LATEST_SQL = """
SELECT n.isin, n.issuer, c.holder,
       coalesce(c.holder_form, concat_ws(' ', n.declarant_form, n.declarant_address)) AS about,
       c.shares, c.votes, c.pct_capital, c.pct_votes,
       coalesce(c.crossing_date, n.notice_date)::text AS as_of, n.numero, n.notice_id,
       'crossing' AS basis
FROM amf.crossing c JOIN amf.notice n USING (notice_id)
WHERE n.isin IS NOT NULL AND c.holder IS NOT NULL AND c.pct_capital IS NOT NULL
UNION ALL
SELECT n.isin, n.issuer, p.holder,
       (SELECT string_agg(f.text, ' ') FROM amf.footnote f
        WHERE f.notice_id = n.notice_id AND f.num = ANY(p.footnotes)),
       p.shares, p.votes, p.pct_capital, p.pct_votes, n.notice_date::text, n.numero,
       n.notice_id, 'table'
FROM amf.position p JOIN amf.notice n USING (notice_id)
WHERE n.isin IS NOT NULL AND NOT p.is_total AND p.pct_capital IS NOT NULL
"""


@dataclass(frozen=True)
class Stake:  # pylint: disable=too-many-instance-attributes
    """A holder's latest declared stake in a company."""
    isin: str
    issuer: str | None
    holder: str
    person: bool
    country: str | None
    shares: float | None
    votes: float | None
    pct_capital: float | None
    pct_votes: float | None
    as_of: str | None
    notice: str
    basis: str
    #: The date of a later stake that leaves no room for this one.
    ended: str | None = None

    @property
    def key(self) -> str:
        """The stake's identity: one per holder and company."""
        return f"{self.isin}|{holder_key(self.holder)}"

    def digest(self) -> str:
        """A hash over what the edge says."""
        said = asdict(self)
        if self.ended is None:
            del said["ended"]
        return hashlib.sha256(json.dumps(said, sort_keys=True,
                                         default=str).encode()).hexdigest()


#: Legal forms that end a name, by where they come from. A French one does
#: not tell two holders apart ("FINANCIERE AGACHE", "Financière Agache SA");
#: a foreign one stays in the key as its country's family, so "… Asset
#: Management B.V." and "… Asset Management L.P." stay two. "S.à r.l." reads
#: "sa rl" once its dots and accents go.
_FORM_FAMILY = {
    **dict.fromkeys(("sa", "sas", "sasu", "sca", "scs", "se", "sarl", "rl"), ""),
    # partnerships and civil companies are vehicles of their own beside the
    # company of the same name ("Apax Partners SA", "Apax Partners SNC")
    "snc": "snc", "sc": "sc", "sci": "sci", "lp": "lp", "llp": "llp",
    **dict.fromkeys(("bv", "nv"), "nl"),
    **dict.fromkeys(("llc", "inc", "corp", "corporation"), "us"),
    **dict.fromkeys(("ltd", "limited", "plc"), "uk"),
    **dict.fromkeys(("ag", "gmbh"), "de"), **dict.fromkeys(("spa", "srl"), "it"),
    "ab": "se", "asa": "no"}


def holder_key(name: str) -> str:
    """The same holder written several ways -> one key: case, accents, dots
    and a trailing French legal form aside ("FINANCIERE AGACHE", "Financière
    Agache SA"; "BlackRock, Inc.", "BlackRock Inc"; "J.P. Morgan", "JPMorgan").
    Other words count ("Agache" and "Financière Agache" are two), and so does
    a foreign form's country ("Goldman Sachs Asset Management B.V." and "… L.P.")
    and a partnership's form ("Apax Partners SA" and "Apax Partners SNC")."""
    bare = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = [w for w in re.split(r"[\s,;:'’]+", bare.replace(".", "")) if w]
    family = ""
    while len(words) > 1 and words[-1] in _FORM_FAMILY:
        form = words.pop()
        family = family or _FORM_FAMILY[form]
    return "".join(words) + (f"|{family}" if family else "")


_COMPANY_WORD = re.compile(
    r"\b(?:S\.?A\.?S?\.?U?|SE|SCA|SCS|SARL|SNC|SC|SCI|SAS|Inc\.?|LLC|LLP|L\.?P\.?|Ltd\.?|"
    r"Limited|plc|PLC|AG|GmbH|B\.?V\.?|N\.?V\.?|S\.?p\.?A\.?|S\.?r\.?l\.?|S\.?à\s?r\.?l\.?|"
    r"AB|ASA|A/S|Oyj|KG|KGaA|Holdings?|Participations?|Investissements?|Investments?|Invest|"
    r"Capital|Partners|Gestion|Management|Fund|Funds|Fonds|Asset|Advisors|Advisers|Group|Groupe|"
    r"Caisse|Banque|Bank|Assurances?|Mutuelle|Finance|Financi[eè]re|Compagnie|Société|Trust|"
    r"Foundation|Fondation|Associés|Equity|Ventures|Industries|International|Corporation|Corp\.?|"
    r"Company|Co\.|FCP|FCPE|FCPI|FCPR|SICAV|SGP|AMF?|[ÉE]tat français)\b", re.I)
_FRAGMENT = re.compile(r"^[a-zà-ÿ\d]")         # "agissant …", "de droit …", "20 …"
_SEVERAL = re.compile(r"\s(?:et|and|&)\s+(?:M\.|Mme|Madame|Monsieur|ses|son|sa|les|la|le)\b|"
                      r"\bconcert\b|\bmembres\b|\bfamill|\bindivision\b|"
                      r"^(?:les|des|chacune des) sociétés\b|,[^,]{1,60}\set\s+(?-i:[A-ZÉ])|"
                      r",\s*et\s+(?-i:[A-ZÉ])", re.I)
#: Two table lines run into one name: a legal form, or a total, then another
#: name ("Bpifrance Participations SA Bpifrance Investissement", "Morgan
#: Stanley & Co. LLC Total Morgan Stanley"); a branch's name is one.
_TWO_NAMES = re.compile(r"\S\s+(?:(?-i:Ltd|Limited|LLC|Inc|SA|SAS|plc|PLC|GmbH|BV|B\.V|L\.P|LP)"
                        r"\.?\s+(?-i:[A-Z])\w+\s+(?-i:[A-Z])(?!.*\bBranch\b)|"
                        r"(?-i:Total|Sous-total)\s+\S)")
#: What starts a sentence about the holder, not its name: "Par un second
#: courrier reçu le …, la société X", "A cette occasion, la société X",
#: "C) a- La société X", a bullet.
_PREAMBLE = re.compile(
    r"^(?:[A-Za-z]\)\s*(?:[a-z]-\s*)?|[-–•\xad]\s*|"
    r"(?:Par (?:le|les|ce|ces|un|une) [^,]{0,30}?(?:courriers?|lettres?)[^,]{0,80}?"
    r"(?:,\s*complétée? par [^,]{0,60})?|Par suite d[^,]{0,120}|Au résultat d[^,]{0,60}|"
    r"[AÀ] cette (?:même )?(?:occasion|date)|Au total|Par ailleurs|Il est (?:précisé|rappelé) que|"
    r"En outre|Par conséquent)(?:\s*,\s*|\s+(?=(?:la société|le fonds|le groupe)\b)))", re.I)
#: Where a name ends inside a sentence: its verb, a correction's heading.
_NAME_ENDS = re.compile(r"\s(?:a|ont|n[’']a|n[’']ont)\s+(?:informé|déclaré|précisé|rectifié|"
                        r"franchi|pas)\b|\s(?:Rectificatif|Complément)\b|\sIl est rappelé|"
                        r"\squ[’'](?:elle|il)s? contrôl|\sdéclaré avoir\b")
#: Words no name holds: the name is a sentence, or figures ran into it.
_NOT_A_NAME = re.compile(r"\b(?:résult\w*|franchissement|détien\w*|détenai\w*|détention|"
                         r"représentant|soit|susvisée?|conséquence|acquis|appartenant|"
                         r"composée?|dirigeants|suivante|fallait)\b|courrier reçu|\d,\d|\d \d{3}\b|"
                         r"^(?:P\.?\s?O\.?\s)?Box\s+\d", re.I)
#: What follows a name: its role (", agissant …", ", directement …", ",
#: société d'investissement …"), its address (", 1209 Orange Street", "103
#: rue de Grenelle").
_NAME_TAIL = re.compile(
    r",\s+(?:agissant|contrôlée?|détenue?|filiale|directement|indirectement|"
    r"individuellement|de concert|par l[’']intermédiaire|représentée?|"
    r"société d[’']|appartenant|établissement public)\b|"
    r"\s+\d{1,4}(?:\s?bis|\s?ter)?,?\s+(?:rue|avenue|boulevard|bd|place|quai|allée)\b|"
    r"\s+agissant\b|\s+pour le compte\b|,\s+(?=\d|rue\b|avenue\b|bd\b|"
    r"boulevard\b|place\b|quai\b|c/o\b|Corporation Trust)")
#: A legal form with a footnote mark run into it ("Plc1", "Ltd8", "r.l1").
_FORM_MARK = re.compile(r"\b(Plc|PLC|Ltd|LLC|LLP|Inc|SAS|SCA|SARL|GmbH|AG|SE|SA|NV|BV|r\.l|S\.A|"
                        r"L\.P)\d{1,2}$")


def _bare_name(raw: str) -> str:
    """The name in a holder's text: no preamble, address, parenthesis, role
    ("agissant …", ", directement et indirectement …") or footnote mark."""
    name = _PREAMBLE.sub("", raw.strip())
    name = _NAME_ENDS.split(name, maxsplit=1)[0]
    name = _NAME_TAIL.split(name, maxsplit=1)[0]
    name = re.sub(r"\([^()]*\)", " ", name)
    name = name.split("(", 1)[0]                        # "Bpifrance (en sa qualité de"
    if ")" in name:                                     # "OncoDNA1 , Belgique)"
        name = name[:min(i for i in (name.find(","), name.find(")")) if i >= 0)]
    name = re.sub(r"\s+", " ", name).strip(" .,;:*&«»\"“”")
    name = re.sub(r"(?<=[^\W\d_]{4})\d{1,2}(?=$|\s*,)", "", name)  # "Limited1": a mark
    name = _FORM_MARK.sub(r"\1", name)
    _, name = amf_parse.strip_form(name)
    return re.sub(r"^(?:la|le|les|l[’'])\s*(?=[A-ZÉÈÀ])", "", name.strip(" ,"))


def clean_holder(raw: str, about: str | None = None) -> tuple[str | None, str | None]:
    """A holder's name as a node takes it and its kind ("person", "company"),
    or (name, None) when it cannot be told: groups, families, fragments,
    sentences, several holders in one and names with no sign of either stay
    in SQL only (few false links)."""
    name = _bare_name(raw)
    if _not_one_holder(name):
        return None, None
    if _PERSON.match(name):
        person = _PERSON.sub("", name)
        # "de Salaberry" is a name; "et Madame …", "ou Mme …" are not
        particle = re.match(r"(?:de|du|des|d[’']|van|von|le|la)\s", person)
        if re.match(r"(?:et|ou|and)\b", person) or (_not_one_holder(person) and not particle):
            return None, None
        return person, _PERSON_KIND
    if _COMPANY_WORD.search(name) or (about and re.search(r"soci[ée]t[ée]|fonds|SAS|SA\b",
                                                         about, re.I)):
        return name, "company"
    return name, None


def _not_one_holder(name: str) -> bool:
    """Too short or too long for a name, a group, a fragment, a sentence,
    figures, several holders, or two names run together."""
    return (len(name) < 2 or len(name) > 120 or bool(_GROUP.match(name))
            or bool(_FRAGMENT.match(name)) or bool(_SEVERAL.search(name))
            or bool(_NOT_A_NAME.search(name)) or bool(_TWO_NAMES.search(name)))


def country_of(about: str | None) -> str | None:
    """The holder's country where its description says it: "de droit
    suisse" -> CHE; a French legal form -> FRA; else None."""
    if not about:
        return None
    m = re.search(r"de droit ([a-zéèêïë]+)", about, re.I)
    if m and m.group(1).lower() in _DE_DROIT:
        return _DE_DROIT[m.group(1).lower()]
    low = about.lower()
    after = low.split("de droit", 1)[1][:40] if "de droit" in low else ""
    place = next((c for p, c in _DE_DROIT_PLACE if p in after), None)
    if place or m:
        return place
    return "FRA" if _FRENCH_FORM.search(about) else None


@dataclass(frozen=True)
class _Row:  # pylint: disable=too-many-instance-attributes
    """One of LATEST_SQL's rows."""
    isin: str
    issuer: str | None
    holder: str | None
    about: str | None
    shares: float | None
    votes: float | None
    pct_capital: float | None
    pct_votes: float | None
    as_of: str | None
    numero: str
    notice_id: int
    basis: str


def _stake(row: _Row) -> Stake | None:
    name, kind = clean_holder(row.holder or "", row.about)
    if name is None or kind is None:
        return None
    person = kind == _PERSON_KIND
    return Stake(isin=row.isin, issuer=row.issuer, holder=name, person=person,
                 country=None if person else country_of(row.about),
                 shares=_f(row.shares), votes=_f(row.votes), pct_capital=_f(row.pct_capital),
                 pct_votes=_f(row.pct_votes), as_of=row.as_of, notice=row.numero,
                 basis=row.basis)


#: Nearer together, two notices may be about the same shares changing hands,
#: and which came last is not sure (Marie Brizard, May and June 2006).
_SETTLED_AFTER = dt.timedelta(days=90)


def _day(stake: Stake) -> dt.date:
    return dt.date.fromisoformat((stake.as_of or "0001-01-01")[:10])


def _ended(stake: Stake, others: Iterable[Stake]) -> str | None:
    """The date of the first later stake that, with this one, would make more
    than the whole company: this one was sold without a notice (Diversita's
    57.88% of LaCie, 2006, beside Seagate's 95.04%, 2013).

    Not a quarter or more held by a person, beside a company's: that company
    is often theirs (Alain Mérieux and TSGH at Transgene), and the notices
    state what they hold through it."""
    held = stake.pct_capital or 0
    theirs = stake.person and held >= 25
    return min((s.as_of for s in others
                if held and held + (s.pct_capital or 0) > 100.5
                and _day(s) > _day(stake) + _SETTLED_AFTER
                and (s.person or not theirs)), default=None)


def latest_stakes(rows: Iterable[tuple]) -> list[Stake]:
    """Each holder's latest stake per company, from LATEST_SQL's rows:
    the latest date wins, then the later notice, then a crossing over a
    table line."""
    best: dict[str, tuple[tuple, Stake]] = {}
    for raw in rows:
        row = _Row(*raw)
        stake = _stake(row)
        if stake is None:
            continue
        rank = (row.as_of or "", row.notice_id, row.basis == "crossing")
        if stake.key not in best or rank > best[stake.key][0]:
            best[stake.key] = (rank, stake)
    held: dict[str, list[Stake]] = {}
    for _, stake in sorted(best.values(), key=lambda v: v[1].key):
        held.setdefault(stake.isin, []).append(stake)
    return [replace(s, ended=_ended(s, stakes)) for stakes in held.values() for s in stakes]


def _f(value) -> float | None:
    return None if value is None else float(value)


# ── identities and events ────────────────────────────────────────────

#: resolve(Org) -> its graph id (existing or minted) and whether it was minted
Resolve = Callable[[Org], tuple[str, bool]]


def consolidator_resolve(client) -> Resolve:
    """load_ftm's resolution: exact matches only, else a minted id."""
    def resolve(org: Org) -> tuple[str, bool]:
        found = resolve_org(org, client=client)
        if found.tier.endswith("_unresolved"):
            raise RuntimeError(f"/resolve did not answer for {org.name!r}")
        return found.gmr_id, found.created
    return resolve


def issuer_org(stake: Stake) -> Org:
    """The issuer as an Org, for a company the graph has no listing of."""
    return Org(ftm_id=f"amf-issuer:{stake.isin}", schema=_COMPANY, name=stake.issuer,
               country="FRA")


def holder_org(stake: Stake) -> Org:
    """A company holder as an Org: keyed by its name, with the country its
    form gives."""
    return Org(ftm_id=f"amf:{holder_key(stake.holder)}", schema=_COMPANY, name=stake.holder,
               country=stake.country)


def issuer_id(isin: str) -> str:
    """A company minted for an issuer the graph does not list: keyed by its
    ISIN, so a better-read name later renames the node instead of minting
    another (AUDACIA on shared once had a heading for a name)."""
    return gmr_id.from_ftm(DATASET, f"issuer:{isin}")


def minted_holder_id(stake: Stake) -> str:
    """A company holder this loader mints: keyed by its holder key and
    country, so another spelling of the name later ("FINANCIERE AGACHE",
    "Financière Agache SA") lands on the same node."""
    return gmr_id.from_ftm(DATASET, f"holder:{holder_key(stake.holder)}|{stake.country or ''}")


def person_id(name: str) -> str:
    """A person the notices name: keyed by the name they give."""
    return gmr_id.from_ftm(DATASET, f"person:{holder_key(name)}")


def edge_event(stake: Stake, holder_id: str, company_id: str) -> tuple[str, dict]:
    """The ``owns`` edge's IRI and UpsertRelationship payload."""
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    label = "Person" if stake.person else _COMPANY
    current = not stake.ended and ((stake.pct_capital or 0) > 0 or (stake.pct_votes or 0) > 0)
    props = {"shares": stake.shares, "votes": stake.votes, "pct_capital": stake.pct_capital,
             "pct_votes": stake.pct_votes, "as_of": stake.as_of, "notice": stake.notice,
             "basis": stake.basis, "current": current, "source_dataset": DATASET}
    payload = builders.upsert_relationship(
        src_iri=f"{IRI}{label}/{holder_id}", dst_iri=f"{IRI}Company/{company_id}",
        predicate="owns", properties={k: v for k, v in props.items() if v is not None},
        valid_from=None, valid_to=None if current else stake.ended or stake.as_of)
    return edge_iri(holder_id, "owns", company_id), payload


def person_event(stake: Stake) -> tuple[str, dict]:
    """UpsertPerson for a person holder."""
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    pid = person_id(stake.holder)
    return f"{IRI}Person/{pid}", builders.upsert_person(
        gmr_id=pid, name=stake.holder, source_dataset=DATASET)


def company_event(org: Org, gid: str) -> tuple[str, dict]:
    """UpsertCompany for a company this loader minted."""
    return f"{IRI}Company/{gid}", company_payload(org, gid)


# ── a run ────────────────────────────────────────────────────────────

ISIN_CYPHER = """
MATCH (c:Company)-[:LISTED_AS]->(l:Listing) WHERE l.isin IN $isins
RETURN l.isin AS isin, c.gmr_id AS gid, c.lei IS NOT NULL AS has_lei
"""


def isins_in_graph(session, isins: list[str]) -> dict[str, str]:
    """ISIN -> the company listed under it (one scan of the listings; a
    company with an LEI first where several share an ISIN)."""
    found: dict[str, tuple[bool, str]] = {}
    for rec in session.run(ISIN_CYPHER, isins=isins):
        best = found.get(rec["isin"])
        if best is None or (rec["has_lei"] and not best[0]):
            found[rec["isin"]] = (rec["has_lei"], rec["gid"])
    return {isin: gid for isin, (_, gid) in found.items()}


@dataclass
class Sinks:
    """Where a run reads identities from and writes events to."""
    resolve: Resolve
    listed: Callable[[list[str]], dict[str, str]]
    emit: Callable[[str, str, dict], None]
    checkpoint: Callable[[], None]


class _Run:
    """One run's identities, so each issuer and holder is resolved once."""

    def __init__(self, sinks: Sinks) -> None:
        self.sinks = sinks
        self.issuers: dict[str, str] = {}
        self.holders: dict[str, str] = {}
        #: (holder IRI, issuer IRI) of every edge this run emitted.
        self.edges: set[tuple[str, str]] = set()
        self.out = {"emitted": 0, "unchanged": 0, "issuers_listed": 0, "issuers_minted": 0,
                    "issuers_unknown": 0,
                    "holders_found": 0, "holders_minted": 0, "persons": 0}

    def listed(self, stakes: list[Stake]) -> None:
        """The issuers the graph lists, by ISIN, in one query per batch."""
        missing = sorted({s.isin for s in stakes} - set(self.issuers))
        found = self.sinks.listed(missing) if missing else {}
        self.issuers.update(found)
        self.out["issuers_listed"] += len(found)

    def _company(self, org: Org, minted_counter: str, found_counter: str | None,
                 minted_id: str | None = None) -> str:
        gid, minted = self.sinks.resolve(org)
        if minted:
            gid = minted_id or gid
            self.sinks.emit("UpsertCompany", *company_event(org, gid))
            self.out[minted_counter] += 1
        elif found_counter:
            self.out[found_counter] += 1
        return gid

    def issuer(self, stake: Stake) -> str | None:
        """The issuer's id: listed, resolved, or minted; None for one the
        graph does not list and the notice does not name (tried again next
        run, as the stake is not remembered)."""
        if stake.isin not in self.issuers:
            if not stake.issuer:
                self.out["issuers_unknown"] += 1
                return None
            org = issuer_org(stake)
            gid, minted = self.sinks.resolve(org)
            if minted:
                gid = issuer_id(stake.isin)
                self.sinks.emit("UpsertCompany", *company_event(org, gid))
                self.out["issuers_minted"] += 1
            self.issuers[stake.isin] = gid
        return self.issuers[stake.isin]

    def holder(self, stake: Stake) -> str:
        """The holder's id: a person by name; a company resolved or minted."""
        if stake.person:
            key = f"person|{holder_key(stake.holder)}"
            if key not in self.holders:
                self.sinks.emit("UpsertPerson", *person_event(stake))
                self.out["persons"] += 1
                self.holders[key] = person_id(stake.holder)
            return self.holders[key]
        key = f"{holder_key(stake.holder)}|{stake.country}"
        if key not in self.holders:
            self.holders[key] = self._company(holder_org(stake), "holders_minted",
                                              "holders_found", minted_holder_id(stake))
        return self.holders[key]

    def edge(self, stake: Stake) -> str | None:
        """Emit the stake's edge; returns the holder's id (None: not emitted)."""
        issuer = self.issuer(stake)
        if issuer is None:
            return None
        hid = self.holder(stake)
        iri, payload = edge_event(stake, hid, issuer)
        self.sinks.emit("UpsertRelationship", iri, payload)
        self.edges.add((payload["src_iri"], payload["dst_iri"]))
        self.out["emitted"] += 1
        return hid


def run(stakes: list[Stake], state, sinks: Sinks, batch: int = 500, *,
        produced: set | None = None) -> dict[str, int]:
    """Emit the stakes that are new or changed since this environment's
    last run: their holders and issuers first, then the edge; each batch
    commits before the run remembers it. Given ``produced`` (a reconcile),
    every stake is emitted and each edge's (holder IRI, issuer IRI) is
    collected into it."""
    from src.etl.registers import common  # pylint: disable=import-outside-toplevel
    work = _Run(sinks)
    for start in range(0, len(stakes), batch):
        chunk = stakes[start:start + batch]
        todo = common.plan(state, DATASET, "stake", [(s.key, s.digest()) for s in chunk])
        if produced is not None:
            todo.unchanged.clear()
        work.out["unchanged"] += len(todo.unchanged)
        emit_now = [s for s in chunk if s.key not in todo.unchanged]
        work.listed(emit_now)
        emitted = [(s, work.edge(s)) for s in emit_now]
        sinks.checkpoint()
        state.remember(DATASET, "stake", [(s.key, s.digest(), hid) for s, hid in emitted if hid])
    if produced is not None:
        produced.update(work.edges)
    return {"stakes": len(stakes), **work.out}


class Committer:
    """One EventLog transaction per batch of stakes, committed at each
    checkpoint before the run remembers them (as registers.lv does: a run
    that dies part-way leaves nothing remembered that did not land)."""

    def __init__(self, log) -> None:
        self._log = log
        self._open = None
        self._batch = None

    def emit(self, event_type: str, iri: str, payload: dict) -> None:
        """Into the open transaction."""
        if self._batch is None:
            self._open = self._log.batch(uuid.uuid4(), producer="load_amf_notices", chunk=1000)
            self._batch = self._open.__enter__()  # pylint: disable=unnecessary-dunder-call
        domain = "person" if event_type == "UpsertPerson" or "/Person/" in iri else "company"
        self._batch.upsert(event_type, iri=iri, domain=domain, payload=payload)

    def checkpoint(self) -> None:
        """Commit what was emitted since the last checkpoint."""
        if self._open is not None:
            opened, self._open, self._batch = self._open, None, None
            opened.__exit__(None, None, None)
