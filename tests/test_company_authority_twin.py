"""A company record that is one public body with an :Authority says so.

The consolidator asserts SAME_AS between a :Company and an :Authority with
the same name and country (fontem/gitops#765); the owner's model is that
the class is then an authority. The company profile carries the
authority's id so the web sends the reader to the authority's page.
"""
from src.data.graph.identity import authority_twin
from tests.dishka_fixtures import cleanup_dishka, make_test_client


class _Result:
    def __init__(self, row=None):
        self._row = row

    def single(self):
        return self._row

    def data(self):
        return []


class _Graph:
    """Answers the twin lookup with ``twin``; every other query empty."""

    def __init__(self, twin):
        self.twin, self.asked = twin, []

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, query, **kwargs):
        self.asked.append((query, kwargs))
        if "me:Authority" in query:
            return _Result({"authority_id": self.twin} if self.twin else None)
        return _Result()


class _Contracts:
    @staticmethod
    def get_company_contracts(gmr_id, **_):
        return {"company_name": "Region Auvergne-Rhône-Alpes", "country": "FRA",
                "contract_count": 0, "total_contract_value_eur": 0, "contracts": [],
                "gmr_id": gmr_id}


class _People:
    @staticmethod
    def get_company_directors(_gmr_id):
        return []


def test_the_lookup_walks_the_identity_class_and_keeps_the_authority():
    graph = _Graph("a-1")
    assert authority_twin(graph, "c-1") == "a-1"
    assert len(graph.asked) == 1
    query, kwargs = graph.asked[0]
    assert "apoc.path.subgraphNodes" in query
    assert "relationshipFilter: 'SAME_AS'" in query
    assert "WITH me WHERE me:Authority" in query
    assert kwargs == {"gid": "c-1"}


def test_no_authority_in_the_class_is_none():
    assert authority_twin(_Graph(None), "c-1") is None


def _profile(twin):
    client = make_test_client(contract_source=_Contracts(), person_source=_People(),
                              neo4j_client=_Graph(twin))
    try:
        return client.get("/companies/c-1").json()
    finally:
        cleanup_dishka()


def test_the_company_profile_names_its_authority():
    assert _profile("a-1")["authority_id"] == "a-1"


def test_an_ordinary_company_has_none():
    assert _profile(None)["authority_id"] is None
