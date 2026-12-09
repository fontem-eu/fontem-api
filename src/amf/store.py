"""The ``amf`` schema of the stats store: every AMF threshold-crossing notice,
with every field BDIF lists and everything the template reads.

Tables (a notice's rows go and come back together, in one transaction):

``amf.notice``       one row per publication: BDIF's index fields (its id,
                     number, version, types, market, dates, relations, and
                     the whole index record as ``record``), the header
                     (``kind``, title, ISIN, issuer, market, date), the
                     parties (``declarant`` with its legal form, address,
                     capacity -- "agissant pour le compte de …" -- and
                     footnote marks), ``received`` (the declarant's
                     letter), ``cause``, ``intent`` (the declaration of
                     intent, as written), the base capital
                     (``base_shares``, ``base_votes``), ``parse_status``
                     (full, partial, none) and the whole ``text``.
``amf.notice_company``  the companies BDIF files it under (``jeton`` is the
                     AMF's id for a company, ``role`` SocieteConcernee...).
``amf.crossing``     each crossing declared: by whom (``holder``, and ``holder_form``
                     as written: "la société par actions simplifiée"), direction (up/down), date,
                     ``thresholds`` (5, 10...), of the capital, the votes or
                     both, how (directly, in concert...), and the holding
                     after it: shares, votes, % capital, % votes.
``amf.holding``      holdings stated without a crossing of their own (a
                     concert's total, a holder that crossed nothing).
``amf.position``     each line of a table that breaks a holding down by
                     holder, with the footnotes its name points to and the
                     table's section ("Situation au …", before/after).
``amf.footnote``     each numbered footnote (who controls whom, the base).
``amf.document``     the publication's documents, as kept.

A publication already loaded in the same BDIF version, from the same
document, by the same parser version is skipped.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from src.amf import parse as amf_parse

logger = logging.getLogger(__name__)

_NUMERO, _VERSION = "numero", "version"

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS amf;
CREATE TABLE IF NOT EXISTS amf.notice (
    notice_id          bigint PRIMARY KEY,
    numero             text NOT NULL UNIQUE,
    version            integer,
    langue             text,
    domaine            text,
    regulateur         text,
    role_regulateur    text,
    types_information  text[],
    types_document     text[],
    types_operation    text[],
    sous_type_document text,
    titre              text,
    numero_soif        text,
    marche             text,
    instrument_financier text,
    annee_comptable    text,
    index_year         integer,
    date_information   date,
    date_publication   timestamptz,
    date_mise_en_ligne timestamptz,
    date_creation      timestamptz,
    date_action        timestamptz,
    relations          jsonb,
    record             jsonb NOT NULL,
    kind               text,
    title              text,
    isin               text,
    isin_suffix        text,
    issuer             text,
    market             text,
    notice_date        date,
    received           date,
    complement_of      text[],
    declarant          text,
    declarant_form     text,
    declarant_address  text,
    declarant_capacity text,
    declarant_controlled_by text,
    declarant_footnotes integer[],
    cause              text,
    intent             text,
    base_shares        numeric,
    base_votes         numeric,
    parse_status       text,
    parser_version     integer,
    text               text,
    pages              integer,
    document_sha256    text,
    loaded_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notice_isin_idx ON amf.notice (isin, notice_date);
CREATE INDEX IF NOT EXISTS notice_date_idx ON amf.notice (notice_date);
CREATE TABLE IF NOT EXISTS amf.notice_company (
    notice_id bigint NOT NULL REFERENCES amf.notice ON DELETE CASCADE,
    jeton text, name text, role text
);
CREATE INDEX IF NOT EXISTS notice_company_idx ON amf.notice_company (notice_id);
CREATE INDEX IF NOT EXISTS notice_company_jeton_idx ON amf.notice_company (jeton);
CREATE TABLE IF NOT EXISTS amf.crossing (
    notice_id bigint NOT NULL REFERENCES amf.notice ON DELETE CASCADE,
    seq integer NOT NULL, holder text, direction text, crossing_date date, thresholds numeric[],
    applies_to text, mode text, shares numeric, votes numeric,
    pct_capital numeric, pct_votes numeric, text text
);
ALTER TABLE amf.crossing ADD COLUMN IF NOT EXISTS thresholds_capital numeric[];
ALTER TABLE amf.crossing ADD COLUMN IF NOT EXISTS thresholds_votes numeric[];
ALTER TABLE amf.crossing ADD COLUMN IF NOT EXISTS holder_form text;
ALTER TABLE amf.notice ADD COLUMN IF NOT EXISTS declarant_controlled_by text;
CREATE INDEX IF NOT EXISTS crossing_notice_idx ON amf.crossing (notice_id);
CREATE TABLE IF NOT EXISTS amf.holding (
    notice_id bigint NOT NULL REFERENCES amf.notice ON DELETE CASCADE,
    seq integer NOT NULL, shares numeric, votes numeric,
    pct_capital numeric, pct_votes numeric, text text
);
ALTER TABLE amf.holding ADD COLUMN IF NOT EXISTS holding_date date;
CREATE INDEX IF NOT EXISTS holding_notice_idx ON amf.holding (notice_id);
CREATE TABLE IF NOT EXISTS amf.position (
    notice_id bigint NOT NULL REFERENCES amf.notice ON DELETE CASCADE,
    table_no integer NOT NULL, row_no integer NOT NULL, section text, section_date date,
    holder text, footnotes integer[],
    shares numeric, pct_capital numeric, votes numeric, pct_votes numeric,
    is_total boolean NOT NULL DEFAULT false, text text
);
CREATE INDEX IF NOT EXISTS position_notice_idx ON amf.position (notice_id);
CREATE TABLE IF NOT EXISTS amf.footnote (
    notice_id bigint NOT NULL REFERENCES amf.notice ON DELETE CASCADE,
    num integer NOT NULL, text text
);
CREATE INDEX IF NOT EXISTS footnote_notice_idx ON amf.footnote (notice_id);
CREATE TABLE IF NOT EXISTS amf.document (
    notice_id bigint NOT NULL REFERENCES amf.notice ON DELETE CASCADE,
    file text, path text, format text, accessible boolean, regulator boolean,
    bytes integer, sha256 text
);
CREATE INDEX IF NOT EXISTS document_notice_idx ON amf.document (notice_id);
COMMENT ON SCHEMA amf IS
    'AMF threshold-crossing notices (BDIF). ©Autorité des marchés financiers – droits réservés.';
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fontem_reader') THEN
        GRANT USAGE ON SCHEMA amf TO fontem_reader;
        GRANT SELECT ON ALL TABLES IN SCHEMA amf TO fontem_reader;
    END IF;
END $$;
"""


@dataclass(frozen=True)
class Document:
    """A kept document: its index entry and its bytes (None if not kept)."""
    entry: dict[str, Any]
    data: bytes | None


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create the schema, tables and grants (idempotent)."""
    with conn.transaction():
        conn.execute(SCHEMA_SQL)


def _date(value: Any) -> str | None:
    return value[:10] if isinstance(value, str) and len(value) >= 10 else None


def _moment(value: Any) -> str | None:
    """BDIF writes up to seven decimals of a second; keep six."""
    if not isinstance(value, str) or len(value) < 19:
        return None
    head, _, rest = value.partition(".")
    if not rest:
        return value
    digits = "".join(c for c in rest if c.isdigit())
    zone = rest[len(digits):]
    return f"{head}.{digits[:6]}{zone}"


def _list(value: Any) -> list[str] | None:
    return [str(v) for v in value] if isinstance(value, list) else None


def digest(docs: list[Document]) -> str:
    """One hash over the documents a notice was read from."""
    h = hashlib.sha256()
    for doc in docs:
        h.update(doc.data or b"")
    return h.hexdigest()


def load_notice(conn: psycopg.Connection, record: dict[str, Any], docs: list[Document],
                read_text: Callable[[], tuple[str, int]]) -> str:
    """Load one publication. Returns "current" when the same version, read
    from the same documents by the same parser, is already loaded (its text
    is then not extracted again); else "loaded"."""
    sha = digest(docs)
    nid = record["id"]
    row = conn.execute("SELECT version, document_sha256, parser_version FROM amf.notice "
                       "WHERE notice_id = %s", (nid,)).fetchone()
    if row and tuple(row) == (record.get(_VERSION), sha, amf_parse.PARSER_VERSION):
        return "current"
    text, pages = read_text()
    notice = amf_parse.parse(text)
    with conn.transaction():
        conn.execute("DELETE FROM amf.notice WHERE notice_id = %s OR numero = %s",
                     (nid, record[_NUMERO]))
        conn.execute(_INSERT_NOTICE, _notice_row(record, notice, text, pages, sha))
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO amf.notice_company VALUES (%s, %s, %s, %s)", [
                (nid, s.get("jeton"), s.get("raisonSociale"), s.get("role"))
                for s in record.get("societes") or []])
            cur.executemany(
                "INSERT INTO amf.crossing (notice_id, seq, holder, direction, crossing_date, "
                "thresholds, applies_to, mode, shares, votes, pct_capital, pct_votes, text, "
                "thresholds_capital, thresholds_votes, holder_form) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", [
                (nid, c.seq, c.holder, c.direction, c.date, c.thresholds, c.applies_to, c.mode,
                 c.shares,
                 c.votes, c.pct_capital, c.pct_votes, c.text, c.thresholds_capital,
                 c.thresholds_votes, c.holder_form) for c in notice.crossings])
            cur.executemany(
                "INSERT INTO amf.holding (notice_id, seq, shares, votes, pct_capital, pct_votes, "
                "text, holding_date) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", [
                (nid, h.seq, h.shares, h.votes, h.pct_capital, h.pct_votes, h.text, h.date)
                for h in notice.holdings])
            cur.executemany("INSERT INTO amf.position VALUES "
                            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", [
                (nid, p.table, p.row, p.section, p.section_date, p.holder, p.footnotes,
                 p.shares, p.pct_capital, p.votes, p.pct_votes, p.is_total, p.text)
                for p in notice.positions])
            cur.executemany("INSERT INTO amf.footnote VALUES (%s, %s, %s)", [
                (nid, num, note) for num, note in sorted(notice.footnotes.items())])
            cur.executemany("INSERT INTO amf.document VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                            [_document_row(nid, d) for d in docs])
    return "loaded"


_NOTICE_COLUMNS = (
    "notice_id", "numero", "version", "langue", "domaine", "regulateur", "role_regulateur",
    "types_information", "types_document", "types_operation", "sous_type_document", "titre",
    "numero_soif", "marche", "instrument_financier", "annee_comptable", "index_year",
    "date_information", "date_publication", "date_mise_en_ligne", "date_creation", "date_action",
    "relations", "record", "kind", "title", "isin", "isin_suffix", "issuer", "market",
    "notice_date", "received", "complement_of", "declarant", "declarant_form",
    "declarant_address", "declarant_capacity", "declarant_controlled_by", "declarant_footnotes",
    "cause", "intent",
    "base_shares", "base_votes",
    "parse_status", "parser_version", "text", "pages", "document_sha256")
_INSERT_NOTICE = (f"INSERT INTO amf.notice ({', '.join(_NOTICE_COLUMNS)}) VALUES "
                  f"({', '.join(['%s'] * len(_NOTICE_COLUMNS))})")


def _document_row(nid: int, doc: Document) -> tuple:
    entry = doc.entry
    size = sha = None
    if doc.data is not None:
        size, sha = len(doc.data), hashlib.sha256(doc.data).hexdigest()
    return (nid, entry.get("nomFichier"), entry.get("path"), entry.get("format"),
            entry.get("accessible"), entry.get("docRegulateur"), size, sha)


def _notice_row(record: dict[str, Any], notice: amf_parse.Notice, text: str, pages: int,
                sha: str) -> tuple:
    r = record
    return (
        r["id"], r[_NUMERO], r.get(_VERSION), r.get("langue"), r.get("domaine"),
        r.get("regulateur"), r.get("roleRegulateur"), _list(r.get("typesInformation")),
        _list(r.get("typesDocument")), _list(r.get("typesOperation")),
        r.get("sousTypeDocument"), r.get("titre"), r.get("numeroSOIF"),
        _text(r.get("marche")), _text(r.get("instrumentFinancier")),
        _text(r.get("anneeComptable")), r.get("indexYear"),
        _date(r.get("dateInformation")), _moment(r.get("datePublication")),
        _moment(r.get("dateMiseEnLigne")), _moment(r.get("dateCreation")),
        _moment(r.get("dateAction")),
        _jsonb(r.get("relations")), Jsonb(r),
        notice.kind, notice.title, notice.isin, notice.isin_suffix, notice.issuer, notice.market,
        notice.date, notice.received, notice.complement_of or None, notice.declarant,
        notice.declarant_form, notice.declarant_address, notice.declarant_capacity,
        notice.declarant_controlled_by, notice.declarant_footnotes or None,
        notice.cause, notice.intent, notice.base_shares, notice.base_votes, notice.status,
        amf_parse.PARSER_VERSION, text, pages, sha)


def _jsonb(value: Any) -> Jsonb | None:
    return None if value is None else Jsonb(value)


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    return str(value)


def counts(conn: psycopg.Connection) -> dict[str, int]:
    """Notices held, fully read, and holders' lines."""
    notices, full, issuers = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE parse_status = 'full'), count(DISTINCT isin) "
        "FROM amf.notice").fetchone()
    positions = conn.execute("SELECT count(*) FROM amf.position").fetchone()[0]
    return {"notices": notices, "full": full, "issuers": issuers, "positions": positions}
