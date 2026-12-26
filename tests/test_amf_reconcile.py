"""load_amf_notices --reconcile (src/amf/reconcile.py): every stake again,
then the AMF edges and AMF-minted nodes this reading no longer makes are
retracted, and nothing another loader made or something else holds."""
from __future__ import annotations

from src.amf import graph, reconcile
from src.etl.registers.common import MemoryState
from tests.test_amf_graph import FakeSinks, _stakes

ID = graph.IRI
LVMH = f"{ID}Company/lvmh-id"


def _graph(owns, holds=None, minters=None, asked=None):
    def _holds(iris):
        if asked is not None:
            asked.extend(iris)
        return {i: (holds or {}).get(i, "") for i in iris}
    return reconcile.Graph(owns=lambda: set(owns), holds=_holds,
                           minters=lambda iris: {i: (minters or {}).get(i, {reconcile.PRODUCER})
                                                 for i in iris})


def _emitted(fake, event_type):
    return [p for t, _, p in fake.events if t == event_type]


def _produced():
    """The edges a plain run of _stakes() makes, as the graph would hold them."""
    fake = FakeSinks(known={"Christian Dior": "dior-id"}, listed={"FR0000121014": "lvmh-id"})
    produced: set = set()
    graph.run(_stakes(), MemoryState(), fake.sinks(), produced=produced)
    return produced


def test_a_reconcile_re_emits_every_stake_and_retracts_the_misread_one():
    state = MemoryState()
    fake = FakeSinks(known={"Christian Dior": "dior-id"}, listed={"FR0000121014": "lvmh-id"})
    graph.run(_stakes(), state, fake.sinks())
    junk = f"{ID}Company/minted:Christian Dior2&"
    owns = _produced() | {(junk, LVMH)}
    fake = FakeSinks(known={"Christian Dior": "dior-id"}, listed={"FR0000121014": "lvmh-id"})

    out = reconcile.reconcile(_stakes(), state, fake.sinks(), _graph(owns))

    assert out["emitted"] == 4
    assert out["unchanged"] == 0      # everything again
    assert _emitted(fake, "RetractRelationship") == [{
        "src_iri": junk, "dst_iri": LVMH, "predicate": "owns",
        "source_dataset": "amf-bdif", "reason": "no_longer_asserted"}]
    assert _emitted(fake, "RetractMintedEntity") == [{
        "entity_iri": junk, "source_dataset": "amf-bdif", "reason": "no_longer_asserted"}]
    assert (out["edges_retracted"], out["entities_retracted"]) == (1, 1)
    # retractions come after the upserts, each batch committed
    kinds = [t for t, _, _ in fake.events]
    assert kinds.index("RetractRelationship") > max(
        i for i, t in enumerate(kinds) if t == "UpsertRelationship")
    assert kinds[-1] == "RetractMintedEntity"


def test_an_issuer_still_used_stays_and_only_ends_no_longer_used_are_asked():
    junk = f"{ID}Company/minted:Christian Dior2&"
    asked: list[str] = []
    fake = FakeSinks(known={"Christian Dior": "dior-id"}, listed={"FR0000121014": "lvmh-id"})
    reconcile.reconcile(_stakes(), MemoryState(), fake.sinks(),
                        _graph(_produced() | {(junk, LVMH)}, asked=asked))
    assert asked == [junk]          # LVMH is still an issuer of this run


def test_a_node_another_loader_upserted_stays():
    junk = f"{ID}Company/minted:Christian Dior2&"
    fake = FakeSinks(known={"Christian Dior": "dior-id"}, listed={"FR0000121014": "lvmh-id"})
    out = reconcile.reconcile(_stakes(), MemoryState(), fake.sinks(), _graph(
        _produced() | {(junk, LVMH)},
        minters={junk: {reconcile.PRODUCER, "load_ftm"}}))
    assert len(_emitted(fake, "RetractRelationship")) == 1     # its AMF edge still goes
    assert not _emitted(fake, "RetractMintedEntity")
    assert out["kept_other_producer"] == 1


def test_a_node_held_in_the_graph_or_not_in_it_stays():
    held = f"{ID}Company/minted:Natixis1"
    coded = f"{ID}Company/minted:Euronext1"
    absent = f"{ID}Person/p-gone"
    fake = FakeSinks(known={"Christian Dior": "dior-id"}, listed={"FR0000121014": "lvmh-id"})

    def holds(iris):
        return {i: why for i, why in ((held, "linked"), (coded, "identifier")) if i in iris}
    g = reconcile.Graph(owns=lambda: _produced() | {(held, LVMH), (coded, LVMH), (absent, LVMH)},
                        holds=holds, minters=lambda iris: {i: {reconcile.PRODUCER} for i in iris})
    out = reconcile.reconcile(_stakes(), MemoryState(), fake.sinks(), g)
    assert not _emitted(fake, "RetractMintedEntity")
    assert (out["kept_linked"], out["kept_identifier"], out["not_in_graph"]) == (1, 1, 1)


def test_a_node_never_upserted_in_the_log_stays():
    junk = f"{ID}Company/minted:Christian Dior2&"
    fake = FakeSinks(known={"Christian Dior": "dior-id"}, listed={"FR0000121014": "lvmh-id"})
    g = reconcile.Graph(owns=lambda: _produced() | {(junk, LVMH)},
                        holds=lambda iris: {i: "" for i in iris}, minters=lambda iris: {})
    reconcile.reconcile(_stakes(), MemoryState(), fake.sinks(), g)
    assert not _emitted(fake, "RetractMintedEntity")


def test_stakes_no_longer_read_are_forgotten():
    state = MemoryState()
    state.remember(graph.DATASET, "stake", [("FR0000121014|christiandior2", "d", "junk")])
    fake = FakeSinks(known={"Christian Dior": "dior-id"}, listed={"FR0000121014": "lvmh-id"})
    out = reconcile.reconcile(_stakes(), state, fake.sinks(), _graph(_produced()))
    assert out["stakes_forgotten"] == 1
    assert "FR0000121014|christiandior2" not in state.keys(graph.DATASET, "stake")
    assert len(state.keys(graph.DATASET, "stake")) == 4


class _Session:  # pylint: disable=too-few-public-methods
    """Answers the two graph reads with canned rows; records the queries."""

    def __init__(self, rows_by_label):
        self.rows_by_label = rows_by_label
        self.calls: list[tuple[str, dict]] = []

    def run(self, cypher, **params):
        """Rows for the label the query matches."""
        self.calls.append((cypher, params))
        if "r:OWNS" in cypher and "RETURN CASE" in cypher:
            return [{"seg": "Person", "a": "p1", "b": "c1"},
                    {"seg": "Company", "a": "h1", "b": "c1"}]
        for label, rows in self.rows_by_label.items():
            if f"(n:{label} " in cypher:
                return [r for r in rows if r["id"] in params["ids"]]
        return []


def test_the_graph_reads_build_iris_and_reasons():
    session = _Session({"Company": [{"id": "h1", "hard": False, "others": 0},
                                    {"id": "h2", "hard": True, "others": 0}],
                        "InvestmentFund": [{"id": "f1", "hard": False, "others": 2}],
                        "Person": [{"id": "p1", "hard": False, "others": 0}]})
    assert reconcile.owns_in_graph(session) == {(f"{ID}Person/p1", f"{ID}Company/c1"),
                                                (f"{ID}Company/h1", f"{ID}Company/c1")}
    holds = reconcile.holds_in_graph(session, [f"{ID}Company/h1", f"{ID}Company/h2",
                                               f"{ID}Company/f1", f"{ID}Person/p1",
                                               f"{ID}Authority/a1"])
    assert holds == {f"{ID}Company/h1": "", f"{ID}Company/h2": "identifier",
                     f"{ID}Company/f1": "linked", f"{ID}Person/p1": ""}
    assert all("source_dataset = $ds" in c for c, _ in session.calls[1:])
    assert all("coalesce(r.reviewed, false) = false" in c for c, _ in session.calls[1:])


def test_the_log_is_read_by_iri_never_by_producer():
    calls = []

    class _Conn:  # pylint: disable=too-few-public-methods
        def execute(self, sql, params):
            """Canned rows."""
            calls.append((sql, params))
            return type("R", (), {"fetchall": lambda self: [("x", ["load_amf_notices"])]})()
    out = reconcile.minters_in_log(_Conn(), ["x", "y"])
    assert out == {"x": {"load_amf_notices"}}
    sql, params = calls[0]
    assert "iri = ANY(%s)" in sql
    assert "producer =" not in sql
    assert params == (["x", "y"], ["UpsertCompany", "UpsertPerson", "UpsertInvestmentFund"])
