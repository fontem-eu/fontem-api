"""Access gate decision logic (src/data/eu_gate.py).

Open to every country except those in GEO_BLOCKED_COUNTRIES, Russia alone
by default (owner decision 2026-12-18; Europe only before). The crawler and
link-preview exemptions matter only for a blocked country, so they are
tested from one.
"""
from __future__ import annotations

import json
import os

import pytest
from starlette.requests import Request

from src.api.routers import geo
from src.data import eu_gate, geo_ip


def test_eu_country_allowed(monkeypatch):
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "FR")
    assert eu_gate.is_allowed("198.51.100.10")


def test_every_country_but_the_blocked_is_admitted(monkeypatch):
    for cc in ("UA", "GB", "US", "CN", "BR", "IN", "BY", "KZ"):
        monkeypatch.setattr(geo_ip, "country_for", lambda ip, cc=cc: cc)
        assert eu_gate.is_allowed("198.51.100.10"), cc


def test_russia_is_refused(monkeypatch):
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "RU")
    assert not eu_gate.is_allowed("198.51.100.10")


def test_unknown_country_fails_open(monkeypatch):
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: None)
    assert eu_gate.is_allowed("198.51.100.10")


def test_missing_ip_fails_open():
    assert eu_gate.is_allowed(None)
    assert eu_gate.is_allowed("")


def test_verified_crawler_bypasses_geo(monkeypatch):
    # First IP of the first vendored googlebot range: exempt even when
    # the GeoIP verdict is a blocked country.
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "RU")
    path = os.path.join(eu_gate._RANGES_DIR, "googlebot.json")  # pylint: disable=protected-access
    with open(path, encoding="utf-8") as fh:
        prefix = json.load(fh)["prefixes"][0]
    cidr = prefix.get("ipv4Prefix") or prefix.get("ipv6Prefix")
    first_ip = cidr.split("/", maxsplit=1)[0]
    assert eu_gate.is_verified_crawler(first_ip)
    assert eu_gate.is_allowed(first_ip)


def test_spoofed_crawler_ua_is_not_enough(monkeypatch):
    # Verification is IP-based: a non-range IP is geo-gated regardless
    # of what User-Agent it claims (the endpoint never reads the UA).
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "RU")
    assert not eu_gate.is_allowed("198.51.100.10")


def test_the_blocked_countries_are_configurable(monkeypatch):
    monkeypatch.setenv("GEO_BLOCKED_COUNTRIES", "ru, BY")
    assert eu_gate.blocked_countries() == frozenset({"RU", "BY"})
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "BY")
    assert not eu_gate.is_allowed("198.51.100.10")
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "US")
    assert eu_gate.is_allowed("198.51.100.10")


def test_the_old_european_allowlist_is_no_longer_read(monkeypatch):
    monkeypatch.setenv("EU_GATE_COUNTRIES", "FR, DE")
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "US")
    assert eu_gate.is_allowed("198.51.100.10")


def test_real_mmdb_us_ip_admitted_and_russian_ip_refused():
    # Offline lookups against the vendored DB: 8.8.8.8 is US, 77.88.8.8 RU.
    known = (geo_ip.country_for("8.8.8.8"), geo_ip.country_for("77.88.8.8"))
    if known != ("US", "RU"):  # pragma: no cover
        pytest.skip("vendored GeoIP DB unavailable in this environment")
    assert eu_gate.is_allowed("8.8.8.8")
    assert not eu_gate.is_allowed("77.88.8.8")


def _first_ip(name):
    path = os.path.join(eu_gate._RANGES_DIR, f"{name}.json")  # pylint: disable=protected-access
    with open(path, encoding="utf-8") as fh:
        prefix = json.load(fh)["prefixes"][0]
    cidr = prefix.get("ipv4Prefix") or prefix.get("ipv6Prefix")
    return cidr.split("/", maxsplit=1)[0]


@pytest.mark.parametrize("name", sorted(eu_gate.CRAWLER_SOURCES))
def test_every_published_crawler_list_is_vendored_and_admitted(monkeypatch, name):
    # Each operator's list ships with the image, so a pod that cannot reach
    # the operator still admits its crawler: the LLM fetchers (ChatGPT,
    # Perplexity, Claude) and the AI crawlers as well as the search engines.
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "RU")
    assert eu_gate.is_allowed(_first_ip(name))


def test_an_admitted_country_never_reads_the_crawler_lists(monkeypatch):
    # Country first: the common case must not pay for a few thousand
    # prefix checks.
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "US")

    def boom():
        raise AssertionError("crawler lists consulted for an admitted visitor")

    monkeypatch.setattr(eu_gate, "_crawler_networks", boom)
    assert eu_gate.is_allowed("198.51.100.10")


def test_ccbot_is_admitted_by_forward_confirmed_rdns(monkeypatch):
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "RU")
    monkeypatch.setattr(eu_gate, "_rdns_cache", {})
    monkeypatch.setattr(eu_gate.socket, "gethostbyaddr",
                        lambda ip: ("18-97-14-84.crawl.commoncrawl.org", [], [ip]))
    monkeypatch.setattr(eu_gate.socket, "getaddrinfo",
                        lambda host, port: [(2, 1, 6, "", ("18.97.14.84", 0))])
    assert eu_gate.is_allowed("18.97.14.84", "CCBot/2.0 (https://commoncrawl.org/faq/)")


def test_ccbot_user_agent_from_a_foreign_ptr_is_denied(monkeypatch):
    # The PTR is whatever the address owner says it is; it has to be under
    # Common Crawl's domain AND resolve back to the same address.
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "RU")
    monkeypatch.setattr(eu_gate, "_rdns_cache", {})
    monkeypatch.setattr(eu_gate.socket, "gethostbyaddr",
                        lambda ip: ("crawl.commoncrawl.org.evil.example", [], [ip]))
    assert not eu_gate.is_allowed("198.51.100.10", "CCBot/2.0")

    monkeypatch.setattr(eu_gate, "_rdns_cache", {})
    monkeypatch.setattr(eu_gate.socket, "gethostbyaddr",
                        lambda ip: ("1-2-3-4.crawl.commoncrawl.org", [], [ip]))
    monkeypatch.setattr(eu_gate.socket, "getaddrinfo",
                        lambda host, port: [(2, 1, 6, "", ("18.97.14.84", 0))])
    assert not eu_gate.is_allowed("198.51.100.10", "CCBot/2.0")


def test_rdns_is_only_tried_for_a_crawler_user_agent(monkeypatch):
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: "RU")

    def boom(ip):
        raise AssertionError("reverse lookup for an ordinary visitor")

    monkeypatch.setattr(eu_gate.socket, "gethostbyaddr", boom)
    assert not eu_gate.is_allowed("198.51.100.10", "Mozilla/5.0 Firefox/130.0")


def test_refresh_replaces_a_list_and_keeps_the_ones_that_fail(monkeypatch):
    # Every module global _refresh writes is patched first, so teardown puts
    # the vendored snapshot back for the tests that follow.
    for name, value in (("_networks", ()), ("_refreshed_at", 0.0), ("_refreshing", True)):
        monkeypatch.setattr(eu_gate, name, value)
    monkeypatch.setattr(eu_gate, "_by_source", {"googlebot": [], "bingbot": ["old"]})
    monkeypatch.setattr(eu_gate, "CRAWLER_SOURCES",
                        {"googlebot": "https://g.example/x.json",
                         "bingbot": "https://b.example/x.json", "anthropic": None})

    def fake_fetch(url):
        if url.startswith("https://b."):
            raise OSError("unreachable")
        return eu_gate._parse({"prefixes": [{"ipv4Prefix": "203.0.113.0/24"}]})  # pylint: disable=protected-access

    monkeypatch.setattr(eu_gate, "_fetch", fake_fetch)
    eu_gate._refresh()  # pylint: disable=protected-access
    assert eu_gate._by_source["bingbot"] == ["old"]  # pylint: disable=protected-access
    assert eu_gate._refreshing is False  # pylint: disable=protected-access
    assert any(ip_network_contains(n, "203.0.113.7") for n in eu_gate._networks)  # pylint: disable=protected-access


def ip_network_contains(net, ip):
    return eu_gate.ipaddress.ip_address(ip) in net


PREVIEW_UAS = (
    "LinkedInBot/1.0 (compatible; Mozilla/5.0; Apache-HttpClient +http://www.linkedin.com)",
    "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "Twitterbot/1.0",
    "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)",
    "Slack-ImgProxy (+https://api.slack.com/robots)",
    "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)",
    "TelegramBot (like TwitterBot)",
    "WhatsApp/2.23.20.0",
    "Mozilla/5.0 (compatible; redditbot/1.0; +http://www.reddit.com/feedback)",
    "http.rb/5.1.1 (Mastodon/4.3.0; +https://eupolicy.social/)",
    "Mozilla/5.0 (compatible; Bluesky Cardyb/1.1; +mailto:support@bsky.app)",
)


@pytest.mark.parametrize("user_agent", PREVIEW_UAS)
def test_preview_fetchers_are_recognised(user_agent):
    assert eu_gate.is_link_preview("GET", "/company/abc?tab=graph", user_agent)
    assert eu_gate.is_link_preview("HEAD", "/", user_agent)
    assert eu_gate.is_link_preview("GET", "/og-card.png", user_agent)


@pytest.mark.parametrize("path", (
    "/communications", "/communications/so-much-noise/de",
    "/media/promo/so-much-noise/de.jpg", "/media/promo/so-much-noise/de.mp4",
))
def test_a_shared_film_gets_its_card_poster_and_video(path):
    discord = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
    assert eu_gate.is_link_preview("GET", path, discord)


@pytest.mark.parametrize("user_agent", (
    None, "", "Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0", "curl/8.5.0", "Slackbot 1.0",
))
def test_a_browser_is_not_a_preview_fetcher(user_agent):
    assert not eu_gate.is_link_preview("GET", "/about", user_agent)


@pytest.mark.parametrize("path", (
    "/api/companies/abc", "/capi/stories", "/mcp", "/assets/app.js", "/media/fontem-devenv.mp4",
    "/media/promo/so-much-noise/de.webm", "/media/promo/so-much-noise/../../fontem-devenv.mp4",
    "/media/promo/so-much-noise/deu.mp4", "/communications/so-much-noise/de/x",
    "/uploads/x.jpg", "/sparql", "/company/abc/../../api/x", "/spa.html", None,
))
def test_a_preview_fetcher_gets_pages_and_nothing_else(path):
    assert not eu_gate.is_link_preview("GET", path, "Twitterbot/1.0")


@pytest.mark.parametrize("method", ("POST", "PUT", "DELETE", "OPTIONS", None))
def test_a_preview_fetcher_only_reads(method):
    assert not eu_gate.is_link_preview(method, "/about", "Twitterbot/1.0")


def _gate(monkeypatch, country="RU", **headers):
    """The gate's decision for a visitor at a public address in ``country``."""
    monkeypatch.setattr(geo_ip, "country_for", lambda ip: country)
    monkeypatch.setattr(eu_gate, "is_verified_crawler", lambda ip: False)
    headers.setdefault("x_forwarded_for", "8.8.8.8")
    return geo.eu_gate(Request({
        "type": "http", "method": "GET", "path": "/geo/eu-gate", "client": ("10.42.0.1", 1),
        "headers": [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()],
    }))


def test_gate_marks_a_preview_so_the_web_can_reduce_it(monkeypatch):
    response = _gate(monkeypatch, user_agent="Twitterbot/1.0",
                     x_forwarded_method="GET", x_forwarded_uri="/company/abc")
    assert response.status_code == 204
    assert response.headers["x-dargle-preview"] == "1"


def test_gate_still_refuses_a_person_in_a_blocked_country(monkeypatch):
    response = _gate(monkeypatch, user_agent="Mozilla/5.0 Firefox/140.0",
                     x_forwarded_method="GET", x_forwarded_uri="/company/abc")
    assert response.status_code == 403
    assert "x-dargle-preview" not in response.headers
    assert b"Dargle is not available here" in response.body
    assert b"Europe</h1>" not in response.body


@pytest.mark.parametrize("country", ("US", "CN", "BR"))
def test_gate_admits_a_person_from_outside_europe(monkeypatch, country):
    response = _gate(monkeypatch, country=country, user_agent="Mozilla/5.0 Firefox/140.0",
                     x_forwarded_method="GET", x_forwarded_uri="/company/abc")
    assert response.status_code == 204
    assert "x-dargle-preview" not in response.headers


def test_gate_does_not_mark_someone_it_admits_anyway(monkeypatch):
    # A fetcher from an admitted country is admitted on its address, and
    # gets the page.
    response = _gate(monkeypatch, country="FR", user_agent="Twitterbot/1.0",
                     x_forwarded_method="GET", x_forwarded_uri="/about")
    assert response.status_code == 204
    assert "x-dargle-preview" not in response.headers
