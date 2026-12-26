"""A listed company's capital, as its regulated filings state it.

From the stats store's ``infofin`` schema (France's DILA info-financière, read by
fontem-api src/infofin with info-financiere-parser), for the company's records
(its SAME_AS class, as the graph files units to any of them):

  share_counts    shares and voting rights (gross, net) by date, from the monthly
                  notices (AMF general regulation 223-16), newest first
  owners_tables   the owners' tables of its annual reports, one a date, every row as
                  printed by one filing (the one whose checks hold best, then the
                  latest: two reports restating a year spell its holders their own
                  ways): holders, groups and their members, the public, treasury
                  shares, employees; who a named row is (``party``: person, family,
                  company) as the parser tells it. Persons and families are names on
                  a page here, never links (the owner, 2026-12-25)
  buybacks        its buyback programmes (one a general meeting), the shares and cash
                  of its liquidity contract by date, what the contract bought and sold
                  by period (half years, mostly), and its own trades by month and side
                  (a trade or a period several notices report counts once)

Every row links to the PDF it was read from. A store that is not configured, or an
environment without the schema, gives empty lists: the page renders without them.
"""
from __future__ import annotations

import json
import logging
from collections import Counter
from typing import Any

import psycopg

from src.data.graph.company_ownership import report_url

logger = logging.getLogger(__name__)

#: Rows at most, per list.
SHARE_COUNT_LIMIT = 400
#: Owners' tables (dates) at most, newest first.
TABLE_LIMIT = 30
PROGRAMME_LIMIT = 30
POSITION_LIMIT = 60
MONTH_LIMIT = 360
PERIOD_LIMIT = 120

SHARE_COUNTS = """
SELECT DISTINCT ON (count_date) count_date, shares, votes_gross, votes_net, votes,
       shares_without_votes, consistent, file, page
FROM infofin.company_share_count WHERE company = ANY(%(gids)s)
ORDER BY count_date DESC, transmitted DESC NULLS LAST
LIMIT %(limit)s
"""

OWNERS_TABLES = """
WITH tables AS (
    SELECT DISTINCT ON (coalesce(t.table_date, make_date(t.table_year, 12, 31)))
           t.file, t.seq, coalesce(t.table_date, make_date(t.table_year, 12, 31)) AS as_of,
           t.table_date IS NULL AS year_only, t.checks, t.total_shares
    FROM infofin.shareholder_table t
    JOIN infofin.unit u ON u.file = t.file
    JOIN infofin.emitted e ON (e.agent, e.uin) = (u.agent, u.uin)
    WHERE e.company = ANY(%(gids)s) AND (t.table_date IS NOT NULL OR t.table_year IS NOT NULL)
    ORDER BY coalesce(t.table_date, make_date(t.table_year, 12, 31)) DESC,
             (SELECT count(*) FROM jsonb_each(t.checks) c WHERE c.value = 'true') DESC,
             u.transmitted DESC NULLS LAST, t.file, t.seq
), latest AS (SELECT * FROM tables ORDER BY as_of DESC LIMIT %(limit)s)
SELECT l.as_of, l.year_only, h.name, h.kind, h.party, h.grp, h.shares, h.pct_capital,
       coalesce(h.votes_gross, h.votes) AS votes,
       coalesce(h.pct_votes_gross, h.pct_votes) AS pct_votes, h.votes_net, h.pct_votes_net,
       h.consistent, l.checks, l.total_shares, h.file, h.page
FROM latest l JOIN infofin.shareholder h USING (file, seq)
WHERE h.kind <> 'total'
ORDER BY l.as_of DESC, h.row_no
"""

PROGRAMMES = """
SELECT p.meeting, max(p.max_percent) AS max_percent, max(p.max_shares) AS max_shares,
       max(p.max_price) AS max_price, max(p.max_amount) AS max_amount,
       max(p.months) AS months, max(p.held_shares) AS held_shares,
       max(p.held_percent) AS held_percent,
       (array_agg(p.file ORDER BY p.max_shares IS NULL, u.transmitted DESC))[1] AS file,
       (array_agg(p.page ORDER BY p.max_shares IS NULL, u.transmitted DESC))[1] AS page
FROM infofin.buyback_programme p JOIN infofin.unit u ON u.file = p.file
JOIN infofin.emitted e ON (e.agent, e.uin) = (u.agent, u.uin)
WHERE e.company = ANY(%(gids)s)
GROUP BY p.meeting
ORDER BY p.meeting DESC NULLS LAST
LIMIT %(limit)s
"""

POSITIONS = """
SELECT DISTINCT ON (p.position_date) p.position_date, p.shares, p.cash, p.currency,
       p.file, p.page
FROM infofin.buyback_position p JOIN infofin.unit u ON u.file = p.file
JOIN infofin.emitted e ON (e.agent, e.uin) = (u.agent, u.uin)
WHERE e.company = ANY(%(gids)s) AND p.role = 'current' AND p.position_date IS NOT NULL
ORDER BY p.position_date DESC, u.transmitted DESC NULLS LAST
LIMIT %(limit)s
"""

PERIODS = """
SELECT DISTINCT ON (f.period_end, f.period_start, f.side) f.period_start, f.period_end, f.side,
       f.shares, f.amount, f.trades, f.currency, f.file, f.page
FROM infofin.buyback_flow f JOIN infofin.unit u ON u.file = f.file
JOIN infofin.emitted e ON (e.agent, e.uin) = (u.agent, u.uin)
WHERE e.company = ANY(%(gids)s) AND f.period_end IS NOT NULL
ORDER BY f.period_end DESC, f.period_start DESC, f.side, u.transmitted DESC NULLS LAST
LIMIT %(limit)s
"""

MONTHLY_TRADES = """
WITH t AS (
    SELECT DISTINCT ON (t.day, t.side, coalesce(t.venue, ''), t.shares, t.price)
           t.day, t.side, t.shares, coalesce(t.amount, t.shares * t.price) AS amount
    FROM infofin.buyback_trade t JOIN infofin.unit u ON u.file = t.file
    JOIN infofin.emitted e ON (e.agent, e.uin) = (u.agent, u.uin)
    WHERE e.company = ANY(%(gids)s) AND NOT t.single
    ORDER BY t.day, t.side, coalesce(t.venue, ''), t.shares, t.price
)
SELECT date_trunc('month', day)::date AS month, coalesce(side, 'unknown') AS side,
       sum(shares) AS shares, sum(amount) AS amount, count(DISTINCT day) AS days
FROM t GROUP BY 1, 2 ORDER BY 1 DESC, 2
LIMIT %(limit)s
"""


def _num(value) -> float | None:
    return None if value is None else float(value)


def _day(value) -> str | None:
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else value


def _read(stats, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        return list(stats.read_rows(sql, params))
    except psycopg.errors.UndefinedTable:
        return []
    except psycopg.Error as exc:  # the page still renders without this part
        logger.warning("company capital read failed: %s", exc)
        return []


def _share_count(r: dict[str, Any]) -> dict[str, Any]:
    return {"date": _day(r["count_date"]), "shares": _num(r["shares"]),
            "votes_gross": _num(r["votes_gross"]), "votes_net": _num(r["votes_net"]),
            "votes": _num(r["votes"]), "without_votes": _num(r.get("shares_without_votes")),
            "consistent": r.get("consistent"), "url": report_url(r.get("file"), r.get("page"))}


def _owner_row(r: dict[str, Any]) -> dict[str, Any]:
    return {"name": r["name"], "kind": r["kind"], "party": r.get("party"),
            "group": r.get("grp"), "shares": _num(r["shares"]),
            "pct_capital": _num(r["pct_capital"]), "votes": _num(r["votes"]),
            "pct_votes": _num(r["pct_votes"]), "votes_net": _num(r["votes_net"]),
            "pct_votes_net": _num(r["pct_votes_net"]), "consistent": r.get("consistent")}


def _size(row: dict[str, Any]) -> float:
    """A sort key, the largest first: capital, else votes, else last."""
    for key in ("pct_capital", "pct_votes"):
        if row[key] is not None:
            return -row[key]
    return 1.0


def _ordered(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The largest first, each group's members right after it."""
    top = sorted((r for r in rows if not r["group"]), key=_size)
    members: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        if r["group"]:
            members.setdefault(r["group"].lower(), []).append(r)
    out: list[dict[str, Any]] = []
    for r in top:
        out.append(r)
        out.extend(sorted(members.pop(r["name"].lower(), []), key=_size))
    for rest in members.values():  # a member whose group's own row is not in the table
        out.extend(sorted(rest, key=_size))
    return out


def _checks_hold(checks) -> bool | None:
    if isinstance(checks, str):
        try:
            checks = json.loads(checks)
        except ValueError:
            return None
    if not isinstance(checks, dict) or not checks:
        return None
    return all(bool(v) for v in checks.values())


def _tables(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_date: dict[Any, list[dict[str, Any]]] = {}
    for r in rows:
        by_date.setdefault(r["as_of"], []).append(r)
    out = []
    for as_of in sorted(by_date, reverse=True):
        found = by_date[as_of]
        file, page = Counter((r.get("file"), r.get("page")) for r in found).most_common(1)[0][0]
        out.append({"date": _day(as_of), "year_only": bool(found[0].get("year_only")),
                    "total_shares": _num(found[0].get("total_shares")),
                    "checks_hold": _checks_hold(found[0].get("checks")),
                    "url": report_url(file, page),
                    "rows": _ordered([_owner_row(r) for r in found])})
    return out


def _programme(r: dict[str, Any]) -> dict[str, Any]:
    return {"meeting": _day(r["meeting"]), "max_percent": _num(r["max_percent"]),
            "max_shares": _num(r["max_shares"]), "max_price": _num(r["max_price"]),
            "max_amount": _num(r["max_amount"]), "months": r.get("months"),
            "held_shares": _num(r["held_shares"]), "held_percent": _num(r["held_percent"]),
            "url": report_url(r.get("file"), r.get("page"))}


def _position(r: dict[str, Any]) -> dict[str, Any]:
    return {"date": _day(r["position_date"]), "shares": _num(r["shares"]),
            "cash": _num(r["cash"]), "currency": r.get("currency"),
            "url": report_url(r.get("file"), r.get("page"))}


def _periods(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row a period of the liquidity contract, its purchases and its sales side by side."""
    out: dict[tuple, dict[str, Any]] = {}
    for r in rows:
        key = (_day(r["period_start"]), _day(r["period_end"]))
        period = out.setdefault(key, {"start": key[0], "end": key[1], "currency": r.get("currency"),
                                      "bought": None, "sold": None,
                                      "url": report_url(r.get("file"), r.get("page"))})
        side = {"buy": "bought", "sell": "sold"}.get(r["side"])
        if side:
            period[side] = {"shares": _num(r["shares"]), "amount": _num(r["amount"]),
                            "trades": r.get("trades")}
    return list(out.values())


def _month(r: dict[str, Any]) -> dict[str, Any]:
    shares, amount = _num(r["shares"]), _num(r["amount"])
    return {"month": _day(r["month"])[:7], "side": r["side"], "shares": shares,
            "amount": amount, "days": r["days"],
            "average_price": round(amount / shares, 4) if shares and amount else None}


def company_capital(stats, gids: list[str]) -> dict[str, Any]:
    """Share counts, owners' tables and buybacks of a company's records."""
    empty: dict[str, Any] = {"share_counts": [], "owners_tables": [],
                             "buybacks": {"programmes": [], "positions": [], "periods": [],
                                          "monthly": []}}
    if stats is None or not getattr(stats, "configured", False) or not gids:
        return empty
    return {
        "share_counts": [_share_count(r) for r in _read(
            stats, SHARE_COUNTS, {"gids": gids, "limit": SHARE_COUNT_LIMIT})],
        "owners_tables": _tables(_read(stats, OWNERS_TABLES, {"gids": gids,
                                                              "limit": TABLE_LIMIT})),
        "buybacks": {
            "programmes": [_programme(r) for r in _read(
                stats, PROGRAMMES, {"gids": gids, "limit": PROGRAMME_LIMIT})],
            "positions": [_position(r) for r in _read(
                stats, POSITIONS, {"gids": gids, "limit": POSITION_LIMIT})],
            "periods": _periods(_read(
                stats, PERIODS, {"gids": gids, "limit": PERIOD_LIMIT})),
            "monthly": [_month(r) for r in _read(
                stats, MONTHLY_TRADES, {"gids": gids, "limit": MONTH_LIMIT})],
        },
    }
