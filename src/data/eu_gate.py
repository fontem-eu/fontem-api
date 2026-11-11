"""EU access gate: is this client IP allowed to browse dargle.eu?

Backs ``GET /geo/eu-gate``, the Traefik forwardAuth target for the
public dargle.eu ingress. Policy (owner decision 2026-07-25): the
European statistical space — EU-27, EEA/EFTA, the enlargement
countries on Eurostat's coverage (incl. Kosovo), the European
micro-states, and the UK (config toggle; drop ``GB`` from
``EU_GATE_COUNTRIES`` to exclude).

Verified crawlers are exempt so the platform stays visible to search
engines and to the LLMs that read the web for people (owner decision
2026-10-29: "make ourselves visible"). Verification is never by
User-Agent alone, which anyone can type:

* by source IP against the ranges the operators publish
  (``CRAWLER_SOURCES``; vendored under vendor/crawler_ranges/ and
  refreshed from the operators in the background);
* for Common Crawl, whose range list was unreachable when this was
  written, by forward-confirmed reverse DNS — the PTR must sit under
  the operator's domain AND resolve back to the same address. The
  User-Agent only decides whether that lookup is worth making.

Link-preview fetchers are the one thing let in on a User-Agent alone, and
only for a card (owner decision 2026-11-04: a link shared from Europe to
Europeans has to show what it is). LinkedIn, X, Slack, Discord and the rest
fetch from outside the gate and publish no list to verify against. So the
request is marked, and fontem-web answers a marked request with the page's
title, description and image and nothing else: typing one of those
User-Agents gets a person a card, not the site. See ``is_link_preview``.

Fail-open by design: unknown IP, missing header or an unreadable
GeoIP database admits the request — an mmdb hiccup must degrade to
"open", never take the site down (same philosophy as geo_ip).
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from src.data import geo_ip

log = logging.getLogger(__name__)

_RANGES_DIR = os.environ.get(
    "CRAWLER_RANGES_DIR", os.path.join("vendor", "crawler_ranges"))

# EU-27
_EU27 = (
    "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL "
    "PL PT RO SK SI ES SE")
# EEA/EFTA + European micro-states
_EFTA_MICRO = "IS LI NO CH AD MC SM VA"
# Enlargement space (Eurostat coverage), incl. Kosovo (XK)
_CANDIDATES = "AL BA GE MD ME MK RS TR UA XK"
# UK: deliberate inclusion (owner-flagged toggle)
_DEFAULT_COUNTRIES = f"{_EU27} {_EFTA_MICRO} {_CANDIDATES} GB"

_GOOGLE = "https://developers.google.com/static/search/apis/ipranges"

#: Published crawler ranges, all in Google's ``{"prefixes": [{"ipv4Prefix"
#: | "ipv6Prefix": cidr}]}`` shape. The key is the vendored file's name;
#: a ``None`` URL is a list that has no machine-readable source and is
#: maintained by hand (see vendor/crawler_ranges/README.md).
CRAWLER_SOURCES: dict[str, str | None] = {
    "googlebot": f"{_GOOGLE}/googlebot.json",
    "google-special-crawlers": f"{_GOOGLE}/special-crawlers.json",
    "google-user-triggered-fetchers": f"{_GOOGLE}/user-triggered-fetchers.json",
    "google-user-triggered-fetchers-google":
        f"{_GOOGLE}/user-triggered-fetchers-google.json",
    "bingbot": "https://www.bing.com/toolbox/bingbot.json",
    "openai-gptbot": "https://openai.com/gptbot.json",
    "openai-searchbot": "https://openai.com/searchbot.json",
    "openai-chatgpt-user": "https://openai.com/chatgpt-user.json",
    "perplexitybot": "https://www.perplexity.com/perplexitybot.json",
    "perplexity-user": "https://www.perplexity.com/perplexity-user.json",
    "applebot": "https://search.developer.apple.com/applebot.json",
    "duckduckbot": "https://duckduckgo.com/duckduckbot.json",
    # Claude's web fetch / web search / MCP calls. Documented as a page,
    # not a JSON feed: https://docs.anthropic.com/en/api/ip-addresses
    "anthropic": None,
}

#: Crawlers verified by forward-confirmed reverse DNS: a User-Agent token
#: (lower case) and the PTR suffixes its operator documents.
RDNS_CRAWLERS: dict[str, tuple[str, ...]] = {
    "ccbot": (".crawl.commoncrawl.org",),
}

#: How often the published lists are re-read. 0 disables the refresh and
#: leaves the vendored snapshot in force (tests; air-gapped runs).
_REFRESH_S = float(os.environ.get("CRAWLER_RANGES_REFRESH_S", "43200"))
_FETCH_TIMEOUT_S = 20.0
_RDNS_TIMEOUT_S = 2.0
_RDNS_TTL_S = 86400.0
_RDNS_CACHE_MAX = 10_000


def allowed_countries() -> frozenset[str]:
    raw = os.environ.get("EU_GATE_COUNTRIES", _DEFAULT_COUNTRIES)
    return frozenset(c.strip().upper() for c in raw.replace(",", " ").split())


def _parse(data: dict) -> list:
    nets = []
    for prefix in data.get("prefixes", []):
        cidr = prefix.get("ipv4Prefix") or prefix.get("ipv6Prefix")
        if cidr:
            nets.append(ipaddress.ip_network(cidr, strict=False))
    return nets


def _load_vendored(name: str) -> list:
    try:
        with open(os.path.join(_RANGES_DIR, f"{name}.json"), encoding="utf-8") as fh:
            return _parse(json.load(fh))
    except (OSError, ValueError):
        return []  # a missing list narrows the exemption, only


def _fetch(url: str) -> list:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; dargle-eu-gate/1.0; +https://dargle.eu)"})
    # Fixed https URLs from CRAWLER_SOURCES, never caller input.
    with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT_S) as res:  # nosec B310
        return _parse(json.load(res))


_lock = threading.Lock()
_by_source: dict[str, list] | None = None  # pylint: disable=invalid-name  # cache slot
_networks: tuple = ()  # pylint: disable=invalid-name  # flattened view of _by_source
_refreshed_at = 0.0  # pylint: disable=invalid-name
_refreshing = False  # pylint: disable=invalid-name


def _refresh() -> None:
    """Re-read every published list; keep the previous copy of any that fails."""
    global _networks, _refreshed_at, _refreshing  # pylint: disable=global-statement
    try:
        fresh = dict(_by_source or {})
        for name, url in CRAWLER_SOURCES.items():
            if not url:
                continue
            try:
                nets = _fetch(url)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                log.warning("eu-gate: %s ranges not refreshed: %s", name, exc)
                continue
            if nets:
                fresh[name] = nets
        with _lock:
            _by_source.update(fresh)
            _networks = tuple(n for nets in _by_source.values() for n in nets)
    finally:
        _refreshed_at = time.monotonic()
        _refreshing = False


def _crawler_networks() -> tuple:
    global _by_source, _networks, _refreshed_at, _refreshing  # pylint: disable=global-statement
    if _by_source is None:
        with _lock:
            if _by_source is None:
                _by_source = {name: _load_vendored(name) for name in CRAWLER_SOURCES}
                _networks = tuple(n for nets in _by_source.values() for n in nets)
                # The snapshot counts as fresh for one interval, so a pod that
                # starts does not hit a dozen hosts before serving anything.
                _refreshed_at = time.monotonic()
    stale = time.monotonic() - _refreshed_at > _REFRESH_S
    if _REFRESH_S > 0 and stale and not _refreshing:
        _refreshing = True
        threading.Thread(target=_refresh, name="eu-gate-ranges", daemon=True).start()
    return _networks


def is_verified_crawler(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in _crawler_networks())


_rdns_cache: dict[str, tuple[bool, float]] = {}
_rdns_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="eu-gate-rdns")


def _forward_confirmed(ip: str, suffixes: tuple[str, ...]) -> bool:
    host = socket.gethostbyaddr(ip)[0].lower().rstrip(".")
    if not host.endswith(suffixes):
        return False
    return ip in {info[4][0] for info in socket.getaddrinfo(host, None)}


def is_rdns_verified_crawler(ip: str, user_agent: str | None) -> bool:
    """Forward-confirmed reverse DNS for crawlers without a range list.

    The User-Agent only picks which domain to expect; a spoofed one costs
    a lookup and fails it. Answers are cached per address for a day,
    misses included, so a crawler's burst costs one lookup.
    """
    ua = (user_agent or "").lower()
    suffixes = next((s for token, s in RDNS_CRAWLERS.items() if token in ua), None)
    if not suffixes:
        return False
    now = time.monotonic()
    hit = _rdns_cache.get(ip)
    if hit and now - hit[1] < _RDNS_TTL_S:
        return hit[0]
    try:
        ok = _rdns_pool.submit(_forward_confirmed, ip, suffixes).result(_RDNS_TIMEOUT_S)
    except (OSError, FutureTimeout):
        ok = False
    if len(_rdns_cache) >= _RDNS_CACHE_MAX:
        _rdns_cache.clear()
    _rdns_cache[ip] = (ok, now)
    return ok


#: The fetchers behind a shared link's preview. Slack-ImgProxy fetches the image
#: and Slackbot-LinkExpanding the page; plain "Slackbot" is the API, so no.
_PREVIEW_USER_AGENT = re.compile(
    r"linkedinbot|facebookexternalhit|facebot|twitterbot"
    r"|slackbot-linkexpanding|slack-imgproxy|discordbot|telegrambot|whatsapp"
    r"|redditbot|mastodon|bluesky cardyb|microsoftpreview|skypeuripreview"
    r"|embedly|iframely",
    re.IGNORECASE,
)

#: Pages people share, and the card image. An allowlist, so the API, the
#: assets, uploads and anything added later stay behind the gate by default.
#:
#: The films on /communications are made to be shared: each film and
#: language has a page (/communications/<film>/<lang>) whose card shows the
#: film's poster, and names the MP4 for the fetchers that play it in place
#: (Discord, Telegram), so those two files are in as well. Nothing else
#: under /media/ is.
_PREVIEW_PATH = re.compile(
    r"^/(?:"
    r"|og-card\.png"
    r"|about|countries|map|petitions|sources|data-quality|development|communications"
    r"|communications/[a-z0-9-]+/[a-z]{2}"
    r"|media/promo/[a-z0-9-]+/[a-z]{2}\.(?:jpg|mp4)"
    r"|(?:country|company|authority|contract|grant|lobbyist|stories|answers|discussions)/[^/]+"
    r"|stories/[^/]+/[^/]+"
    r")/?$"
)


def is_link_preview(method: str | None, uri: str | None, user_agent: str | None) -> bool:
    """Is this a preview fetcher reading a shareable page, by its own account?

    The User-Agent proves nothing, which is why this admits a card and never
    the page: the caller must mark the request so fontem-web reduces it. A
    method or path outside the list is refused whatever the User-Agent says.
    """
    if (method or "").upper() not in ("GET", "HEAD"):
        return False
    if not user_agent or not _PREVIEW_USER_AGENT.search(user_agent):
        return False
    return bool(_PREVIEW_PATH.match((uri or "").split("?", 1)[0]))


def is_allowed(ip: str | None, user_agent: str | None = None) -> bool:
    """Gate decision for one client IP. None/unknown fails open.

    Country first: almost every request is European, and the mmdb lookup
    is one read where the crawler lists are a few thousand prefixes.
    """
    if not ip:
        return True
    country = geo_ip.country_for(ip)
    if country is None or country in allowed_countries():
        return True
    return is_verified_crawler(ip) or is_rdns_verified_crawler(ip, user_agent)
