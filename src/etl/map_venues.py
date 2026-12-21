"""What OpenFIGI and Yahoo Finance call each trading venue, asked, not typed.

Listings name their venue by MIC (FIRDS) or by an OpenFIGI/Bloomberg exchange
code (OpenFIGI, ESEF), and the price layer needs each venue's Yahoo Finance
symbol suffix. Until now both came from two hand-written tables in the price
export. This job derives them from the systems themselves and emits one
MapVenueCodes per venue (:Venue, from load_venues):

1. OpenFIGI codes. OpenFIGI's mapping API takes a ``micCode`` filter: asked
   about an ISIN at a MIC it answers with the instrument's code there
   (Mota-Engil's ISIN at XLIS -> PL, at TQEX -> T1). Each MIC the graph's
   listings carry is asked about a few of its own ISINs. A code still on no
   venue is asked about at every current venue in its sample ISINs' country.
   Every code OpenFIGI answers at a MIC is that venue's: an answer is a fact
   about the instrument there, not a vote, and one MIC can have several
   (Nasdaq's tiers).

2. Yahoo exchange and suffix. Asked by ISIN, Yahoo's search answers with
   the company's main quote; it is this venue's when its symbol is the
   listing's ticker and Yahoo's exchange name matches the venue (Poxel's
   ISIN: POXEL.PA on PAR, Euronext Paris). That settles a venue where its
   own companies are at home (Paris, NYSE, Tokyo), and asking by ISIN
   leaves no doubt about the company (Yahoo's search for "AI" lists C3.ai
   long before Air Liquide). A venue where they are not (a German regional
   exchange, where the main quote is Xetra's) is settled by ticker:
   Yahoo's search, asked for a venue's listing
   ticker, answers with that ticker's quotes on several exchanges. Quotes
   whose symbol is the ticker and whose company name starts like the
   listing company's count as votes for their (exchange, suffix). The
   samples are the venue's own country's companies where it has two or
   more: asked about a foreign company cross-listed there, Yahoo answers
   with its home quote (Santander in Vienna: SAN.MC). A pair on at least
   half the answered samples is a candidate; several candidates (a German
   share quotes on every German exchange) are told apart by matching
   Yahoo's exchange name and code against the venue's ISO name, acronym
   and city, and a venue left ambiguous gets no answer. A Yahoo exchange
   is one venue's (with its segments): claimed by several, it stays with
   the one whose name it matches best (London's LSE is XLON's, not the
   trading platforms' that only share its city).

3. Home share. Yahoo's search by ISIN answers with one quote, a company's
   main one. Asked about a few of each country's companies, the share it
   answers on each of that country's venues says which is home: German
   shares quote on eight German venues, and Xetra's share is the largest.

Every answer goes out every run, null where none agreed, with the counts it
rests on, so a mapping that stops agreeing is cleared. ``--dry-run`` prints
the table and emits nothing.

Usage::

    python -m src.etl.map_venues --dry-run
    python -m src.etl.map_venues --yahoo-limit 4000
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import json
import logging
import math
import os
import random
import re
import sys
import time
import unicodedata
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Callable, Iterable

import httpx
from fontem_event_schemas import builders
from fontem_events import EventLog
from neo4j import GraphDatabase

from src.etl._http import HTTP_HEADERS
from src.etl.data_description import DataDescription
from src.etl.dry_run_log import DryRunEventLog
# The IRI base other loaders write; reused rather than spelled again.
from src.etl.load_ftm import _IRI as IRI_BASE

DESCRIPTION = DataDescription(
    producer="map_venues",
    label="Trading Venue Codes (OpenFIGI, Yahoo Finance)",
    theme="securities",
    summary="Which exchange codes and price-feed symbols belong to each trading venue.",
    entities=("Venue",),
    coverage=(
        "Venues the platform's listings trade on. A venue Yahoo Finance does not quote, or "
        "quotes ambiguously, has no symbol suffix, and its listings have no price."
    ),
    upstream="OpenFIGI mapping API; Yahoo Finance search",
    update_freq="monthly",
    answers=(
        "Which exchange is the OpenFIGI code PL?",
        "On which venues can this company's share price be followed?",
    ),
    use=("Matches each trading venue to the exchange codes OpenFIGI uses for it and the "
         "symbol suffix Yahoo Finance uses, by asking both services about listings known to "
         "trade there, so listings can be priced and shown with their venue. Monthly."),
    references=(
        {
            "name": "OpenFIGI API",
            "publisher": "Bloomberg Finance L.P.",
            "url": "https://www.openfigi.com/api",
            "licence": "FIGI identifiers dedicated to the public domain",
            "licence_url": "https://www.openfigi.com/docs/terms-of-service",
        },
        {
            "name": "Yahoo Finance",
            "publisher": "Yahoo",
            "url": "https://finance.yahoo.com/",
        },
    ),
)

logger = logging.getLogger(__name__)

PRODUCER = "map_venues"
YAHOO_SEARCH_URL = "https://query2.finance.yahoo.com/v1/finance/search"

# The run's one-line outcome; src.etl._run_wrapper copies it into etl_run.
LAST_SUMMARY: str | None = None

_VENUES = """
MATCH (v:Venue)
RETURN v.mic AS mic, v.operating_mic AS operating_mic, v.name AS name,
       v.acronym AS acronym, v.city AS city, v.country_iso2 AS iso2,
       v.country AS country, v.status AS status,
       v.openfigi_codes AS codes, v.yahoo_suffix AS suffix
"""

_LISTINGS = """
MATCH (c)-[:LISTED_AS]->(l:Listing)
WHERE (c:Company OR c:InvestmentFund) AND l.active <> false AND l.isin IS NOT NULL
RETURN l.ticker AS ticker, l.mic AS mic, l.exchange AS exchange,
       l.isin AS isin, c.name AS name, c.country AS country,
       c:InvestmentFund AS fund, l.security_type AS security_type
"""

_YAHOO_TYPES = {"EQUITY", "ETF", "MUTUALFUND"}
#: OpenFIGI security types of a company's own shares. Funds, ETPs and
#: certificates outnumber shares on many venues (French mutual funds on
#: Paris, Deka ETFs on Xetra) and Yahoo does not quote them under those
#: tickers, so they make poor samples of what Yahoo calls a venue.
_SHARE_TYPES = {None, "Common Stock", "REIT", "Preference", "Dutch Cert", "MLP"}
_SUFFIX = re.compile(r"^[A-Z]{1,4}$")


# ── samples ──────────────────────────────────────────────────────────────────

class _Reservoir:
    """Up to k items per key, a uniform sample of everything offered."""

    def __init__(self, k: int, rng: random.Random):
        self.k, self.rng = k, rng
        self.items: dict = defaultdict(list)
        self.seen: Counter = Counter()

    def offer(self, key, item) -> None:
        """Consider one more item for key."""
        self.seen[key] += 1
        bucket = self.items[key]
        if item in bucket:
            return
        if len(bucket) < self.k:
            bucket.append(item)
            return
        j = self.rng.randrange(self.seen[key])
        if j < self.k:
            bucket[j] = item


@dataclass
class Samples:
    """What the graph's listings say about each venue."""
    mic_isins: dict = field(default_factory=dict)      # mic -> [isin]
    # mic or code -> [(ticker, isin, company name, company country alpha-3)]
    mic_listings: dict = field(default_factory=dict)
    code_listings: dict = field(default_factory=dict)
    # the same, companies' shares only: what Yahoo is asked about
    mic_shares: dict = field(default_factory=dict)
    code_shares: dict = field(default_factory=dict)


def sample_listings(rows: Iterable[dict], k: int = 6, seed: int = 2026,
                    pool: int = 30) -> Samples:
    """Reservoir samples per MIC (k ISINs; and real tickers) and per exchange
    code (real tickers), the tickers from a larger pool so a venue's own
    country's companies can be picked from it. A ticker that is its ISIN
    names no symbol."""
    rng = random.Random(seed)
    mic_isins = _Reservoir(k, rng)
    pools = {name: _Reservoir(pool, rng)
             for name in ("mic_listings", "code_listings", "mic_shares", "code_shares")}
    for row in rows:
        ticker, isin = (row.get("ticker") or "").strip(), row["isin"]
        real = bool(ticker) and ticker != isin
        share = not row.get("fund") and row.get("security_type") in _SHARE_TYPES
        listing = (ticker, isin, row.get("name") or "", row.get("country"))
        if row.get("mic"):
            mic_isins.offer(row["mic"], isin)
            if real:
                pools["mic_listings"].offer(row["mic"], listing)
                if share:
                    pools["mic_shares"].offer(row["mic"], listing)
        if row.get("exchange") and real:
            pools["code_listings"].offer(row["exchange"], listing)
            if share:
                pools["code_shares"].offer(row["exchange"], listing)
    return Samples(dict(mic_isins.items),
                   **{name: dict(r.items) for name, r in pools.items()})


# ── OpenFIGI: codes per MIC ──────────────────────────────────────────────────

@dataclass
class CodeVotes:
    """OpenFIGI's answers per MIC."""
    probes: Counter = field(default_factory=Counter)
    answers: Counter = field(default_factory=Counter)
    codes: dict = field(default_factory=lambda: defaultdict(Counter))


def _ask(jobs: list[tuple[str, str]], figi: Callable, batch: int) -> list[set[str]]:
    """OpenFIGI exchange codes answered for each (isin, mic) job."""
    out: list[set[str]] = []
    for start in range(0, len(jobs), batch):
        chunk = jobs[start:start + batch]
        resp = figi([{"idType": "ID_ISIN", "idValue": isin, "micCode": mic}
                     for isin, mic in chunk]) or []
        for i in range(len(chunk)):
            data = resp[i].get("data") if i < len(resp) and isinstance(resp[i], dict) else None
            out.append({d["exchCode"] for d in data or [] if d.get("exchCode")})
    return out


def probe_mics(samples: Samples, venues: dict, figi: Callable, batch: int = 100) -> CodeVotes:
    """Ask OpenFIGI about each MIC's own ISINs at that MIC."""
    votes = CodeVotes()
    jobs = [(isin, mic) for mic, isins in sorted(samples.mic_isins.items())
            if mic in venues for isin in isins]
    for (_isin, mic), codes in zip(jobs, _ask(jobs, figi, batch)):
        votes.probes[mic] += 1
        if codes:
            votes.answers[mic] += 1
            votes.codes[mic].update(codes)
    return votes


def _current_venues_by_country(venues: dict) -> dict:
    """Current venues by country, under both its alpha-2 and alpha-3 code."""
    by_country: dict = defaultdict(list)
    for mic, v in venues.items():
        if v.get("status") == "EXPIRED":
            continue
        for key in (v.get("iso2"), v.get("country")):
            if key:
                by_country[key].append(mic)
    return by_country


def probe_codes(codes: Iterable[str], samples: Samples, venues: dict, figi: Callable,  # pylint: disable=too-many-arguments
                votes: CodeVotes, *, batch: int = 100) -> None:
    """For codes no MIC answered with: ask about up to six of the code's
    ISINs at every current venue in the ISIN's country and in its company's,
    and keep what each venue answers."""
    by_country = _current_venues_by_country(venues)
    for code in sorted(codes):
        jobs = [(isin, mic) for _t, isin, _n, country in samples.code_listings.get(code, [])[:6]
                for mic in sorted(set(by_country.get(isin[:2], []))
                                  | set(by_country.get(country, [])))]
        for (_isin, mic), answered in zip(jobs, _ask(jobs, figi, batch)):
            if answered:
                votes.probes[mic] += 1
                votes.answers[mic] += 1
                votes.codes[mic].update(answered)


def codes_of(votes: CodeVotes, mic: str) -> list[str]:
    """Every code OpenFIGI answered with at the MIC."""
    return sorted(votes.codes[mic])


# ── Yahoo: exchange and suffix per venue ─────────────────────────────────────

def _tokens(text: str) -> list[str]:
    ascii_ = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9]+", " ", ascii_.lower()).split()
    return words[1:] if words[:1] == ["the"] else words


#: Words in the names of exchanges everywhere: they say what a venue is, not
#: which one. Yahoo calls DUS "Dusseldorf Stock Exchange", and on "stock
#: exchange" alone it named "TRADEGATE BERLIN STOCK EXCHANGE" too, which
#: Yahoo does not quote: Tradegate's listings got Dusseldorf's prices.
_GENERIC = frozenset({
    "stock", "stocks", "exchange", "exchanges", "market", "markets", "trading",
    "securities", "boerse", "borse", "bourse", "borsa", "bolsa", "regulated",
    "regulierter", "markt", "freiverkehr", "mtf", "platform", "segment", "all",
    "of", "de", "and", "ag", "sa", "plc", "inc", "ltd", "group",
})


def _name_words(text: str, generic: bool = False) -> set[str]:
    """The words of a name, and all of them run together ('euronextlisbon'):
    only those that tell one exchange from another, unless generic."""
    words = [w for w in _tokens(text) if generic or w not in _GENERIC]
    return set(words) | ({"".join(words)} if words else set())


def same_company(a: str, b: str) -> bool:
    """Two names of one company: their first words agree ('MOTA-ENGIL SGPS'
    and 'Mota-Engil, SGPS, S.A.'; not 'BIG YELLOW' and 'Bouygues')."""
    ta, tb = _tokens(a), _tokens(b)
    return bool(ta and tb) and ta[0] == tb[0]


def yahoo_ticker(ticker: str) -> str:
    """An OpenFIGI ticker as Yahoo writes it: share-class separators are
    dashes (BRK/B -> BRK-B), a trailing one dropped (BP/ -> BP)."""
    return re.sub(r"[/.]", "-", ticker.strip().upper()).strip("-")


def split_symbol(symbol: str) -> tuple[str, str]:
    """'EGL.LS' -> ('EGL', 'LS'); 'AAPL' -> ('AAPL', '')."""
    base, dot, suffix = symbol.rpartition(".")
    if dot and _SUFFIX.match(suffix):
        return base, suffix
    return symbol, ""


@dataclass
class YahooVotes:
    """Yahoo's answers per venue."""
    probes: Counter = field(default_factory=Counter)
    answered: Counter = field(default_factory=Counter)
    pairs: dict = field(default_factory=lambda: defaultdict(Counter))
    names: dict = field(default_factory=dict)   # (exchange, suffix) -> Yahoo's name
    by_isin: dict = field(default_factory=lambda: defaultdict(Counter))
    # mic -> code -> suffixes Yahoo gave that code's sampled listings
    code_suffixes: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(set)))


def main_quote(quotes) -> dict | None:
    """The first share, fund or ETF quote of a search answer."""
    for q in quotes or []:
        if q.get("quoteType") in _YAHOO_TYPES and q.get("exchange") and q.get("symbol"):
            return q
    return None


def _isin_vote(ticker: str, isin: str, search: Callable, venue: dict) -> tuple | None:
    """The venue's (exchange, suffix) by the company's main quote, when that
    quote is the listing's ticker on an exchange named like the venue."""
    q = main_quote(search(isin))
    if q is None:
        return None
    base, suffix = split_symbol(q["symbol"])
    pair = (q["exchange"], suffix)
    if base.upper() != yahoo_ticker(ticker) or not names_match(
            pair, q.get("exchDisp") or "", venue):
        return None
    return pair, q.get("exchDisp") or ""


def ask_yahoo(mic: str, listings: list, search: Callable, votes: YahooVotes,  # pylint: disable=too-many-arguments
              venue: dict | None = None) -> None:
    """Per listing: the company's main quote by ISIN when it is this venue's;
    else search its ticker and vote for the (exchange, suffix) of the quotes
    that are that ticker of that company."""
    for ticker, isin, name, _country, *code in listings:
        code = code[0] if code else None
        votes.probes[mic] += 1
        by_isin = _isin_vote(ticker, isin, search, venue or {}) if venue is not None else None
        if by_isin is not None:
            votes.by_isin[mic][by_isin[0]] += 1
            votes.names.setdefault(by_isin[0], by_isin[1])
            votes.code_suffixes[mic][code].add(by_isin[0][1])
            continue
        found = _ticker_pairs(ticker, name, search, votes.names)
        if found:
            votes.answered[mic] += 1
            votes.pairs[mic].update(found)
            votes.code_suffixes[mic][code].update(suffix for _exchange, suffix in found)


def _ticker_pairs(ticker: str, name: str, search: Callable, names: dict) -> set:
    """The (exchange, suffix) of each quote Yahoo's ticker search gives that
    is this ticker of this company; Yahoo's exchange names into names."""
    wanted = yahoo_ticker(ticker)
    found = set()
    for q in search(wanted) or []:
        if q.get("quoteType") not in _YAHOO_TYPES or not q.get("exchange"):
            continue
        base, suffix = split_symbol(q.get("symbol") or "")
        if base.upper() != wanted:
            continue
        if not same_company(name, q.get("longname") or q.get("shortname") or ""):
            continue
        pair = (q["exchange"], suffix)
        found.add(pair)
        names.setdefault(pair, q.get("exchDisp") or "")
    return found


def _ordered_in(code: str, word: str) -> bool:
    """'DUS' in 'duesseldorf': same first letter, the rest in order."""
    code, word = code.lower(), word.lower()
    if not code or not word or code[0] != word[0]:
        return False
    it = iter(word)
    return all(ch in it for ch in code)


def _matches(pair: tuple[str, str], yahoo_name: str, name: str) -> bool:
    """Yahoo's display name is like one of the name's telling words, or
    Yahoo's code is spelt in order through a word of it ('NZE' in
    'nzxallmarkets')."""
    words = _name_words(name)
    if any(difflib.SequenceMatcher(None, y, w).ratio() >= 0.8
           for y in _name_words(yahoo_name) for w in words if len(y) >= 3 and len(w) >= 3):
        return True
    return any(_ordered_in(pair[0], w) for w in _name_words(name, generic=True))


def name_score(pair: tuple[str, str], yahoo_name: str, venue: dict) -> int:
    """How well Yahoo's exchange (code, display name) names this venue:
    2 by the venue's own name or acronym, 1 by its city only, 0 not at all."""
    if any(_matches(pair, yahoo_name, venue.get(key) or "") for key in ("name", "acronym")):
        return 2
    return 1 if _matches(pair, yahoo_name, venue.get("city") or "") else 0


def names_match(pair: tuple[str, str], yahoo_name: str, venue: dict) -> bool:
    """Does Yahoo's exchange (code, display name) name this venue?"""
    return name_score(pair, yahoo_name, venue) > 0


def suffix_of(mic: str, votes: YahooVotes, venue: dict) -> tuple[str, str] | None:
    """The venue's (exchange, suffix): the one its companies' main quotes
    name most, else by ticker: on at least half its answered samples and,
    when several are, the only one whose name matches the venue."""
    ranked = votes.by_isin[mic].most_common(2)
    if ranked and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]):
        return ranked[0][0]
    answered = votes.answered[mic]
    if not answered:
        return None
    need = max(1, math.ceil(answered / 2))
    candidates = [p for p, n in votes.pairs[mic].items() if n >= need]
    if len(candidates) > 1:
        candidates = [p for p in candidates
                      if names_match(p, votes.names.get(p, ""), venue)]
    return candidates[0] if len(candidates) == 1 else None


def yahoo_search(query: str, client: httpx.Client | None = None, pause_s: float = 1.0,
                 retries: int = 3) -> list[dict]:
    """Yahoo Finance's search quotes for a query; [] on failure."""
    get = client.get if client is not None else httpx.get
    for attempt in range(retries):
        try:
            resp = get(YAHOO_SEARCH_URL, params={"q": query, "quotesCount": 25,
                                                 "newsCount": 0},
                       headers=HTTP_HEADERS, timeout=20)
            if resp.status_code == 429:
                time.sleep(pause_s * 10 * (attempt + 1))
                continue
            resp.raise_for_status()
            time.sleep(pause_s)
            return resp.json().get("quotes") or []
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Yahoo search %r failed: %s", query, exc)
            time.sleep(pause_s * (attempt + 1))
    return []


def home_shares(venues: dict, pairs: dict, samples: Samples, search: Callable,
                per_country: int = 8) -> dict:
    """mic -> (share, asked): of the venue's country's sampled companies, the
    share Yahoo's search by ISIN answers on this venue's exchange."""
    by_exchange: dict = defaultdict(list)
    iso2_of: dict = {}
    for mic, pair in pairs.items():
        if pair is not None:
            by_exchange[pair[0]].append(mic)
            if venues[mic].get("country"):
                iso2_of[venues[mic]["country"]] = venues[mic].get("iso2")
    isins = _domestic_isins(samples, iso2_of, per_country)
    out = {}
    for country in sorted(iso2_of):
        home, asked = _yahoo_homes(isins.get(country, []), search, by_exchange,
                                   venues, country)
        if not asked:
            continue
        for mic, pair in pairs.items():
            if pair is not None and venues[mic].get("country") == country:
                out[mic] = (round(home[mic] / asked, 3), asked)
    return out


def _domestic_isins(samples: Samples, iso2_of: dict, per_country: int) -> dict:
    """Up to per_country ISINs of each country's companies, issued there."""
    isins: dict = defaultdict(list)
    for items in list(samples.mic_shares.values()) + list(samples.code_shares.values()):
        for _t, isin, _n, country in items:
            mine = isins[country]
            if (country in iso2_of and isin[:2] == iso2_of[country]
                    and isin not in mine and len(mine) < per_country):
                mine.append(isin)
    return isins


def _yahoo_homes(isins: list, search: Callable, by_exchange: dict, venues: dict,
                 country: str) -> tuple[Counter, int]:
    """How often Yahoo's search by ISIN answers on each of the country's
    venues, and how many ISINs it answered at all."""
    home: Counter = Counter()
    asked = 0
    for isin in isins:
        quotes = [q for q in search(isin) or []
                  if q.get("quoteType") in _YAHOO_TYPES and q.get("exchange")]
        if not quotes:
            continue
        asked += 1
        for mic in by_exchange.get(quotes[0]["exchange"], []):
            if venues[mic].get("country") == country:
                home[mic] += 1
    return home, asked


# ── the run ──────────────────────────────────────────────────────────────────

def venue_listings(mic: str, codes: list[str], samples: Samples, k: int,
                   country: str | None = None) -> list:
    """Up to k of the venue's companies' shares, its MIC's and each code's
    in turn (London's LN alongside its currency lines' codes): only its own
    country's companies when it has two or more of them. Each comes with
    the code it was sampled under (None for the MIC's)."""
    pools = [[(*item, None) for item in samples.mic_shares.get(mic, [])]] + [
        [(*item, c) for item in samples.code_shares.get(c, [])] for c in codes]
    if sum(1 for pool in pools for item in pool if country and item[3] == country) >= 2:
        pools = [[item for item in pool if item[3] == country] for pool in pools]
    out: list = []
    for i in range(max((len(p) for p in pools), default=0)):
        for pool in pools:
            if i < len(pool) and pool[i] not in out:
                out.append(pool[i])
    return out[:k]


def one_venue_per_exchange(pairs: dict, venues: dict, votes: "YahooVotes") -> dict:
    """A Yahoo exchange claimed by several venues (other than segments of one
    operator) stays with the ones whose name it matches best and, among
    those, with the operator whose samples Yahoo answered there most often:
    Tokyo's JPX is the Japan Exchange's, not Fukuoka's or Sapporo's, whose
    few listings are the same companies' Tokyo quotes."""
    claims: dict = defaultdict(list)
    for mic, pair in pairs.items():
        if pair is not None:
            claims[pair[0]].append(mic)
    out = dict(pairs)
    for mics in claims.values():
        if len({_operator(venues, m) for m in mics}) < 2:
            continue
        scores = {m: name_score(pairs[m], votes.names.get(pairs[m], ""), venues[m])
                  for m in mics}
        best = max(scores.values())
        kept = [m for m in mics if scores[m] == best] if best > 0 else []
        agreeing = Counter()
        for m in kept:
            agreeing[_operator(venues, m)] += (votes.pairs[m][pairs[m]]
                                               + votes.by_isin[m][pairs[m]])
        top = max(agreeing.values(), default=0)
        for m in mics:
            if m not in kept or agreeing[_operator(venues, m)] < top:
                out[m] = None
    return out


def _operator(venues: dict, mic: str) -> str:
    return venues[mic].get("operating_mic") or mic


def _once_per_query(search: Callable) -> Callable:
    """search, asking Yahoo once per query: the home shares ask by the same
    ISINs the venues' samples did."""
    answers: dict = {}

    def cached(query):
        if query not in answers:
            answers[query] = search(query)
        return answers[query]
    return cached


def map_venues(venues: dict, samples: Samples, figi: Callable, search: Callable, *,  # pylint: disable=too-many-arguments,too-many-locals
               batch: int = 100, yahoo_k: int = 6, yahoo_limit: int | None = None,
               today: str | None = None) -> list[dict]:
    """MapVenueCodes payloads: every venue with an answer, and every venue
    that had one before (so it is cleared)."""
    search = _once_per_query(search)
    votes = probe_mics(samples, venues, figi, batch)
    placed = {c for mic in votes.codes for c in codes_of(votes, mic)}
    probe_codes(set(samples.code_listings) - placed, samples, venues, figi, votes,
                batch=batch)

    yv = YahooVotes()
    asked = 0
    codes = {mic: codes_of(votes, mic) for mic in venues}
    for mic in sorted(venues, key=lambda m: -len(codes[m])):
        listings = venue_listings(mic, codes[mic], samples, yahoo_k,
                                  venues[mic].get("country"))
        if not listings or (yahoo_limit is not None and asked >= yahoo_limit):
            continue
        ask_yahoo(mic, listings, search, yv, venues[mic])
        asked += len(listings)

    pairs = one_venue_per_exchange(
        {mic: suffix_of(mic, yv, venue) for mic, venue in venues.items()}, venues, yv)
    shares = home_shares(venues, pairs, samples, search)
    out = []
    for mic, venue in sorted(venues.items()):
        pair = pairs[mic]
        had = bool(venue.get("codes")) or venue.get("suffix") is not None
        if not codes[mic] and pair is None and not had:
            continue
        out.append(builders.map_venue_codes(
            mic=mic, openfigi_codes=codes[mic],
            yahoo_exchange=pair[0] if pair else None,
            yahoo_suffix=pair[1] if pair else None,
            openfigi_probes=votes.probes[mic], openfigi_answers=votes.answers[mic],
            yahoo_probes=yv.probes[mic],
            yahoo_agreeing=(yv.pairs[mic][pair] + yv.by_isin[mic][pair]) if pair else 0,
            yahoo_home_share=shares.get(mic, (None, 0))[0],
            yahoo_home_probes=shares.get(mic, (None, 0))[1],
            yahoo_codes=[c for c in codes[mic]
                         if pair and pair[1] in yv.code_suffixes[mic].get(c, ())],
            mapped_at=today or dt.date.today().isoformat()))
    return out


def emit(log, mappings: list[dict]) -> int:
    """One batch, one MapVenueCodes per venue."""
    with log.batch(uuid.uuid4(), producer=PRODUCER) as batch:
        for m in mappings:
            batch.upsert("MapVenueCodes", iri=f"{IRI_BASE}Venue/{m['mic']}",
                         domain="venue", payload=m)
    return len(mappings)


def main(argv=None) -> int:  # pylint: disable=too-many-locals
    """CLI entry point."""
    # pylint: disable=import-outside-toplevel
    global LAST_SUMMARY  # pylint: disable=global-statement
    from src.etl.load_openfigi import _api_limits, query_openfigi

    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the mapping as JSON lines; emit nothing")
    parser.add_argument("--yahoo-limit", type=int, default=4000,
                        help="ask Yahoo about at most this many listings")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    api_key = os.environ.get("OPENFIGI_API_KEY") or None
    batch, pause = _api_limits(api_key)

    def figi(payload):
        time.sleep(pause)
        return query_openfigi(payload, api_key)

    driver = GraphDatabase.driver(
        os.environ.get("NEO4J_URI", "bolt://neo4j:7687"),
        auth=(os.environ.get("NEO4J_USER", "neo4j"), os.environ.get("NEO4J_PASSWORD", "")))
    try:
        with driver.session() as session:
            venues = {r["mic"]: dict(r) for r in session.run(_VENUES)}
            samples = sample_listings(dict(r) for r in session.run(_LISTINGS))
    finally:
        driver.close()
    logger.info("%d venues; samples for %d MICs and %d exchange codes",
                len(venues), len(samples.mic_isins), len(samples.code_listings))

    with httpx.Client() as client:
        mappings = map_venues(venues, samples, figi,
                              lambda q: yahoo_search(q, client=client),
                              batch=batch, yahoo_limit=args.yahoo_limit)
    if args.dry_run:
        for m in mappings:
            print(json.dumps(m))
    log = DryRunEventLog() if args.dry_run else EventLog.from_env()
    try:
        emitted = emit(log, mappings)
    finally:
        log.close()
    coded = sum(1 for m in mappings if m["openfigi_codes"])
    priced = sum(1 for m in mappings if m["yahoo_suffix"] is not None)
    LAST_SUMMARY = (f"{emitted} venues mapped: {coded} with OpenFIGI codes, "
                    f"{priced} with a Yahoo suffix" + (" (dry run)" if args.dry_run else ""))
    logger.info("done: %s", LAST_SUMMARY)
    return 0


if __name__ == "__main__":
    sys.exit(main())
