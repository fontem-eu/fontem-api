"""Entity sitemap shards: listed companies and top authorities.

The shape under test is the per-country sharding. A single global "top N"
list buries small member states — the whole of Malta sits below the
German 500th — so every country gets its own file and its own budget.
"""
# pylint: disable=missing-class-docstring,missing-function-docstring,unused-argument,too-few-public-methods,protected-access
from __future__ import annotations

from tests.dishka_fixtures import make_test_client, cleanup_dishka

from src.api.routers import sitemap_entities as se


class _Tx:
    def __init__(self, rows, spy):
        self._rows, self._spy = rows, spy

    def run(self, query, parameters=None, **kwargs):
        self._spy["query"] = query
        self._spy["parameters"] = parameters
        return list(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class _Session:
    def __init__(self, rows, spy):
        self._rows, self._spy = rows, spy

    def begin_transaction(self, **config):
        self._spy["tx_config"] = config
        return _Tx(self._rows, self._spy)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class _Neo4j:
    def __init__(self, rows, spy):
        self._rows, self._spy = rows, spy

    def session(self, **config):
        self._spy["session_config"] = config
        return _Session(self._rows, self._spy)

    def close(self):
        pass


def _client(ids, spy=None):
    # `spy if spy is not None`, not `spy or {}`: an empty dict is falsy,
    # so `or` would hand the fake a different dict than the test holds
    # and every assertion on it would KeyError.
    return make_test_client(
        neo4j_client=_Neo4j([{"id": i} for i in ids], {} if spy is None else spy))


def test_companies_shard_lists_one_url_per_company():
    c = _client(["a1", "b2"])
    try:
        r = c.get("/sitemap-companies-DEU.xml")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/xml")
        assert "<loc>https://dargle.eu/company/a1</loc>" in r.text
        assert "<loc>https://dargle.eu/company/b2</loc>" in r.text
        assert r.text.count("<url>") == 2
    finally:
        cleanup_dishka()


def test_authorities_shard_is_capped_per_country_not_globally():
    """500 for every country, so a small member state is not squeezed out
    by a larger one's tail."""
    spy = {}
    c = _client(["x"], spy)
    try:
        assert c.get("/sitemap-authorities-MLT.xml").status_code == 200
        assert spy["parameters"]["limit"] == se.AUTHORITIES_PER_COUNTRY
        assert spy["parameters"]["country"] == "MLT"
    finally:
        cleanup_dishka()


def test_every_listed_country_gets_its_own_shard():
    c = _client(["x"])
    try:
        for code in ("MLT", "CYP", "DEU", "PRT"):
            assert c.get(f"/sitemap-authorities-{code}.xml").status_code == 200
    finally:
        cleanup_dishka()


def test_a_country_code_is_normalised_to_upper_case():
    spy = {}
    c = _client(["x"], spy)
    try:
        assert c.get("/sitemap-companies-deu.xml").status_code == 200
        assert spy["parameters"]["country"] == "DEU"
    finally:
        cleanup_dishka()


def test_an_unknown_country_is_404_not_an_empty_file():
    """An empty urlset would hide a broken link in the index."""
    c = _client([])
    try:
        assert c.get("/sitemap-companies-ZZZ.xml").status_code == 404
        assert c.get("/sitemap-authorities-USA.xml").status_code == 404
    finally:
        cleanup_dishka()


def test_the_country_list_is_alpha_3_only():
    """Alpha-2 anywhere is the drift #405 fixed at source; a two-letter
    code here would silently match nothing in the graph."""
    assert se.COUNTRIES
    assert all(len(c) == 3 and c.isupper() for c in se.COUNTRIES)
    for expected in ("DEU", "FRA", "PRT", "MLT", "CYP"):
        assert expected in se.COUNTRIES


def test_queries_filter_to_current_valued_contracts_and_active_listings():
    """Superseded notices would double-count spend, and a delisted shell
    is not something to invite a crawler to index."""
    assert "c.is_current" in se._TOP_AUTHORITIES
    assert "coalesce(c.register_value_eur, c.value_eur) IS NOT NULL" in se._TOP_AUTHORITIES
    assert "l.active" in se._LISTED_COMPANIES


def test_the_read_runs_in_a_bounded_read_transaction():
    spy = {}
    c = _client(["x"], spy)
    try:
        c.get("/sitemap-companies-DEU.xml")
        assert spy["tx_config"]["timeout"] == se._QUERY_TIMEOUT_S
    finally:
        cleanup_dishka()


def _with_lists(monkeypatch, lists):
    """Stand in for search.sitemap_entry: {(entity_type, country): ids}."""
    monkeypatch.setattr(se.sitemap_lists, "read",
                        lambda entity_type, country="": lists.get((entity_type, country)))


def test_urls_name_the_public_host():
    """The index is served from dargle.eu, and a sitemap may only list URLs
    on its own host: fontem.eu URLs here were dropped by every crawler."""
    assert se._CANONICAL_URL == "https://dargle.eu"


def test_companies_are_the_listed_ones_then_the_ranked_ones(monkeypatch):
    _with_lists(monkeypatch, {("company", "DEU"): ["b2", "c3"]})
    c = _client(["a1", "b2"])
    try:
        body = c.get("/sitemap-companies-DEU.xml").text
        locs = [line.split("<loc>")[1].split("</loc>")[0]
                for line in body.splitlines() if "<loc>" in line]
        assert locs == ["https://dargle.eu/company/a1", "https://dargle.eu/company/b2",
                        "https://dargle.eu/company/c3"]
    finally:
        cleanup_dishka()


def test_listed_companies_come_from_the_nightly_list_once_it_exists(monkeypatch):
    """Read per request, the listed companies took 13 s for France and a cold
    shard answered 500 at the 30 s bound."""
    _with_lists(monkeypatch, {("listed_company", "FRA"): ["l1", "l2"],
                              ("company", "FRA"): ["l2", "r1"]})
    spy = {}
    c = _client(["graph-pick"], spy)
    try:
        body = c.get("/sitemap-companies-FRA.xml").text
        locs = [line.split("<loc>")[1].split("</loc>")[0]
                for line in body.splitlines() if "<loc>" in line]
        assert locs == ["https://dargle.eu/company/l1", "https://dargle.eu/company/l2",
                        "https://dargle.eu/company/r1"]
        assert "parameters" not in spy  # the graph was not asked
    finally:
        cleanup_dishka()


def test_the_listed_companies_are_read_once_for_every_country():
    from src.data import sitemap_lists  # pylint: disable=import-outside-toplevel
    q = sitemap_lists._LISTED
    assert q.index("(l:Listing)") < q.index("(c:Company)")  # from the 26k listings
    assert "l.active" in q and "$countries" in q


def test_authorities_come_from_the_nightly_list_once_it_exists(monkeypatch):
    _with_lists(monkeypatch, {("authority", "MLT"): ["m1"]})
    spy = {}
    c = _client(["graph-pick"], spy)
    try:
        body = c.get("/sitemap-authorities-MLT.xml").text
        assert "/authority/m1</loc>" in body and "graph-pick" not in body
        assert "parameters" not in spy  # the graph was not asked
    finally:
        cleanup_dishka()


def test_contracts_are_not_advertised_while_their_pages_are_thin(monkeypatch):
    """A contract page restating its notice (median 74 words, 2026-12-24) is
    `noindex, follow` in fontem-web; the sitemap does not name it meanwhile."""
    _with_lists(monkeypatch, {("contract", "FRA"): ["481931-2023"]})
    c = _client([])
    try:
        r = c.get("/sitemap-contracts-FRA.xml")
        assert r.status_code == 200 and "<urlset" in r.text and r.text.count("<url>") == 0
    finally:
        cleanup_dishka()


def test_contract_ids_are_one_path_segment(monkeypatch):
    monkeypatch.setattr(se, "ADVERTISE_THIN_KINDS", True)
    _with_lists(monkeypatch, {("contract", "FRA"): ["2017/S 153-317645", "481931-2023"]})
    c = _client([])
    try:
        body = c.get("/sitemap-contracts-FRA.xml").text
        # The OJ S reference is addressed by its publication number.
        assert "<loc>https://dargle.eu/contract/317645-2017</loc>" in body
        assert "<loc>https://dargle.eu/contract/481931-2023</loc>" in body
    finally:
        cleanup_dishka()


def test_grant_and_lobbyist_shards(monkeypatch):
    _with_lists(monkeypatch, {("eu_cohesion", "CZE"): ["Q7389050"],
                              ("eu_lobbying", ""): ["000075850398-74"]})
    c = _client([])
    try:
        assert "/grant/Q7389050</loc>" in c.get("/sitemap-grants-CZE.xml").text
        assert "/lobbyist/000075850398-74</loc>" in c.get("/sitemap-lobbyists.xml").text
        assert c.get("/sitemap-grants-USA.xml").status_code == 404
        assert c.get("/sitemap-contracts-ZZZ.xml").status_code == 404
    finally:
        cleanup_dishka()


def test_an_unreadable_list_degrades_to_an_empty_shard(monkeypatch):
    def down(*a, **k):
        raise OSError("search database unreachable")

    monkeypatch.setattr(se.sitemap_lists, "read", down)
    c = _client([])
    try:
        r = c.get("/sitemap-grants-DEU.xml")
        assert r.status_code == 200 and r.text.count("<url>") == 0
    finally:
        cleanup_dishka()


def test_the_new_page_kinds_each_have_a_shard():
    """Legal acts and sanctioned entities in one file each; each URL is the
    page's route. Venues and listed funds keep their shards, served empty
    while their pages are thin (medians 50 and 58 words, 2026-12-24)."""
    spy = {}
    c = _client(["X1"], spy)
    try:
        for path, url in (("/sitemap-legal-acts.xml", "/act/X1"),
                          ("/sitemap-sanctions.xml", "/sanction/X1")):
            r = c.get(path)
            assert r.status_code == 200, path
            assert f"<loc>https://dargle.eu{url}</loc>" in r.text, path
        c.get("/sitemap-legal-acts.xml")
        assert spy["parameters"]["min_ties"] == se.MIN_ACT_TIES
        for path in ("/sitemap-venues.xml", "/sitemap-funds-IRL.xml"):
            r = c.get(path)
            assert r.status_code == 200 and r.text.count("<url>") == 0, path
        assert c.get("/sitemap-funds-ZZZ.xml").status_code == 404
    finally:
        cleanup_dishka()


def test_no_url_claims_it_changed_today():
    """A lastmod that is always the day the file was made teaches a search
    engine to ignore it; none is given."""
    c = _client(["X1"])
    try:
        assert "<lastmod>" not in c.get("/sitemap-legal-acts.xml").text
    finally:
        cleanup_dishka()


def test_a_legal_act_needs_enough_ties_for_a_page():
    assert "COUNT { (a)--() } >= $min_ties" in se._LEGAL_ACTS


def test_sanctioned_people_stay_out_of_the_sitemap():
    assert "subject_type: 'entity'" in se._SANCTIONED_ENTITIES
