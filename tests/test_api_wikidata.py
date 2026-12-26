"""GET /wikidata/{qid} and the mirror reader behind it.

The bindings below are shaped the way the prod mirror answered on
2026-10-11 (Siemens, Q81230): typed values, language-tagged labels, the
item listed among its own owners.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,protected-access,redefined-outer-name

import pytest

from src.data.graph.wikidata_link import linked_qid
from src.data.sparql import wikidata_mirror as wm
from tests.dishka_fixtures import cleanup_dishka, make_test_client


def _uri(v):
    return {"type": "uri", "value": v}


def _lit(v, lang=None):
    out = {"type": "literal", "value": v}
    if lang:
        out["xml:lang"] = lang
    return out


def _fact(prop, obj, label=None):
    row = {"p": _uri(wm.WDT + prop), "o": obj}
    if label:
        row["olabel"] = _lit(label, "pt")
    return row


#: What marks the query for an item's own label, and for its description.
LABEL_OF = f"<{wm.LABEL}> ?v "
DESCRIPTION_OF = f"<{wm.DESCRIPTION}> ?v "


class _Scripted(wm.WikidataMirror):
    """Answers each query from the first rule whose marker it contains."""

    def __init__(self, rules):
        super().__init__(sparql_endpoint="http://mirror.invalid/sparql")
        self.rules = rules
        self.queries: list[str] = []

    def _select(self, query):
        self.queries.append(query)
        for marker, rows in self.rules:
            if marker in query:
                return rows
        return []


SIEMENS_FACTS = [
    _fact("P31", _uri(wm.WD + "Q4830453"), "negócio"),
    _fact("P17", _uri(wm.WD + "Q183"), "Alemanha"),
    _fact("P571", _lit("1847-10-01T00:00:00Z")),
    _fact("P127", _uri(wm.WD + "Q81230"), "Siemens AG"),     # itself
    _fact("P127", _uri(wm.WD + "Q219635"), "BlackRock"),
    _fact("P127", _uri(wm.WD + "Q219635"), "BlackRock Inc."),  # relabelled since the load
    _fact("P856", _uri("https://www.siemens.com/")),
    *[_fact("P355", _uri(wm.WD + f"Q{900 + i}"), f"Sub {i}") for i in range(13)],
]


def _siemens(graph_rows=None):
    return _Scripted([
        ("SELECT (1 AS ?x)", graph_rows if graph_rows is not None else [{"x": _lit("1")}]),
        (LABEL_OF, [{"v": _lit("Siemens AG", "en")}]),
        (DESCRIPTION_OF, [{"v": _lit("German conglomerate", "en")},
                          {"v": _lit("conglomerado alemão", "pt")}]),
        ("SELECT DISTINCT ?p ?o ?olabel", SIEMENS_FACTS),
        ("SELECT ?p ?label", [{"p": _uri(wm.WD + p), "label": _lit(l, "pt")} for p, l in
                              (("P31", "instância de"), ("P17", "país"), ("P571", "fundação"),
                               ("P127", "propriedade de"), ("P355", "subsidiárias"),
                               ("P856", "sítio oficial"))]),
    ])


def test_item_assembles_labelled_facts_in_order():
    item = _siemens().item("Q81230", "pt")
    assert item["label"] == "Siemens AG"
    assert item["description"] == "conglomerado alemão"
    assert item["url"] == "https://www.wikidata.org/wiki/Q81230"
    props = [f["property"] for f in item["facts"]]
    assert props == ["P31", "P17", "P571", "P127", "P355", "P856"]
    facts = {f["property"]: f for f in item["facts"]}
    assert facts["P17"] == {"property": "P17", "label": "país",
                            "values": [{"qid": "Q183", "label": "Alemanha"}]}
    # A year, never the invented day.
    assert facts["P571"]["values"] == [{"value": "1847"}]
    # Itself is not its own owner; one item, one entry, whatever its labels.
    assert facts["P127"]["values"] == [{"qid": "Q219635", "label": "BlackRock"}]
    assert facts["P856"]["values"] == [{"url": "https://www.siemens.com/"}]
    assert len(facts["P355"]["values"]) == wm.MAX_VALUES
    assert facts["P355"]["more"] == 3


def test_an_item_with_many_labels_is_read():
    # Prod's Virtuoso on 2026-12-21, for France and for the EU: label and
    # description in one query is refused unrun ("estimated execution time
    # 750 (sec) exceeds the limit of 60 (sec)"); each alone is answered.
    class _Refusing(_Scripted):
        def _select(self, query):
            if wm.LABEL in query and wm.DESCRIPTION in query:
                raise wm.MirrorUnavailable("500 SPARQL Request Failed")
            return super()._select(query)

    mirror = _Refusing([
        ("SELECT (1 AS ?x)", [{"x": _lit("1")}]),
        (LABEL_OF, [{"v": _lit("France", "en")}, {"v": _lit("França", "pt")}]),
        (DESCRIPTION_OF, [{"v": _lit("country in Western Europe", "en")}]),
    ])
    item = mirror.item("Q142", "pt")
    assert (item["label"], item["description"]) == ("França", "country in Western Europe")


def test_item_reads_the_live_graph_when_it_holds_the_item():
    mirror = _siemens()
    mirror.item("Q81230", "pt")
    facts_query = next(q for q in mirror.queries if "?olabel" in q)
    assert f"GRAPH <{wm.LIVE_GRAPH}>" in facts_query


def test_unknown_or_malformed_items_are_none():
    assert _siemens(graph_rows=[]).item("Q81230", "en") is None
    assert _siemens().item("81230", "en") is None
    assert _siemens().item("Q1) } DROP", "en") is None


def test_item_is_cached():
    mirror = _siemens()
    mirror.item("Q81230", "pt")
    asked = len(mirror.queries)
    mirror.item("Q81230", "pt")
    assert len(mirror.queries) == asked


def test_heads_of_government_carry_their_party():
    mirror = _Scripted([
        ("SELECT (1 AS ?x)", [{"x": _lit("1")}]),
        (LABEL_OF, [{"v": _lit("Lyon", "fr")}]),
        ("SELECT DISTINCT ?p ?o ?olabel",
         [_fact("P6", _uri(wm.WD + "Q3117020"), "Grégory Doucet")]),
        ("?h ?party", [{"h": _uri(wm.WD + "Q3117020"), "party": _lit("Les Écologistes", "fr")}]),
    ])
    [fact] = mirror.item("Q456", "fr")["facts"]
    assert fact["values"] == [{"qid": "Q3117020", "label": "Grégory Doucet",
                               "party": "Les Écologistes"}]


def test_transport_failure_is_mirror_unavailable(monkeypatch):
    import httpx  # pylint: disable=import-outside-toplevel

    class _Boom:
        def __init__(self, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def post(self, *_a, **_k):
            raise httpx.ConnectError("refused")
    monkeypatch.setattr(wm.httpx, "Client", _Boom)
    mirror = wm.WikidataMirror(sparql_endpoint="http://mirror.invalid/sparql")
    with pytest.raises(wm.MirrorUnavailable):
        mirror.item("Q1")


def test_from_env_defaults_to_the_prod_mirror(monkeypatch):
    monkeypatch.delenv("WIKIDATA_SPARQL_URL", raising=False)
    assert wm.WikidataMirror.from_env().sparql_endpoint == wm.DEFAULT_URL


# ── route ────────────────────────────────────────────────────────────


class _Fixed:
    def __init__(self, item=None, error=None):
        self._item, self._error = item, error
        self.asked = []

    def item(self, qid, lang="en"):
        self.asked.append((qid, lang))
        if self._error:
            raise self._error
        return self._item


@pytest.fixture
def client_with():
    made = []

    def _make(mirror):
        made.append(make_test_client(wikidata=mirror))
        return made[-1]
    yield _make
    cleanup_dishka()


def test_route_returns_the_item_in_the_readers_language(client_with):
    mirror = _Fixed(item={"qid": "Q81230", "facts": []})
    r = client_with(mirror).get("/wikidata/Q81230?lang=pt-PT")
    assert r.status_code == 200
    assert r.json() == {"qid": "Q81230", "facts": []}
    assert mirror.asked == [("Q81230", "pt")]


def test_route_falls_back_to_english(client_with):
    mirror = _Fixed(item={"qid": "Q1"})
    client_with(mirror).get("/wikidata/Q1?lang=xx")
    assert mirror.asked == [("Q1", "en")]


def test_route_404s(client_with):
    assert client_with(_Fixed(item=None)).get("/wikidata/Q1").status_code == 404
    assert client_with(_Fixed(item={"qid": "Q1"})).get("/wikidata/P31").status_code == 404


def test_route_503s_when_the_mirror_is_down_or_absent(client_with):
    down = _Fixed(error=wm.MirrorUnavailable("timeout"))
    assert client_with(down).get("/wikidata/Q1").status_code == 503
    assert client_with(None).get("/wikidata/Q1").status_code == 503


# ── the HAS_WIKI lookup ──────────────────────────────────────────────


class _Session:
    def __init__(self, row):
        self.row, self.query = row, None

    def run(self, query, **_):
        self.query = query
        return self

    def single(self):
        return self.row


def test_linked_qid_asks_the_entity_and_its_twins():
    session = _Session({"qid": "Q81230"})
    assert linked_qid(session, "Company", "g1") == "Q81230"
    assert "(e:Company {gmr_id: $id})" in session.query
    assert "SAME_AS*0..1" in session.query
    assert linked_qid(_Session(None), "Lobbyist", "1-23") is None


def test_linked_qid_refuses_unknown_labels():
    session = _Session(None)
    with pytest.raises(KeyError):
        linked_qid(session, "Contract", "x")


def test_labels_fall_back_to_any_language_rather_than_the_bare_id():
    # A Spanish association labelled in Spanish alone (Q131899035 on
    # 2026-10-11): neither the reader's language nor English has a label.
    mirror = _Scripted([
        ("SELECT (1 AS ?x)", [{"x": _lit("1")}]),
        ("SELECT DISTINCT ?p ?o ?olabel", [_fact("P31", _uri(wm.WD + "Q43229"))]),
        ("SAMPLE(?l)", [
            {"o": _uri(wm.WD + "Q131899035"), "label": _lit("Asociación Mediterránea", "es")},
            {"o": _uri(wm.WD + "Q43229"), "label": _lit("organización", "es")},
        ]),
    ])
    item = mirror.item("Q131899035", "pt")
    assert item["label"] == "Asociación Mediterránea"
    assert item["facts"][0]["values"] == [{"qid": "Q43229", "label": "organización"}]


def test_a_value_with_no_label_anywhere_shows_its_id():
    mirror = _Scripted([
        ("SELECT (1 AS ?x)", [{"x": _lit("1")}]),
        (LABEL_OF, [{"v": _lit("X", "en")}]),
        ("SELECT DISTINCT ?p ?o ?olabel", [_fact("P31", _uri(wm.WD + "Q999"))]),
    ])
    assert mirror.item("Q1", "en")["facts"][0]["values"] == [{"qid": "Q999", "label": "Q999"}]


# ── wikidata_qid on the company and authority profiles ───────────────


class _GraphResult:
    def __init__(self, row=None):
        self._row = row

    def single(self):
        return self._row

    def data(self):
        return []


class _LinkedGraph:
    """Answers the HAS_WIKI lookup with ``qid``; every other query empty."""

    def __init__(self, qid):
        self.qid, self.asked = qid, []

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, query, **kwargs):
        self.asked.append((query, kwargs))
        if "HAS_WIKI" in query:
            return _GraphResult({"qid": self.qid} if self.qid else None)
        return _GraphResult()


class _Contracts:
    @staticmethod
    def get_company_contracts(gmr_id, **_):
        return {"company_name": "Siemens AG", "country": "DEU", "contract_count": 8,
                "total_contract_value_eur": 1.0, "contracts": [], "gmr_id": gmr_id}

    @staticmethod
    def get_authority_contracts(authority_id, **_):
        return {"authority_name": "Hammarö kommun", "country": "SWE", "contract_count": 3,
                "total_spend_eur": 1.0, "contracts": [], "authority_id": authority_id}


class _People:
    @staticmethod
    def get_company_directors(_gmr_id):
        return []


@pytest.mark.parametrize("path, label, qid", [
    ("/companies/g1", "Company", "Q81230"),
    ("/authorities/a1", "Authority", "Q499359"),
])
def test_profiles_carry_the_linked_item(path, label, qid):
    graph = _LinkedGraph(qid)
    client = make_test_client(contract_source=_Contracts(), person_source=_People(),
                              neo4j_client=graph)
    try:
        body = client.get(path).json()
    finally:
        cleanup_dishka()
    assert body["wikidata_qid"] == qid
    [(query, kwargs)] = [(q, k) for q, k in graph.asked if "HAS_WIKI" in q]
    assert f"(e:{label} " in query
    assert kwargs["id"] == path.rsplit("/", 1)[1]


@pytest.mark.parametrize("path", ["/companies/g1", "/authorities/a1"])
def test_an_unlinked_profile_says_none(path):
    client = make_test_client(contract_source=_Contracts(), person_source=_People(),
                              neo4j_client=_LinkedGraph(None))
    try:
        assert client.get(path).json()["wikidata_qid"] is None
    finally:
        cleanup_dishka()
