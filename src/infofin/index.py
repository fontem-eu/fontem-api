"""France's regulated information (AMF, DILA "info-financière"): the index.

Every listed company's regulated information (results, annual and half-year
reports, voting rights, buybacks, inside information, prospectus notices…)
reaches the AMF through a distribution agent, and DILA publishes each piece
as an *information unit*: a metadata record and one content file. The
metadata of all of them, 2008 to today, is one Opendatasoft dataset,
``flux-amf-new-prod``, exported in bulk (jsonl) with a date filter; the
files sit under https://echanges.dila.gouv.fr/OPENDATA/AMF/ (cache.py).

A unit is keyed by its distribution agent and its id (UIN_IDT_UIN, a
counter and the day it was sent). Every field the record carries is kept:
in typed columns, and the record itself in ``raw``.

Tables of the stats store's ``infofin`` schema:

``infofin.unit``  one row per unit.
``infofin.type``  the AMF's document types ("Référentiel LOV"), French and
                  English labels.
``infofin.file``  the content files kept (cache.py).
``infofin.doc_read``, ``infofin.doc_number``  the PDFs read, and the official
                  numbers they print (reading.py).
``infofin.emitted`` what the graph was last told of each unit (graph.py).

Licence Ouverte 2.0. Re-users credit Info-financiere.gouv.fr/DILA, the
download URL, the file name and its date.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Iterator
from urllib.parse import urlencode

import psycopg

API = "https://www.info-financiere.gouv.fr/api/explore/v2.1/catalog/datasets"
DATASET = "flux-amf-new-prod"
TYPE_DATASET = "sous-type-dinformation"
FILES = "https://echanges.dila.gouv.fr/OPENDATA/AMF/"

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS infofin;
CREATE TABLE IF NOT EXISTS infofin.unit (
    agent           text NOT NULL,
    uin             text NOT NULL,
    issuer          text,
    lei             text,
    isin            text,
    ticker          text,
    market          text,
    country         text,
    amf_code        text,
    website         text,
    regulated_site  text,
    logo            text,
    sent_to_amf     timestamptz,
    sent_to_market  timestamptz,
    transmitted     timestamptz,
    title           text,
    language        text,
    type_code       text,
    type_codes      text[],
    type_fr         text,
    subtype_fr      text,
    type_en         text,
    subtype_en      text,
    diffusion       text,
    status          text,
    amends          text,
    distribution    text[],
    file            text,
    format          text,
    cac40           text,
    flux_version    text,
    lov_version     text,
    raw             jsonb NOT NULL,
    loaded_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agent, uin)
);
CREATE INDEX IF NOT EXISTS unit_lei_idx ON infofin.unit (lei);
CREATE INDEX IF NOT EXISTS unit_isin_idx ON infofin.unit (isin);
CREATE INDEX IF NOT EXISTS unit_sent_idx ON infofin.unit (sent_to_amf);
CREATE INDEX IF NOT EXISTS unit_type_idx ON infofin.unit (type_code);
CREATE INDEX IF NOT EXISTS unit_file_idx ON infofin.unit (file);
CREATE TABLE IF NOT EXISTS infofin.type (
    code        text PRIMARY KEY,
    type_fr     text,
    subtype_fr  text,
    type_en     text,
    subtype_en  text,
    raw         jsonb NOT NULL
);
COMMENT ON TABLE infofin.unit IS
    'Regulated information French listed companies filed with the AMF since 2008 '
    '(DILA info-financière, Licence Ouverte 2.0).';
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fontem_reader') THEN
        GRANT USAGE ON SCHEMA infofin TO fontem_reader;
        GRANT SELECT ON ALL TABLES IN SCHEMA infofin TO fontem_reader;
        ALTER DEFAULT PRIVILEGES IN SCHEMA infofin GRANT SELECT ON TABLES TO fontem_reader;
    END IF;
END $$;
"""
#: The API reads the schema as fontem_reader (a company page's capital,
#: src/data/company_capital.py), as it reads amf, esef and inpi: the tables and
#: views there now, and those the loader's later steps create.

COLUMNS = (
    "agent", "uin", "issuer", "lei", "isin", "ticker", "market", "country", "amf_code",
    "website", "regulated_site", "logo", "sent_to_amf", "sent_to_market", "transmitted",
    "title", "language", "type_code", "type_codes", "type_fr", "subtype_fr", "type_en",
    "subtype_en", "diffusion", "status", "amends", "distribution", "file", "format", "cac40",
    "flux_version", "lov_version", "raw",
)

_PLACEHOLDER_ISIN = "999999999999"
_PLACEHOLDER_TICKER = "99999999"
_LANGUAGES = {"français": "fr", "francais": "fr", "anglais": "en", "fr": "fr", "en": "en"}


#: The ESEF annual reports: units whose file is a zip.
ESEF_ONLY = 'fichierdecontenu_inf_fic_nom like "%.zip"'


def _params(since: datetime | None, where: str | None) -> dict[str, Any]:
    clauses = [c for c in (f'uin_dat_amf >= "{since.isoformat()}"' if since else None, where) if c]
    return {"where": " and ".join(clauses)} if clauses else {}


def export_url(*, since: datetime | None = None, where: str | None = None,
               limit: int | None = None, order_desc: bool = False) -> str:
    """The bulk export of the index (jsonl): the units sent to the AMF on or
    after ``since`` and matching ``where``, or all of them. A unit with no
    sending date (86k of 2008-2013) is in the full export only."""
    params = _params(since, where)
    if limit is not None:
        params["limit"] = limit
    if order_desc:
        params["order_by"] = "uin_dat_amf desc"
    query = f"?{urlencode(params)}" if params else ""
    return f"{API}/{DATASET}/exports/jsonl{query}"


def count_url(*, since: datetime | None = None, where: str | None = None) -> str:
    """How many units ``export_url`` with the same filter holds (``total_count``)."""
    return f"{API}/{DATASET}/records?{urlencode({**_params(since, where), 'limit': 0})}"


def type_export_url() -> str:
    """The AMF's document types, with their labels."""
    return f"{API}/{TYPE_DATASET}/exports/jsonl"


def _text(value: Any) -> str | None:
    text = " ".join(str(value).split()) if value is not None else ""
    return text or None


#: Dates outside these years are DILA's placeholders: 01/01/9999 "release
#: date unknown", 01/01/8888 "not released to the market", which the export
#: gives in UTC (8887-12-31T23:00:00+00:00).
REAL_YEARS = range(1990, 2101)


def real_date(text: str | None) -> bool:
    """A date whose year is a real one (not a placeholder)."""
    return bool(text) and text[:4].isdigit() and int(text[:4]) in REAL_YEARS


def _when(value: Any) -> str | None:
    """An ISO timestamp, or None for DILA's placeholders."""
    text = _text(value)
    return text if real_date(text) else None


def _codes(value: Any) -> list[str]:
    """INF_STP_INF: one code, or several as a JSON list in a string."""
    if isinstance(value, list):
        items = value
    else:
        text = _text(value) or ""
        try:
            items = json.loads(text) if text.startswith("[") else [text]
        except ValueError:
            items = [text]
    return [c for c in (_text(i) for i in items) if c]


def _list(value: Any) -> list[str] | None:
    if value is None:
        return None
    items = value if isinstance(value, list) else [value]
    return [t for t in (_text(i) for i in items) if t] or None


def _agent(record: dict) -> str | None:
    """The distribution agent: its code, or for units of 2008-2009 that lack
    it (1,518), the first folder of the file's path ("NDF/2009/01/...")."""
    agent = _text(record.get("identificationdiffuseur_idi_cod_dif"))
    if agent:
        return agent
    file = _text(record.get("fichierdecontenu_inf_fic_nom")) or ""
    return file.split("/", 1)[0] if "/" in file else None


def unit_key(record: dict) -> tuple[str, str] | None:
    """(agent, uin) of a record; None for one without them."""
    agent, uin = _agent(record), _text(record.get("uin_idt_uin"))
    return (agent, uin) if agent and uin else None


def amended_key(record: dict) -> str | None:
    """The unit a correction or addition refers to, as 'AGENT/UIN':
    INF_UPG_REL names its metadata file, 'MD' + agent + UIN + '.xml'."""
    rel = _text(record.get("informationdeposee_inf_upg_inf_inf_upg_rel")) or ""
    agent = _text(record.get("identificationdiffuseur_idi_cod_dif")) or ""
    if not rel.upper().startswith("MD"):
        return None
    body = rel[2:].removesuffix(".xml").removesuffix(".XML")
    for code in (agent, body[:3]):
        if code and body.startswith(code):
            return f"{code}/{body[len(code):]}"
    return None


def row(record: dict) -> tuple | None:
    """The ``infofin.unit`` row of an export record, in COLUMNS order."""
    agent, uin = _agent(record), _text(record.get("uin_idt_uin"))
    if not (agent and uin):
        return None
    file = _text(record.get("fichierdecontenu_inf_fic_nom")) or ""
    isin = _text(record.get("identificationsociete_iso_cd_isi"))
    ticker = _text(record.get("identificationsociete_iso_code_tkr_iso_cd_tkr"))
    codes = _codes(record.get("informationdeposee_inf_stp_inf"))
    primary = _text(record.get("informationdeposee_inf_stp_pri")) or (codes[0] if codes else None)
    language = _text(record.get("informationdeposee_inf_lng_inf"))
    values = {
        "agent": agent, "uin": uin,
        "issuer": _text(record.get("identificationsociete_iso_nom_soc")),
        "lei": _text(record.get("identificationsociete_iso_cd_lei")),
        "isin": None if isin == _PLACEHOLDER_ISIN else isin,
        "ticker": None if ticker == _PLACEHOLDER_TICKER else ticker,
        "market": _text(record.get("identificationsociete_iso_code_tkr_iso_cd_mch")),
        "country": _text(record.get("identificationsociete_iso_pay_ss")),
        "amf_code": _text(record.get("identificationsociete_iso_cd_amf")),
        "website": _text(record.get("identificationsociete_iso_url_int")),
        "regulated_site": _text(record.get("identificationsociete_iso_url_irg")),
        "logo": _text(record.get("identificationsociete_iso_url_log")),
        "sent_to_amf": _when(record.get("uin_dat_amf")),
        "sent_to_market": _when(record.get("uin_dat_mar")),
        "transmitted": _when(record.get("informationdeposee_inf_dat_emt")),
        "title": _text(record.get("informationdeposee_inf_tit_inf")),
        "language": _LANGUAGES.get((language or "").casefold(), language),
        "type_code": primary,
        "type_codes": codes or None,
        "type_fr": _text(record.get("type_d_information")),
        "subtype_fr": _text(record.get("sous_type_d_information")),
        "type_en": _text(record.get("type_of_information")),
        "subtype_en": _text(record.get("subtype_of_information")),
        "diffusion": _text(record.get("informationdeposee_inf_cod_dif")),
        "status": _text(record.get("informationdeposee_inf_upg_inf_inf_upg_sts")),
        "amends": amended_key(record),
        "distribution": _list(record.get("informationdeposee_inf_lst_dif")),
        "file": file or None,
        "format": file.rsplit(".", 1)[-1].lower() if "." in file else None,
        "cac40": _text(record.get("cac40")),
        "flux_version": _text(record.get("uin_ver_fin")),
        "lov_version": _text(record.get("uin_ver_lov")),
        "raw": json.dumps(record, ensure_ascii=False),
    }
    return tuple(values[c] for c in COLUMNS)


def type_row(record: dict) -> tuple | None:
    """The ``infofin.type`` row of a LOV record."""
    code = _text(record.get("codelov"))
    if not code:
        return None
    return (code, _text(record.get("type_d_information")),
            _text(record.get("sous_type_d_information")),
            _text(record.get("type_of_information")),
            _text(record.get("subtype_of_information")),
            json.dumps(record, ensure_ascii=False))


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create the schema and its tables (idempotent)."""
    with conn.transaction():
        conn.execute(SCHEMA_SQL)


_STAGE = ("CREATE TEMP TABLE IF NOT EXISTS new_unit (LIKE infofin.unit INCLUDING DEFAULTS) "
          "ON COMMIT DELETE ROWS")
_COLS = ", ".join(COLUMNS)
_MERGE = f"""
INSERT INTO infofin.unit ({_COLS}) SELECT DISTINCT ON (agent, uin) {_COLS} FROM new_unit
ORDER BY agent, uin
ON CONFLICT (agent, uin) DO UPDATE SET
    {", ".join(f"{c} = excluded.{c}" for c in COLUMNS[2:])}, loaded_at = now()
WHERE ({", ".join("infofin.unit." + c for c in COLUMNS[2:])})
    IS DISTINCT FROM ({", ".join("excluded." + c for c in COLUMNS[2:])})
"""


@dataclass
class Written:
    """What a write did."""

    read: int = 0
    changed: int = 0
    unkeyed: int = 0


def write(conn: psycopg.Connection, records: Iterable[dict], batch: int = 5000) -> Written:
    """Write records, a batch per transaction; a unit whose row would not
    change (its record, and what this module reads from it) is left as it is,
    so a re-read with a corrected reader rewrites only what it corrects."""
    out = Written()
    rows: list[tuple] = []
    for record in records:
        out.read += 1
        r = row(record)
        if r is None:
            out.unkeyed += 1
            continue
        rows.append(r)
        if len(rows) >= batch:
            out.changed += _write_rows(conn, rows)
            rows = []
    if rows:
        out.changed += _write_rows(conn, rows)
    return out


def _write_rows(conn: psycopg.Connection, rows: list[tuple]) -> int:
    with conn.transaction():
        conn.execute(_STAGE)
        with conn.cursor().copy(f"COPY new_unit ({_COLS}) FROM STDIN") as copy:
            for r in rows:
                copy.write_row(r)
        return conn.execute(_MERGE).rowcount


def write_types(conn: psycopg.Connection, records: Iterable[dict]) -> int:
    """Replace the document types."""
    rows = [r for r in map(type_row, records) if r]
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO infofin.type (code, type_fr, subtype_fr, type_en, subtype_en, raw) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (code) DO UPDATE SET "
            "type_fr = excluded.type_fr, subtype_fr = excluded.subtype_fr, "
            "type_en = excluded.type_en, subtype_en = excluded.subtype_en, raw = excluded.raw",
            rows)
    return len(rows)


def jsonl(lines: Iterable[bytes | str]) -> Iterator[dict]:
    """Records of a jsonl stream; a blank line is skipped."""
    for line in lines:
        text = line.decode("utf-8") if isinstance(line, bytes) else line
        if text.strip():
            yield json.loads(text)


def newest_sent(conn: psycopg.Connection) -> datetime | None:
    """The latest sending date held."""
    return conn.execute("SELECT max(sent_to_amf) FROM infofin.unit").fetchone()[0]
