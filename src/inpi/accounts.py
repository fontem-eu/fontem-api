"""The annual accounts French companies file with the registry, as INPI
publishes them ("comptes annuels", RNE), in the stats store's ``inpi``
schema (France source 3, gitops#817).

INPI's stock is one zip of ``stock_NNNNNN.json`` entries, each a JSON list
of filings. A filing is the registry's identity block (``identite``) and,
when the accounts were keyed in, every line of the tax return forms
("liasse") as ``{code, m1, m2, m3, m4}``: the code names the line (``DL``
equity, ``HN`` net result...), m1-m4 its columns, whose meaning depends on
the page (assets: gross, depreciation, net N, net N-1; liabilities and the
income statement's second page: N, N-1; its first page: France, export,
total N, total N-1). ``src/inpi/codes.json`` is INPI's dictionary of codes
per account type (C complete, S simplified, K consolidated, B banks, A
insurance, AC agricultural), from its manual (v4.0, May 2024).

``inpi.account``      one row per filing: every identity and top-level field
                      typed, and ``items``: {code: [m1, m2, m3, m4]} as
                      numbers (euros), trailing empty columns left out.
``inpi.key_figures``  the headline figures of C, S and K accounts, each read
                      from its own code and column.
``inpi.stock``        each stock file loaded whole: when, and what it held.

Filings are keyed by INPI's ``id``; a filing already held with the same
``updatedAt`` is left as it is, so a reload rewrites only what INPI changed.
codeConfidentialite 2 withholds the income statement, 3 is a simplified
publication, 4 withholds the auditor's report; confidential filings (1) are
not in the stock (one of 6.6M in March 2026).

Some entries of the stock end without their closing bracket (40 of 1,437
in March 2026); they are read filing by filing (``decode_entry``).
"""
from __future__ import annotations

import json
import logging
import zipfile
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)

CODES_FILE = Path(__file__).with_name("codes.json")
COLUMNS_M = ("m1", "m2", "m3", "m4")

#: Filings whose keys cannot be trusted; the DQ check reads the same
#: predicate through the partial index below.
BAD_KEYS = "siren !~ '^[0-9]{9}$' OR date_cloture IS NULL"

SCHEMA_SQL = f"""
CREATE SCHEMA IF NOT EXISTS inpi;
CREATE TABLE IF NOT EXISTS inpi.account (
    account_id               text PRIMARY KEY,
    siren                    text NOT NULL,
    denomination             text,
    date_cloture             date,
    type_bilan               text,
    date_depot               date,
    num_chrono               text,
    num_nat                  text,
    confidentiality          text,
    deleted                  boolean NOT NULL DEFAULT false,
    updated_at               timestamptz,
    bilan_version            text,
    identite_siren           text,
    date_cloture_exercice    date,
    code_greffe              text,
    num_depot                text,
    num_gestion              text,
    code_activite            text,
    date_cloture_exercice_n1 date,
    duree_exercice_n         smallint,
    duree_exercice_n1        smallint,
    identite_date_depot      date,
    code_saisie              text,
    code_type_bilan          text,
    code_devise              text,
    code_origine_devise      text,
    code_confidentialite     smallint,
    code_valideur            text,
    info_traitement          text,
    identite_denomination    text,
    adresse                  text,
    items                    jsonb,
    pages                    smallint[],
    odd_values               jsonb,
    extra                    jsonb,
    stock_file               text,
    loaded_at                timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS account_siren_idx ON inpi.account (siren, date_cloture);
CREATE INDEX IF NOT EXISTS account_cloture_idx ON inpi.account (date_cloture);
CREATE INDEX IF NOT EXISTS account_bad_keys_idx ON inpi.account (account_id) WHERE {BAD_KEYS};
CREATE TABLE IF NOT EXISTS inpi.stock (
    stock_file  text PRIMARY KEY,
    bytes       bigint,
    sha256      text,
    entries     integer,
    filings     bigint,
    counts      jsonb,
    started_at  timestamptz,
    finished_at timestamptz
);
CREATE OR REPLACE FUNCTION inpi.item(items jsonb, code text, col integer) RETURNS numeric
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS $$ SELECT (items -> code ->> (col - 1))::numeric $$;
COMMENT ON FUNCTION inpi.item(jsonb, text, integer) IS
    'Column col (1-4: m1-m4) of the liasse line code, or NULL.';
CREATE OR REPLACE VIEW inpi.key_figures AS
SELECT a.account_id, a.siren, a.denomination, a.date_cloture, a.type_bilan,
       a.duree_exercice_n AS months, a.code_devise AS currency, a.code_confidentialite,
       a.date_depot,
       CASE a.type_bilan WHEN 'S' THEN inpi.item(a.items, '120', 3)
            ELSE inpi.item(a.items, 'DA', 1) END AS capital,
       CASE a.type_bilan WHEN 'S' THEN inpi.item(a.items, '142', 3)
            ELSE inpi.item(a.items, 'DL', 1) END AS equity,
       CASE a.type_bilan WHEN 'S' THEN inpi.item(a.items, '110', 3)
            ELSE inpi.item(a.items, 'CO', 3) END AS total_assets,
       CASE a.type_bilan WHEN 'S' THEN inpi.item(a.items, '180', 3)
            ELSE inpi.item(a.items, 'EE', 1) END AS total_liabilities,
       CASE WHEN a.type_bilan <> 'S' AND (a.items ? 'CS' OR a.items ? 'CU')
            THEN coalesce(inpi.item(a.items, 'CS', 3), 0) + coalesce(inpi.item(a.items, 'CU', 3), 0)
            END AS participations,
       CASE WHEN a.type_bilan <> 'S' THEN inpi.item(a.items, 'FJ', 3)
            WHEN a.items ? '210' OR a.items ? '214' OR a.items ? '218'
            THEN coalesce(inpi.item(a.items, '210', 1), 0) + coalesce(inpi.item(a.items, '214', 1), 0)
               + coalesce(inpi.item(a.items, '218', 1), 0) END AS revenue,
       CASE WHEN a.type_bilan <> 'S' THEN inpi.item(a.items, 'GW', 3)
            WHEN a.items ? '270'
            THEN inpi.item(a.items, '270', 1) + coalesce(inpi.item(a.items, '280', 1), 0)
               - coalesce(inpi.item(a.items, '294', 1), 0) END AS result_before_tax,
       CASE a.type_bilan WHEN 'S' THEN inpi.item(a.items, '306', 1)
            ELSE inpi.item(a.items, 'HK', 1) END AS corporate_tax,
       CASE a.type_bilan WHEN 'S' THEN coalesce(inpi.item(a.items, '310', 1),
                                                 inpi.item(a.items, '136', 3))
            WHEN 'K' THEN coalesce(inpi.item(a.items, 'R6', 1), inpi.item(a.items, 'HN', 1))
            ELSE inpi.item(a.items, 'HN', 1) END AS net_result,
       CASE a.type_bilan WHEN 'K' THEN coalesce(inpi.item(a.items, 'R8', 1),
                                                 inpi.item(a.items, 'P2', 1))
            END AS net_result_group,
       CASE WHEN a.type_bilan <> 'S' THEN inpi.item(a.items, 'GJ', 3)
            END AS income_from_participations,
       CASE a.type_bilan WHEN 'S' THEN inpi.item(a.items, '280', 1)
            ELSE inpi.item(a.items, 'GP', 3) END AS financial_income
FROM inpi.account a
WHERE NOT a.deleted AND a.type_bilan IN ('C', 'S', 'K');
COMMENT ON SCHEMA inpi IS
    'Annual accounts filed with the French registry (INPI, RNE). Licence Ouverte 2.0.';
COMMENT ON VIEW inpi.key_figures IS
    'Headline figures of complete (C), simplified (S) and consolidated (K) accounts, in the '
    'filing currency. S: revenue = 210 + 214 + 218, result before tax = 270 + 280 - 294; '
    'participations and income from participations are not on the simplified forms. '
    'Holdings often key dividends received under other financial income, not GJ: '
    'financial_income is the total.';
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fontem_reader') THEN
        GRANT USAGE ON SCHEMA inpi TO fontem_reader;
        GRANT SELECT ON ALL TABLES IN SCHEMA inpi TO fontem_reader;
        GRANT EXECUTE ON FUNCTION inpi.item(jsonb, text, integer) TO fontem_reader;
    END IF;
END $$;
"""

#: Fields read into columns of their own; any other goes to ``extra``.
_TOP = ("id", "siren", "denomination", "dateCloture", "typeBilan", "dateDepot", "numChrono",
        "numNat", "numDepot", "confidentiality", "deleted", "updatedAt", "bilanSaisi")
_IDENTITE = ("siren", "dateClotureExercice", "codeGreffe", "numDepot", "numGestion",
             "codeActivite", "dateClotureExerciceNMoins1", "dureeExerciceN",
             "dureeExerciceNMoins1", "dateDepot", "codeSaisie", "codeTypeBilan", "codeDevise",
             "codeOrigineDevise", "codeConfidentialite", "codeValideur", "infoTraitement",
             "denomination", "adresse")

COLUMNS = (
    "account_id", "siren", "denomination", "date_cloture", "type_bilan", "date_depot",
    "num_chrono", "num_nat", "confidentiality", "deleted", "updated_at", "bilan_version",
    "identite_siren", "date_cloture_exercice", "code_greffe", "num_depot", "num_gestion",
    "code_activite", "date_cloture_exercice_n1", "duree_exercice_n", "duree_exercice_n1",
    "identite_date_depot", "code_saisie", "code_type_bilan", "code_devise",
    "code_origine_devise", "code_confidentialite", "code_valideur", "info_traitement",
    "identite_denomination", "adresse", "items", "pages", "odd_values", "extra", "stock_file")


# ---------------------------------------------------------------------------
# Reading a filing
# ---------------------------------------------------------------------------

def number(value: Any) -> int | None:
    """A liasse amount: INPI writes zero-padded whole euros as text
    ("000000032300000", "-00000001000000"); empty is no amount. Anything
    else is not an amount: None (the caller keeps the raw text)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    digits = text[1:] if text[0] in "+-" else text
    if not digits.isascii() or not digits.isdigit():
        return None
    return int(text)


def _date(value: Any) -> str | None:
    """YYYY-MM-DD, or None for anything else (INPI writes "-0001-11-30" for
    no previous closing)."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        day = date.fromisoformat(value[:10])
    except ValueError:
        return None
    return day.isoformat() if day.year >= 1900 else None


def _moment(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _small(value: Any) -> int | None:
    n = number(value)
    return n if n is not None and -32768 <= n <= 32767 else None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value)
    return text if text.strip() else None


def _trim(values: list[int | None]) -> list[int | None]:
    while values and values[-1] is None:
        values.pop()
    return values


@dataclass(frozen=True)
class Liasse:
    """A filing's liasse lines."""
    items: dict[str, list[int | None]]
    pages: list[int]
    odd: dict[str, list[str]]


def _line(line: dict[str, Any]) -> tuple[list[int | None], list[str]]:
    """One liasse line's m1-m4 as amounts, and the values that are not."""
    raws = [line.get(key) for key in COLUMNS_M]
    values = [number(raw) for raw in raws]
    odd = [str(raw) for raw, value in zip(raws, values)
           if value is None and raw not in (None, "")]
    return values, odd


def read_items(filing: dict[str, Any]) -> Liasse:
    """{code: [m1, m2, m3, m4]} of every line with an amount (trailing
    empty columns left out), the pages present, and any value that is not
    an amount, kept as written. A code met twice keeps its first amounts."""
    bilan = (filing.get("bilanSaisi") or {}).get("bilan") or {}
    pages = (bilan.get("detail") or {}).get("pages") or []
    items: dict[str, list[int | None]] = {}
    odd: dict[str, list[str]] = {}
    for line in (li for page in pages for li in page.get("liasses") or []):
        code = line.get("code")
        if not code or code in items:
            continue
        values, unread = _line(line)
        if unread:
            odd.setdefault(code, []).extend(unread)
        if any(v is not None for v in values):
            items[code] = _trim(values)
    numbers = {number(page.get("numero")) for page in pages}
    return Liasse(items, sorted(n for n in numbers if n is not None), odd)


def siren(value: Any) -> str | None:
    """A SIREN: nine digits, else None."""
    text = str(value or "").strip()
    return text if len(text) == 9 and text.isascii() and text.isdigit() else None


def account_row(filing: dict[str, Any], stock_file: str) -> tuple | None:
    """The inpi.account row of one filing; None without an id, a SIREN or a
    closing date (no one could find or read it)."""
    saisi = filing.get("bilanSaisi") or {}
    bilan = saisi.get("bilan") or {}
    ident = bilan.get("identite") or {}
    company = siren(filing.get("siren"))
    closing = _date(filing.get("dateCloture")) or _date(ident.get("dateClotureExercice"))
    if not filing.get("id") or company is None or closing is None:
        return None
    lines = read_items(filing)
    num_depot = _text(ident.get("numDepot")) or _text(filing.get("numDepot"))
    extra = {k: v for k, v in filing.items() if k not in _TOP}
    if filing.get("numDepot") and _text(filing["numDepot"]) != num_depot:
        extra["numDepot"] = filing["numDepot"]
    extra.update({f"identite.{k}": v for k, v in ident.items() if k not in _IDENTITE})
    extra.update({f"bilanSaisi.{k}": v for k, v in saisi.items() if k not in ("bilan", "version")})
    extra.update({f"bilan.{k}": v for k, v in bilan.items() if k not in ("identite", "detail")})
    type_bilan = filing.get("typeBilan") or ident.get("codeTypeBilan")
    return (
        str(filing["id"]), company, _text(filing.get("denomination")), closing, type_bilan,
        _date(filing.get("dateDepot")), _text(filing.get("numChrono")),
        _text(filing.get("numNat")), _text(filing.get("confidentiality")),
        bool(filing.get("deleted")), _moment(filing.get("updatedAt")),
        _text(saisi.get("version")),
        _text(ident.get("siren")), _date(ident.get("dateClotureExercice")),
        _text(ident.get("codeGreffe")), num_depot,
        _text(ident.get("numGestion")), _text(ident.get("codeActivite")),
        _date(ident.get("dateClotureExerciceNMoins1")), _small(ident.get("dureeExerciceN")),
        _small(ident.get("dureeExerciceNMoins1")), _date(ident.get("dateDepot")),
        _text(ident.get("codeSaisie")), _text(ident.get("codeTypeBilan")),
        _text(ident.get("codeDevise")), _text(ident.get("codeOrigineDevise")),
        _small(ident.get("codeConfidentialite")), _text(ident.get("codeValideur")),
        _text(ident.get("infoTraitement")),
        _text(ident.get("denomination")), _text(ident.get("adresse")),
        Jsonb(lines.items) if lines.items else None, lines.pages or None,
        Jsonb(lines.odd) if lines.odd else None, Jsonb(extra) if extra else None,
        stock_file)


# ---------------------------------------------------------------------------
# Reading the stock
# ---------------------------------------------------------------------------

_DECODER = json.JSONDecoder()


def decode_entry(text: str) -> tuple[list[dict[str, Any]], bool]:
    """One entry's filings, and whether it had to be recovered. Some
    entries of the 2026-03-20 stock end without their closing bracket
    (``...},`` and nothing); those are read filing by filing, and a filing
    cut short at the end is dropped."""
    try:
        filings = json.loads(text)
    except json.JSONDecodeError:
        pass
    else:
        return (filings if isinstance(filings, list) else [filings]), False
    filings, pos, end = [], text.find("[") + 1, len(text)
    while 0 < pos < end:
        while pos < end and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= end or text[pos] == "]":
            break
        try:
            filing, pos = _DECODER.raw_decode(text, pos)
        except json.JSONDecodeError:
            break
        filings.append(filing)
    return filings, True


@dataclass(frozen=True)
class Entry:
    """One stock entry, read."""
    name: str
    filings: list[dict[str, Any]]
    recovered: bool


def entries(stock: Path, first: int = 0) -> Iterator[Entry]:
    """The stock's entries in order (the first ``first`` only, when set)."""
    with zipfile.ZipFile(stock) as archive:
        names = sorted(i.filename for i in archive.infolist() if i.filename.endswith(".json"))
        if first:
            names = names[:first]
        for name in names:
            filings, recovered = decode_entry(archive.read(name).decode("utf-8"))
            yield Entry(name, filings, recovered)


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

def ensure_schema(conn: psycopg.Connection) -> None:
    """Create the schema, tables, view and grants (idempotent)."""
    with conn.transaction():
        conn.execute(SCHEMA_SQL)


_STAGE = "inpi_stage"
_UPDATE = ", ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS if c != "account_id")
_LATEST = (f"SELECT DISTINCT ON (account_id) {', '.join(COLUMNS)} FROM {_STAGE} "
           "ORDER BY account_id, updated_at DESC NULLS LAST")
_COUNT_SQL = (f"SELECT count(*) FILTER (WHERE a.account_id IS NULL), "
              f"count(*) FILTER (WHERE a.account_id IS NOT NULL "
              f"AND a.updated_at IS DISTINCT FROM s.updated_at), count(*) "
              f"FROM ({_LATEST}) s LEFT JOIN inpi.account a USING (account_id)")
_UPSERT_SQL = (f"INSERT INTO inpi.account ({', '.join(COLUMNS)}) {_LATEST} "
               f"ON CONFLICT (account_id) DO UPDATE SET {_UPDATE}, loaded_at = now() "
               "WHERE inpi.account.updated_at IS DISTINCT FROM EXCLUDED.updated_at")


def upsert(conn: psycopg.Connection, rows: list[tuple]) -> Counter:
    """Stage the rows and write those new or changed (another updatedAt);
    returns new, changed, unchanged and duplicates (an id twice in the batch)."""
    outcome: Counter = Counter()
    if not rows:
        return outcome
    with conn.transaction():
        conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS {_STAGE} "
                     "(LIKE inpi.account INCLUDING DEFAULTS) ON COMMIT DELETE ROWS")
        with conn.cursor().copy(f"COPY {_STAGE} ({', '.join(COLUMNS)}) FROM STDIN") as copy:
            for row in rows:
                copy.write_row(row)
        new, changed, distinct = conn.execute(_COUNT_SQL).fetchone()
        conn.execute(_UPSERT_SQL)
    outcome.update({"new": new, "changed": changed, "unchanged": distinct - new - changed,
                    "duplicates": len(rows) - distinct})
    return outcome


_TYPE, _CONF, _DELETED, _ODD = (COLUMNS.index(c) for c in (
    "type_bilan", "code_confidentialite", "deleted", "odd_values"))


def tally(row: tuple, outcome: Counter) -> None:
    """Count one row by type, confidentiality, deletion and odd values."""
    outcome[f"type_{row[_TYPE]}"] += 1
    outcome[f"confidentiality_{row[_CONF]}"] += 1
    outcome["deleted"] += row[_DELETED]
    outcome["odd_values"] += row[_ODD] is not None


@dataclass(frozen=True)
class Slice:
    """Which filings to load: the first ``entries`` entries, these
    ``sirens``, at most ``limit`` filings (0: no bound)."""
    entries: int = 0
    sirens: frozenset[str] = frozenset()
    limit: int = 0

    @property
    def whole(self) -> bool:
        """The whole stock."""
        return not (self.entries or self.sirens or self.limit)


def _rows(entry: Entry, stock_file: str, only: Slice, outcome: Counter) -> Iterable[tuple]:
    for filing in entry.filings:
        if only.sirens and str(filing.get("siren")) not in only.sirens:
            continue
        row = account_row(filing, stock_file)
        if row is None:
            outcome["unreadable"] += 1
            continue
        yield row


def load_stock(conn: psycopg.Connection, stock: Path, only: Slice = Slice(),
               batch: int = 10000) -> Counter:
    """Load one stock file (or a slice of it); returns the counts."""
    outcome: Counter = Counter()
    pending: list[tuple] = []
    for entry in entries(stock, only.entries):
        outcome["entries"] += 1
        outcome["entries_recovered"] += entry.recovered
        outcome["filings_read"] += len(entry.filings)
        for row in _rows(entry, stock.name, only, outcome):
            if only.limit and outcome["filings"] >= only.limit:
                break
            outcome["filings"] += 1
            tally(row, outcome)
            pending.append(row)
        if len(pending) >= batch:
            outcome.update(upsert(conn, pending))
            pending = []
        if outcome["entries"] % 50 == 0:
            logger.info("%d entries, %d filings: %d new, %d changed, %d unchanged",
                        outcome["entries"], outcome["filings"], outcome["new"],
                        outcome["changed"], outcome["unchanged"])
        if only.limit and outcome["filings"] >= only.limit:
            break
    outcome.update(upsert(conn, pending))
    return outcome


def stock_loaded(conn: psycopg.Connection, stock_file: str) -> bool:
    """True when this stock file was loaded whole already."""
    row = conn.execute("SELECT finished_at FROM inpi.stock WHERE stock_file = %s",
                       (stock_file,)).fetchone()
    return bool(row and row[0])


def record_stock(conn: psycopg.Connection, stock: Path, manifest: dict[str, Any] | None,
                 outcome: Counter, started_at: datetime) -> None:
    """Note a whole stock file as loaded."""
    manifest = manifest or {}
    conn.execute(
        "INSERT INTO inpi.stock (stock_file, bytes, sha256, entries, filings, counts, "
        "started_at, finished_at) VALUES (%s, %s, %s, %s, %s, %s, %s, now()) "
        "ON CONFLICT (stock_file) DO UPDATE SET bytes = EXCLUDED.bytes, sha256 = "
        "EXCLUDED.sha256, entries = EXCLUDED.entries, filings = EXCLUDED.filings, counts = "
        "EXCLUDED.counts, started_at = EXCLUDED.started_at, finished_at = now()",
        (stock.name, manifest.get("bytes"), manifest.get("sha256"), outcome["entries"],
         outcome["filings"], Jsonb(dict(outcome)), started_at))


def held(conn: psycopg.Connection) -> dict[str, Any]:
    """What the store holds: filings and the newest closing."""
    filings, newest = conn.execute(
        "SELECT count(*), max(date_cloture) FROM inpi.account").fetchone()
    return {"filings": filings, "newest_closing": newest.isoformat() if newest else None}


def codes() -> dict[str, Any]:
    """INPI's dictionary: {source, types: {type: {section, codes: {code:
    {label, page, page_name, columns}}}}}."""
    return json.loads(CODES_FILE.read_text(encoding="utf-8"))
