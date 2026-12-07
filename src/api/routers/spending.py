"""
Public Spending API Router
==========================
Where public money went over the last twelve months, for the spending
page: Europe's totals, each country's, and what the money bought (CPV
division) and where (NUTS-2 region of the contract), for Europe and for
one country the reader picks.

One read of the graph answers all of it (``get_spending_cube``: the
window's contracts grouped by country, division and region, ~11k groups,
three seconds on prod), held for the day; every request rolls the groups
up and names them in the reader's language. Counted the site's way: each
underlying contract once, trusted values only. The single-bid share is the
EU Single Market Scoreboard's: contracts with exactly one tender over
those with a known number of tenders, given only where at least
``MIN_BIDS_SAMPLE`` have one.

A contract's region is the one its notice names. About a third of the
value has none (or an extra-regio code), so the regions are a partial
picture; ``known_value_eur`` says how much of it they cover.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Iterable

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query, Response

from src.analysis.contract_data_source import ContractDataSource
from src.api.agent_tools import agent_tool
from src.api.lang import safe_lang
from src.api.routers.cpv import divisions_by_lang
from src.data import nuts_gazetteer

router = APIRouter(prefix="/spending", tags=["spending"])

#: The window: the last twelve months, today (UTC) included.
WINDOW_DAYS = 365
#: Europe's lists, and one country's.
TOP_SECTORS = 12
TOP_REGIONS = 12
COUNTRY_TOP = 8
#: The fewest contracts with a known bid count a single-bid share is given for.
MIN_BIDS_SAMPLE = 20

#: How long the groups are fresh: they change as the day's notices land,
#: and a few hours late is still this year's picture.
_CUBE_SECONDS = 6 * 3600

logger = logging.getLogger(__name__)


class HeldCube:
    """The groups last read, and at most one read behind them.

    The read takes 4.5 s on prod with Neo4j warm and 16 s cold (2026-12-07,
    569k contracts once Portugal's register was in). Held per window, a
    visitor after each expiry, and the first after midnight, waited that
    long. Now only a process's very first request waits; afterwards the
    last groups read answer at once, with the window they were read for,
    while a newer read runs behind them. A read that fails behind keeps
    the groups held and is tried again on the next request.
    """

    def __init__(self, seconds: float = _CUBE_SECONDS) -> None:
        self.seconds = seconds
        self._lock = threading.Lock()
        self._reading = threading.Lock()
        self._entry: tuple[tuple[str, str], float, list[dict]] | None = None

    def get(self, window_now: tuple[str, str],
            read: Callable[[str, str], list[dict]]) -> tuple[tuple[str, str], list[dict]]:
        """``(window, groups)``: fresh ones, else the last held (a newer read
        started behind them), else a first read, waited for."""
        with self._lock:
            entry = self._entry
        if entry is not None:
            held_window, at, cube = entry
            if held_window != window_now or time.monotonic() - at >= self.seconds:
                self._read_behind(window_now, read)
            return held_window, cube
        with self._reading:
            with self._lock:
                entry = self._entry
            if entry is not None:
                return entry[0], entry[2]
            return window_now, self._read(window_now, read)

    def _read(self, window_now: tuple[str, str],
              read: Callable[[str, str], list[dict]]) -> list[dict]:
        cube = read(*window_now)
        with self._lock:
            self._entry = (window_now, time.monotonic(), cube)
        return cube

    def _read_behind(self, window_now: tuple[str, str],
                     read: Callable[[str, str], list[dict]]) -> None:
        # Not a `with`: the thread below releases the lock when its read ends.
        if not self._reading.acquire(blocking=False):  # pylint: disable=consider-using-with
            return  # one is already under way

        def run() -> None:
            try:
                self._read(window_now, read)
            # A read behind the answer has no caller to fail to: whatever
            # went wrong, the held groups stay and the next request retries.
            except Exception:  # pylint: disable=broad-exception-caught
                logger.warning("spending overview: the read behind failed", exc_info=True)
            finally:
                self._reading.release()

        threading.Thread(target=run, name="spending-cube", daemon=True).start()


_HELD = HeldCube()

_COUNTRY = re.compile(r"^[A-Z]{3}$")
_DIVISION = re.compile(r"^\d{2}$")
#: A NUTS-2 code: two letters, then two characters; a first-level 'Z' is
#: extra-regio (PTZZ), not a place.
_REGION = re.compile(r"^[A-Z]{2}[0-9A-Y][0-9A-Z]$")


def window(today: datetime | None = None) -> tuple[str, str]:
    """``[since, until)`` as ISO dates: twelve months up to and including today."""
    until = (today or datetime.now(timezone.utc)).date() + timedelta(days=1)
    return (until - timedelta(days=WINDOW_DAYS)).isoformat(), until.isoformat()


def region_of(code: str | None) -> str | None:
    """The NUTS-2 region a contract's four-character prefix names, if any."""
    return code if code and _REGION.match(code) else None


def _tally(rows: Iterable[dict], key) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = defaultdict(
        lambda: {"contracts": 0, "value_eur": 0.0, "with_bids": 0, "single": 0})
    for r in rows:
        k = key(r)
        if k is None:
            continue
        acc = out[k]
        acc["contracts"] += r["contracts"] or 0
        acc["value_eur"] += r["value_eur"] or 0.0
        acc["with_bids"] += r["with_bids"] or 0
        acc["single"] += r["single"] or 0
    return out


def _figures(acc: dict[str, float]) -> dict[str, Any]:
    with_bids = int(acc["with_bids"])
    rate = acc["single"] / with_bids if with_bids >= MIN_BIDS_SAMPLE else None
    return {"contracts": int(acc["contracts"]), "value_eur": round(acc["value_eur"], 2),
            "single_bidder_rate": None if rate is None else round(rate, 4),
            "with_bid_count": with_bids}


def _ranked(tally: dict[str, dict[str, float]], top: int | None = None) -> list[tuple[str, dict]]:
    rows = sorted(tally.items(), key=lambda kv: (-kv[1]["value_eur"], -kv[1]["contracts"], kv[0]))
    return rows[:top] if top else rows


def sectors(rows: list[dict], names: dict[str, str], top: int) -> list[dict[str, Any]]:
    """The divisions money went to, most first."""
    tally = _tally(rows, lambda r: r["division"] if _DIVISION.match(r["division"] or "") else None)
    return [{"division": code, "label": names.get(code, code),
             "contracts": int(acc["contracts"]), "value_eur": round(acc["value_eur"], 2)}
            for code, acc in _ranked(tally, top)]


def regions(rows: list[dict], names: dict[str, dict], top: int) -> dict[str, Any]:
    """The NUTS-2 regions money went to, most first, and how much of the
    value has a region at all."""
    tally = _tally(rows, lambda r: region_of(r["nuts2"]))
    known = sum(acc["value_eur"] for acc in tally.values())
    return {
        "known_value_eur": round(known, 2),
        "rows": [{"nuts": code, "label": (names.get(code) or {}).get("name") or code,
                  "contracts": int(acc["contracts"]), "value_eur": round(acc["value_eur"], 2)}
                 for code, acc in _ranked(tally, top)],
    }


def overview(cube: list[dict], country: str | None, *, sector_names: dict[str, str],
             region_names: dict[str, dict]) -> dict[str, Any]:
    """Europe's totals, every country's, Europe's sectors and regions, and
    the chosen country's (``None`` when none is asked)."""
    by_country = _tally(cube, lambda r: r["country"] or None)
    ranked = _ranked(by_country)
    total = _tally(cube, lambda r: "all").get("all") or {
        "contracts": 0, "value_eur": 0.0, "with_bids": 0, "single": 0}
    out: dict[str, Any] = {
        "totals": {**_figures(total), "countries": len(by_country)},
        "countries": [{"code": code, **_figures(acc)} for code, acc in ranked],
        "sectors": sectors(cube, sector_names, TOP_SECTORS),
        "regions": regions(cube, region_names, TOP_REGIONS),
        "country": None,
    }
    if country:
        own = [r for r in cube if r["country"] == country]
        rank = next((i + 1 for i, (code, _) in enumerate(ranked) if code == country), None)
        acc = by_country.get(country) or {"contracts": 0, "value_eur": 0.0,
                                          "with_bids": 0, "single": 0}
        out["country"] = {"code": country, "rank": rank, **_figures(acc),
                          "sectors": sectors(own, sector_names, COUNTRY_TOP),
                          "regions": regions(own, region_names, COUNTRY_TOP)}
    return out


def _sector_names(lang: str | None) -> dict[str, str]:
    table = divisions_by_lang()
    rows = table.get(safe_lang(lang) or "en") or table.get("en") or []
    return {r["code"]: r["label"] for r in rows}


def _region_names(lang: str | None) -> dict[str, dict]:
    return nuts_gazetteer.localised(nuts_gazetteer.resolve_language(lang))


@router.get(
    "/overview",
    responses={422: {"description": "country is not an ISO alpha-3 code"}},
    openapi_extra=agent_tool(
        name="spending_overview",
        when=("the user asks how much public money European public bodies awarded in "
              "contracts over the last year, in total, per country, on what (sector) "
              "or where (region), for Europe or one country"),
        group="contracts"),
)
@inject
def spending_overview(
    response: Response,
    country: Annotated[str | None, Query(max_length=3)] = None,
    lang: Annotated[str | None, Query(max_length=16)] = None,
    *,
    source: FromDishka[ContractDataSource],
) -> dict[str, Any]:
    """Contracts awarded over the last twelve months: Europe's totals and
    every buyer country's (value, count, single-bid share), Europe's top
    sectors (CPV divisions) and regions (NUTS-2), and with ``country``
    (alpha-3) the same for that country with its rank by value. Names in
    ``lang``."""
    if country is not None:
        country = country.upper()
        if not _COUNTRY.match(country):
            raise HTTPException(status_code=422, detail="country must be ISO alpha-3")
    (since, until), cube = _HELD.get(window(), source.get_spending_cube)
    body = overview(cube, country, sector_names=_sector_names(lang),
                    region_names=_region_names(lang))
    response.headers["Cache-Control"] = "public, max-age=1800"
    return {"window": {"since": since, "until": until, "days": WINDOW_DAYS}, **body}
