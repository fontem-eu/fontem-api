"""link_by_keys: the keys it reads, and what it writes for them."""
from collections import Counter

import pytest

from src.etl import gmr_id
from src.etl import link_by_keys as lbk


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------

def test_a_cpv_code_is_eight_digits_without_its_check_digit():
    """A CPV code is eight digits without its check digit."""
    assert lbk.cpv_code("79950000") == "79950000"
    assert lbk.cpv_code(" 45233140-2 ") == "45233140"
    assert lbk.cpv_code("4523314") is None
    assert lbk.cpv_code(None) is None


def test_a_nuts_code_is_a_region_not_a_country():
    """A NUTS code is a region, not a bare country."""
    assert lbk.nuts_code("DE254") == "DE254"
    assert lbk.nuts_code(" fr10 ") == "FR10"
    assert lbk.nuts_code("DE") is None
    assert lbk.nuts_code("DE2545") is None
    assert lbk.nuts_code(None) is None


def test_a_sanctions_legal_basis_is_an_act():
    """Since 2015 one number is one act whatever its type; before, the
    regulation's own number."""
    assert lbk.basis_celexes("2019/352 (OJ L64)") == ["32019R0352", "32019L0352", "32019D0352"]
    assert lbk.basis_celexes("34/2012 (OJ L15)") == ["32012R0034"]
    assert lbk.basis_celexes("1210/2003 (OJ L169)") == ["32003R1210"]
    assert lbk.basis_celexes("2024//1172 (OJ L19042024)")[0] == "32024R1172"
    assert not lbk.basis_celexes("2025/90279 (OJ L202590279) [corr. 28.03.2025]")
    assert not lbk.basis_celexes(None)
    assert not lbk.basis_celexes("see annex")


def test_the_acts_a_lobbyist_cites_are_read_in_every_style():
    """The acts a lobbyist cites are read in every style filers use."""
    text = ("Artificial Intelligence Act (Regulation (EU) 2024/1689); REACH, Regulation (EC) "
            "No 1907/2006; the EU ETS Directive 2003/87/EC; food information, Regulation (EU) "
            "No 1169/2011; NIS2, which the filer calls Regulation (EU) 2022/2555; market "
            "surveillance No 1020/2019 as written: Regulation (EU) No 1020/2019.")
    acts = lbk.cited_acts(text)
    for celex in ("32024R1689", "32006R1907", "32003L0087", "32011R1169", "32022L2555",
                  "32019R1020"):
        assert celex in acts
    assert "31169R2011" not in acts
    assert not lbk.cited_acts(None)
    assert not lbk.cited_acts("the AI Act")


def test_the_procedures_a_lobbyist_cites_take_the_parliaments_key():
    """The procedures a lobbyist cites take the parliament's key."""
    text = "Following 2021/0106(COD) and 2023/0447 (COD); not 2021/0106 alone."
    assert lbk.cited_procedures(text) == {"2021-0106", "2023-0447"}


def test_a_final_votes_voters_carry_their_side_and_any_correction():
    """A final vote's voters carry their side and any correction."""
    vote = {"voters_for": ["1", "2"], "voters_against": ["3"], "voters_abstention": None,
            "corrected_to_against": ["2"]}
    assert lbk.voters(vote) == {
        "1": {"position": "for", "corrected_to": None},
        "2": {"position": "for", "corrected_to": "against"},
        "3": {"position": "against", "corrected_to": None},
    }


# ---------------------------------------------------------------------------
# Writes, on a graph in memory
# ---------------------------------------------------------------------------

class FakeGraph(lbk.Graph):
    """Reads answered by the first matching fragment; writes recorded."""

    def __init__(self, answers, dry_run=False):
        super().__init__(driver=None, dry_run=dry_run)
        self.answers = answers
        self.writes: list[tuple[str, list]] = []
        self.executed: list[str] = []

    def read(self, cypher, **params):
        for fragment, rows in self.answers:
            if fragment in cypher:
                return rows(params) if callable(rows) else rows
        raise AssertionError(f"unexpected read: {cypher[:80]}")

    def write(self, cypher, rows, **params):
        if rows and not self.dry_run:
            self.writes.append((cypher, list(rows)))
        return len(rows)

    def execute(self, cypher):
        if not self.dry_run:
            self.executed.append(cypher)

    def pages(self, label, tail, **params):
        yield self.read(f"PAGE {label}", **params)


def test_a_contract_links_to_its_cpv_code_when_the_taxonomy_has_it():
    """A contract links to its CPV code when the taxonomy has it."""
    graph = FakeGraph([
        ("MATCH (t:Cpv)", [{"k": "79950000"}]),
        ("PAGE Contract", [{"eid": "c1", "value": "79950000"}, {"eid": "c2", "value": "99999999"},
                           {"eid": "c3", "value": None}]),
    ])
    link = lbk.single_links()[0]
    counts = lbk.link_single(graph, link)
    assert counts == Counter(linked=1, not_a_target=2)
    cypher, rows = graph.writes[0]
    assert rows == [{"eid": "c1", "key": "79950000"}]
    assert "MERGE (n)-[r:CLASSIFIED_AS]->(t)" in cypher
    assert "old.source = $source" in cypher


def test_a_single_link_reads_only_nodes_missing_the_edge_to_their_key():
    """A single link reads only nodes missing the edge to their key."""
    place = lbk.single_links()[1]
    assert "NOT EXISTS { (n)-[:PERFORMED_IN]->(:NUTSRegion { code: n.nuts }) }" in place.tail()


def test_a_venue_links_to_the_company_its_operator_lei_derives():
    """A venue links to the company its operator's LEI derives; one already
    linked there is left alone."""
    lei = "969500UIC89GT3UL7L24"
    gid = str(gmr_id.from_lei(lei))
    graph = FakeGraph([("MATCH (v:Venue)", [
        {"eid": "v1", "lei": lei, "linked": [gid], "holders": ["other", gid]},
        {"eid": "v2", "lei": lei, "linked": [], "holders": ["other", gid]},
    ])])
    assert lbk.link_operators(graph) == Counter(current=1, linked=1)
    assert graph.writes[0][1] == [{"eid": "v2", "lei": lei, "target": gid}]


def test_a_venue_whose_operator_no_company_derives_takes_the_first_holder():
    """Without the derived company a venue links to the first company carrying
    the LEI, and stays linked there run after run."""
    lei = "969500UIC89GT3UL7L24"
    assert lbk.operator_target(lei, ["b", None, "a"]) == "a"
    graph = FakeGraph([("MATCH (v:Venue)", [
        {"eid": "v1", "lei": lei, "linked": ["a"], "holders": ["b", "a"]},
    ])])
    assert lbk.link_operators(graph) == Counter(current=1)
    assert not graph.writes


def test_a_venue_whose_operator_lei_no_company_carries_is_left_alone():
    """A venue whose operator's LEI no company carries is counted, not written;
    one still linked from before loses that edge."""
    graph = FakeGraph([("MATCH (v:Venue)", [
        {"eid": "v1", "lei": "X" * 20, "linked": [], "holders": []},
        {"eid": "v2", "lei": "X" * 20, "linked": ["gone"], "holders": []},
    ])])
    assert lbk.link_operators(graph) == Counter(no_company=1, unlinked=1)
    assert graph.writes[0][1] == [{"eid": "v2", "lei": "X" * 20, "target": None}]


def test_a_vote_whose_edges_match_its_lists_is_left_alone_and_another_rebuilt():
    """A vote whose edges match its lists is left alone; one that differs is
    rebuilt whole, for the members the graph holds."""
    current = {"eid": "v1", "voters_for": ["1"], "held": [["1", "for", None]]}
    revised = {"eid": "v2", "voters_for": ["1"], "voters_against": ["2", "9"],
               "held": [["1", "against", None]]}
    graph = FakeGraph([
        ("MATCH (t:Politician)", [{"k": "1"}, {"k": "2"}]),
        ("RETURN count(v)", [{"n": 2}]),
        ("WITH v ORDER BY v.vote_id", [current, revised]),
    ])
    counts = lbk.link_votes(graph)
    assert counts == Counter(current=1, votes_rebuilt=1, edges_written=2)
    assert graph.writes[0][1] == [{"eid": "v2"}]
    assert graph.writes[1][1] == [
        {"eid": "v2", "pid": "1", "position": "for", "corrected_to": None},
        {"eid": "v2", "pid": "2", "position": "against", "corrected_to": None}]
    assert "coalesce(v.final, false) = false" in graph.executed[0]


def test_a_lobbyist_follows_what_its_text_cites_and_no_longer_what_it_dropped():
    """A lobbyist follows what its text cites and no longer what it dropped."""
    graph = FakeGraph([
        ("MATCH (t:LegalAct)", [{"k": "32024R1689"}, {"k": "32016R0679"}]),
        ("MATCH (t:LegislativeProcedure)", [{"k": "2021-0106"}]),
        ("PAGE Lobbyist", [{"eid": "l1", "acts": ["32016R0679"], "procedures": [],
                            "text": "AI Act, Regulation (EU) 2024/1689; 2021/0106(COD)"}]),
    ])
    counts = lbk.link_lobbyists(graph)
    assert counts == Counter(acts_removed=1, acts_added=1, procedures_added=1)
    removed, added_acts, added_procedures = (rows for _, rows in graph.writes)
    assert removed == [{"eid": "l1", "key": "32016R0679"}]
    assert added_acts == [{"eid": "l1", "key": "32024R1689"}]
    assert added_procedures == [{"eid": "l1", "key": "2021-0106"}]


def test_a_sanction_links_to_its_listing_act_and_a_country_programme():
    """A sanction links to its listing act and to the country of a country
    programme; a thematic programme concerns no country."""
    graph = FakeGraph([
        ("MATCH (t:LegalAct)", [{"k": "32019R0352"}]),
        ("MATCH (t:Country)", [{"k": "UKR"}]),
        ("PAGE SanctionedEntity", [
            {"eid": "s1", "basis": "2019/352 (OJ L64)", "regime": "UKR", "acts": [],
             "countries": []},
            {"eid": "s2", "basis": "34/2012 (OJ L15)", "regime": "TAQA", "acts": [],
             "countries": []},
        ]),
    ])
    counts = lbk.link_sanctions(graph)
    assert counts == Counter(acts_added=1, countries_added=1)
    assert [rows for _, rows in graph.writes] == [[{"eid": "s1", "key": "32019R0352"}],
                                                  [{"eid": "s1", "key": "UKR"}]]


def test_a_dry_run_counts_and_writes_nothing():
    """A dry run counts what it would write and writes nothing."""
    graph = FakeGraph([("MATCH (v:Venue)", [{"eid": "v1", "lei": "X" * 20, "linked": [],
                                             "holders": ["a"]}])],
                      dry_run=True)
    assert lbk.run(graph, ["operator"])["operator"] == {"linked": 1}
    assert not graph.writes


def test_an_unknown_step_is_refused():
    """An unknown step is refused before anything connects."""
    with pytest.raises(SystemExit):
        lbk.main(["--only", "votes,nonsense"])
