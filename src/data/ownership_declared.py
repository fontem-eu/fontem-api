"""Declared changes in who holds a listed company: the history behind a stake.

The graph keeps each holder's latest stake (``OWNS``, see
docs/ownership-model.md). The notices a holder files when it crosses a
threshold stay in the stats store, in each source's own schema: France's AMF
(``amf``, src/amf/store.py) today; the Netherlands' AFM and Germany's BaFin
when they are loaded. Each source here turns its schema into the same rows,
so a company page reads one list whatever the country:

    dataset, notice, date, kind, title, declarant, holder, direction ("up" /
    "down"), thresholds, applies_to ("capital" / "votes" / "both"),
    pct_capital, pct_votes, shares, votes, url

Rows are found by the company's ISINs (its listings), or by the notices its
``OWNS`` edges cite, for an issuer the graph does not list.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

import psycopg

logger = logging.getLogger(__name__)

#: At most this many rows per company, newest first.
LIMIT = 300

_AMF_DOCUMENTS = "https://bdif.amf-france.org/back/api/v1/documents/"
#: amf.crossing stores "up" / "down" (src/amf/parse.py); the notice's own words map too.
_DIRECTIONS = {"up": "up", "down": "down", "hausse": "up", "baisse": "down"}

_AMF_SQL = """
WITH target AS (
    SELECT DISTINCT isin FROM amf.notice
    WHERE isin = ANY(%(isins)s) OR numero = ANY(%(notices)s)
)
SELECT n.numero AS notice, n.notice_date AS date, n.kind, n.title, n.declarant,
       c.holder, c.direction, c.crossing_date, c.thresholds, c.applies_to,
       c.pct_capital, c.pct_votes, c.shares, c.votes,
       (SELECT d.path FROM amf.document d
        WHERE d.notice_id = n.notice_id AND coalesce(d.accessible, true)
        ORDER BY d.file LIMIT 1) AS path
FROM amf.notice n
JOIN target t ON t.isin = n.isin
LEFT JOIN amf.crossing c ON c.notice_id = n.notice_id
ORDER BY n.notice_date DESC NULLS LAST, n.numero DESC, c.seq
LIMIT %(limit)s
"""


def _number(value) -> float | None:
    return None if value is None else float(value)


def _amf_row(row: dict[str, Any]) -> dict[str, Any]:
    """An AMF notice (one row per crossing it declares) in the common shape."""
    when = row.get("crossing_date") or row.get("date")
    return {
        "dataset": "amf-bdif",
        "notice": row["notice"],
        "date": when.isoformat() if when else None,
        "kind": row.get("kind"),
        "title": row.get("title"),
        "declarant": row.get("declarant"),
        "holder": row.get("holder"),
        "direction": _DIRECTIONS.get((row.get("direction") or "").lower()),
        "thresholds": [_number(t) for t in row.get("thresholds") or []],
        "applies_to": row.get("applies_to"),
        "pct_capital": _number(row.get("pct_capital")),
        "pct_votes": _number(row.get("pct_votes")),
        "shares": _number(row.get("shares")),
        "votes": _number(row.get("votes")),
        "url": f"{_AMF_DOCUMENTS}{row['path']}" if row.get("path") else None,
    }


@dataclass(frozen=True)
class Source:
    """One country's declared-change notices: its schema, read as common rows."""
    dataset: str
    name: str
    url: str
    sql: str
    shape: Callable[[dict[str, Any]], dict[str, Any]]


SOURCES: tuple[Source, ...] = (
    Source(dataset="amf-bdif", name="AMF, threshold-crossing notices (BDIF)",
           url="https://bdif.amf-france.org/", sql=_AMF_SQL, shape=_amf_row),
)


def declared_changes(stats, isins: list[str], notices: list[str],
                     limit: int = LIMIT) -> list[dict[str, Any]]:
    """Every source's notices about these ISINs (or the issuers of these
    notices), newest first. A store that is not configured, or a source whose
    schema is not loaded in this environment, gives none."""
    if stats is None or not getattr(stats, "configured", False) or not (isins or notices):
        return []
    rows: list[dict[str, Any]] = []
    for source in SOURCES:
        try:
            found = stats.read_rows(source.sql, {"isins": isins, "notices": notices,
                                                 "limit": limit})
        except psycopg.errors.UndefinedTable:
            continue
        except psycopg.Error as exc:  # the page still renders without its history
            logger.warning("declared changes from %s unavailable: %s", source.dataset, exc)
            continue
        rows.extend(source.shape(r) for r in found)
    rows.sort(key=lambda r: (r["date"] or "", r["notice"]), reverse=True)
    return rows[:limit]
