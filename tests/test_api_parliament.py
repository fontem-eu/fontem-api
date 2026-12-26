"""Politicians and debates: what the endpoints make of the graph's nodes.
Titles, speeches and votes are records of November 2026, cut short."""
# pylint: disable=redefined-outer-name
import pytest

from src.api.parliament_texts import groups_of, politician_view, speaker_view, title_of
from src.data.graph.graph_parliament_source import GraphParliamentSource
from tests.dishka_fixtures import cleanup_dishka, make_test_client

DEBATE = {
    "debate_id": "MTG-PL-2026-11-25-PVCRE-ITM-14", "sitting_date": "2026-11-25",
    "kind": "PLENARY_DEBATE", "report_id": "CRE-10-2026-11-25-ITM-014",
    "title_en": ("14. Political and media hate speech fuelling racism and violence in Europe "
                 "(debate)"),
    "title_pt": "14. Discurso de ódio político e mediático na Europa (debate)",
    "start_time": "2026-11-25T16:40:02+01:00"}
KELLER = {
    "person_id": "22858", "name": "Fabienne Keller", "is_member": True, "country": "FRA",
    "group": "Renew", "group_name": "Renew Europe Group", "party": "Ren",
    "party_name": "Renaissance", "mandate_ends": ["2024-07-15", ""],
    "party_codes": ["Agir", "Ren"], "party_names": ["Agir - La Droite constructive", "Renaissance"],
    "party_starts": ["2019-07-02", "2024-07-16"], "party_ends": ["2024-07-15", ""],
    "group_codes": ["Renew"], "group_names": [""], "group_starts": ["2024-07-16"],
    "group_ends": [""], "final_votes_for": 812, "final_votes_against": 301}
SPEECH = {
    "speech_id": "MTG-PL-2026-11-26-OTH-2017106742773", "sitting_date": "2026-11-26",
    "kind": "speech", "language": "fr", "text": "Monsieur le Président, …",
    "text_en": "Mr President, …", "text_en_origin": "machine", "speaker_group": "Renew",
    "report_id": "CRE-10-2026-11-26-ITM-005"}
VAW = {"process_id": "2022-0066", "label": "2022/0066(COD)",
       "title": {"title_en": "Combating violence against women and domestic violence"},
       "laws": [{"celex": "32024L1385", "title_en": "Directive (EU) 2024/1385"}]}
VOTE = {"vote_id": "MTG-PL-2024-04-24-DEC-169241", "sitting_date": "2024-04-24", "final": True,
        "title_en": "Combating violence against women and domestic violence ***I",
        "subject": "Provisional agreement", "outcome": "adopted", "votes_for": 522,
        "votes_against": 27, "votes_abstention": 72, "voters_for": None}


#: In Parliament until the end of November 2024, in the Commission since.
VIRKKUNEN = {
    "person_id": "124726", "name": "Henna Virkkunen", "is_member": True, "country": "FIN",
    "group_codes": ["PPE", "PPE"], "group_names": ["EPP then", "EPP"],
    "group_starts": ["2019-07-02", "2024-07-16"], "group_ends": ["2024-07-15", "2024-11-30"]}


#: Members since 2019, as the graph lists them: sitting, left, and a former member.
ZIJLSTRA = {
    "person_id": "103246", "name": "Auke Zijlstra", "is_member": True, "country": "NLD",
    "group": "PfE", "group_name": "Patriots for Europe Group", "party": "PVV",
    "party_name": "Partij voor de Vrijheid",
    "group_codes": ["NI", "ENF", "PfE"], "group_names": ["", "", "Patriots for Europe Group"],
    "group_starts": ["2015-09-01", "2015-09-08", "2024-07-16"],
    "group_ends": ["2015-09-07", "2019-07-01", ""],
    "mandate_terms": [8, 10], "mandate_starts": ["2015-09-01", "2024-07-16"],
    "mandate_ends": ["2019-07-01", ""]}
PEREZ = {
    "person_id": "1", "name": "Ana Pérez", "is_member": True, "country": "ESP",
    "group": "PfE", "group_name": "Patriots for Europe Group", "party": "VOX",
    "party_name": "VOX", "group_codes": ["ECR", "PfE"], "group_names": ["", ""],
    "group_starts": ["2024-07-16", "2025-03-01"], "group_ends": ["2025-02-28", ""],
    "mandate_terms": [10], "mandate_starts": ["2024-07-16"], "mandate_ends": [""]}
KELLER_TERMS = {**KELLER, "mandate_terms": [9, 10], "mandate_starts": ["2019-07-02", "2024-07-16"]}
GONE = {**VIRKKUNEN, "group": "PPE", "group_name": "EPP", "mandate_terms": [9, 10],
        "mandate_starts": ["2019-07-02", "2024-07-16"],
        "mandate_ends": ["2024-07-15", "2024-11-30"]}
MEMBERS = [ZIJLSTRA, PEREZ, KELLER_TERMS, GONE]
#: A roll call of 2025-01-15: Ana Pérez sat with ECR then, with PfE since; and a
#: voter the graph does not know.
SPLIT_VOTE = {**VOTE, "vote_id": "MTG-PL-2025-01-15-DEC-1", "sitting_date": "2025-01-15",
              "voters_for": ["22858", "1"], "voters_against": ["103246"],
              "voters_abstention": ["999"]}


class _Source:
    """The graph's answers; every list has one row more than a page of one."""

    def __init__(self):
        self.asked = []

    def politician(self, person_id):
        if person_id != "22858":
            return None
        return {"person": KELLER, "speeches": 103, "debates": 84}

    def speeches_of(self, person_id, limit, offset):
        self.asked.append((person_id, limit, offset))
        return [{"speech": SPEECH, "debate": DEBATE}, {"speech": SPEECH, "debate": None}][:limit]

    def debates_of(self, *_args):
        return [{"debate": DEBATE, "contributions": 2, "speeches": 73}]

    def votes_of(self, person_id, final, limit, offset):
        self.asked.append((person_id, final, limit, offset))
        return [{"vote": VOTE, "position": "for", "meant": None, "procedures": [VAW]}]

    def debates(self, _limit, _offset):
        return 2053, [{"debate": DEBATE, "speeches": 73, "speakers": 59, "procedures": [VAW, VAW]}]

    def debate(self, debate_id):
        if debate_id != DEBATE["debate_id"]:
            return None
        return {"debate": DEBATE, "speeches": 73, "speakers": 59, "procedures": [VAW],
                "votes": [{"vote": VOTE}], "spoke": [
                    {"speaker": KELLER, "spoke_for": "Renew"},
                    {"speaker": {"person_id": "1"}, "spoke_for": "PfE"},
                    {"speaker": KELLER, "spoke_for": None},
                    {"speaker": VIRKKUNEN, "spoke_for": None}]}

    def speeches_in(self, *_args):
        return [{"speech": SPEECH, "speaker": KELLER}]

    def members(self):
        return MEMBERS

    def activity(self, since):
        self.asked.append(("activity", since))
        return {"sittings": 101, "debates": 870, "last_sitting": "2026-12-17"}

    def final_votes(self, limit, offset):
        self.asked.append(("final_votes", limit, offset))
        return 2124, [{"vote": SPLIT_VOTE, "procedures": [VAW]}]


@pytest.fixture
def client():
    source = _Source()
    http = make_test_client(parliament_source=source)
    http.source = source
    yield http
    cleanup_dishka()


def test_a_politician_has_their_affiliation_and_its_history(client):
    body = client.get("/politicians/22858").json()
    person = body["politician"]
    assert (person["group"], person["party_name"], person["country"]) == (
        "Renew", "Renaissance", "FRA")
    assert person["in_office"] is True
    assert [p["code"] for p in person["parties"]] == ["Ren", "Agir"]
    assert person["parties"][0]["end_date"] is None
    assert person["groups"][0]["name"] is None
    assert body["counts"] == {"speeches": 103, "debates": 84,
                              "final_votes": {"for": 812, "against": 301, "abstention": 0}}


def test_a_former_member_has_the_role_they_came_back_with(client):
    client.source.politician = lambda _id: {
        "person": VIRKKUNEN, "speeches": 156, "debates": 125,
        "role_since": "Executive Vice-President of the Commission"}
    body = client.get("/politicians/124726").json()["politician"]
    assert body["role"] == "Executive Vice-President of the Commission"
    assert body["in_office"] is False


def test_a_commissioner_has_a_role_and_no_member_page():
    person = politician_view({"person_id": "101463", "name": "Johannes Hahn", "is_member": False,
                              "role": "Member of the Commission"}, "pt")
    assert person["role"] == "Member of the Commission"
    assert person["in_office"] is False
    assert person["source_url"] is None
    assert person["groups"] == []
    assert person["parties"] == []


@pytest.mark.parametrize("role, office", [
    # Roles as the reports of 2021 to 2026 print them.
    ("Member of the Commission", True),
    ("Executive Vice-President of the Commission", True),
    ("Vice—President of the Commission", True),
    ("President-in-Office of the Council", True),
    ("President, European Investment Bank", True),
    ("Former Minister of Foreign Affairs of Lithuania", True),
    ("King of the Belgians", True),
    ("European Ombudsman", True),
    ("Holocaust survivor", False),
    ("Young Slovak born in 2004", False),
    ("Spanish national football team player", False),
    ("Member of the Royal National Federation of Belgian War Volunteers", False),
    ("lawyer representing the family of Jina Mahsa Amini", False),
    ("daughter and representative of 2025 Sakharov laureate Andrzej Poczobut", False),
    (None, False),
])
def test_a_guest_of_the_parliament_holds_no_office(role, office):
    person = {"person_id": "1", "name": "X", "is_member": False, "role": role}
    assert politician_view(person, None)["public_office"] is office


def test_the_sitemap_lists_members_and_office_holders_and_no_guest():
    people = [{"person_id": "22858", "is_member": True, "role": None},
              {"person_id": "101463", "is_member": False, "role": "Member of the Commission"},
              {"person_id": "265039", "is_member": False, "role": "Holocaust survivor"}]

    class Graph(GraphParliamentSource):
        """The source itself, over the rows the query would return."""
        def _rows(self, query, **params):
            return [{"person": p} for p in people]

    http = make_test_client(parliament_source=Graph(None))
    try:
        answer = http.get("/sitemap-politicians.xml")
    finally:
        cleanup_dishka()
    assert answer.headers["content-type"].startswith("application/xml")
    assert [url.split("</loc>")[0] for url in answer.text.split("<loc>")[1:]] == [
        "https://dargle.eu/politician/22858", "https://dargle.eu/politician/101463"]


def test_unknown_and_malformed_ids(client):
    assert client.get("/politicians/999").status_code == 404
    assert client.get("/politicians/x' OR 1").status_code == 422
    assert client.get("/debates/MTG-PL-2026-01-01-PVCRE-ITM-1").status_code == 404
    assert client.get("/debates/nonsense").status_code == 422


def test_a_speech_keeps_the_original_beside_its_translation(client):
    body = client.get("/politicians/22858/speeches", params={"limit": 1, "lang": "pt"}).json()
    speech, = body["results"]
    assert body["has_more"] is True
    assert client.source.asked == [("22858", 2, 0)]
    assert (speech["language"], speech["text"]) == ("fr", "Monsieur le Président, …")
    assert speech["translation_origin"] == "machine"
    assert speech["debate"]["title"] == "Discurso de ódio político e mediático na Europa"
    assert speech["report_url"].endswith("/CRE-10-2026-11-26-ITM-005_PT.html")


def test_votes_are_on_whole_texts_unless_asked_otherwise(client):
    vote, = client.get("/politicians/22858/votes").json()["results"]
    assert (vote["position"], vote["outcome"], vote["votes_for"]) == ("for", "adopted", 522)
    assert vote["title"] == "Combating violence against women and domestic violence"
    assert vote["laws"][0]["celex"] == "32024L1385"
    assert "voters_for" not in vote
    client.get("/politicians/22858/votes", params={"final": "false"})
    assert [asked[1] for asked in client.source.asked] == [True, False]


def test_the_debates_list_and_one_debate(client):
    body = client.get("/debates", params={"lang": "en"}).json()
    row, = body["results"]
    assert body["total"] == 2053
    assert (row["speeches"], row["speakers"]) == (73, 59)
    assert len(row["laws"]) == 1   # one act, though two procedures name it
    one = client.get(f"/debates/{DEBATE['debate_id']}").json()
    assert one["groups"] == [{"group": "Renew", "speakers": 2}, {"group": "PfE", "speakers": 1},
                             {"group": None, "speakers": 1}]
    assert one["votes"][0]["subject"] == "Provisional agreement"
    said = client.get(f"/debates/{DEBATE['debate_id']}/speeches").json()
    speaker = said["results"][0]["speaker"]
    assert (speaker["group"], speaker["party"]) == ("Renew", "Ren")
    assert "group_codes" not in speaker


def test_a_speaker_is_shown_as_they_were_that_day():
    commissioner = speaker_view(VIRKKUNEN, {
        "sitting_date": "2026-11-26", "speaker_role": "Executive Vice-President of the Commission"})
    assert commissioner["group"] is None
    assert commissioner["group_name"] is None
    assert commissioner["role"] == "Executive Vice-President of the Commission"
    member = speaker_view(VIRKKUNEN, {"sitting_date": "2024-11-30", "speaker_role": "Rapporteur:"})
    assert (member["group"], member["group_name"], member["role"]) == ("PPE", "EPP", "Rapporteur")
    # The report says who they spoke for: it has the last word.
    other = speaker_view(VIRKKUNEN, {"sitting_date": "2024-11-30", "speaker_group": "NI",
                                     "speaker_role": "on behalf of the club NI"})
    assert (other["group"], other["group_name"], other["role"]) == ("NI", None, None)
    assert speaker_view(KELLER, {"sitting_date": "2023-05-09"})["party"] == "Agir"


def test_a_speaker_nobody_names_is_shown_as_the_report_prints_them():
    unnamed = speaker_view({"person_id": "229629"}, {
        "sitting_date": "2022-02-14", "speaker_role": "Petitions Committee"})
    assert unnamed["name"] == "Petitions Committee"


def test_a_minister_has_the_role_they_are_known_by():
    minister = {"person_id": "9", "name": "X", "is_member": False, "role": "Minister"}
    assert speaker_view(minister, {"sitting_date": "2026-11-26"})["role"] == "Minister"


def test_someone_in_no_group_that_day_is_counted_apart():
    spoke = [{"speaker": VIRKKUNEN, "spoke_for": None}]
    many = [*spoke * 2, {"speaker": KELLER, "spoke_for": "Renew"}]
    assert [g["group"] for g in groups_of(many, "2026-11-26")] == ["Renew", None]
    assert groups_of(spoke, "2024-11-30") == [{"group": "PPE", "speakers": 1}]
    assert groups_of(spoke, "2026-11-26") == [{"group": None, "speakers": 1}]


@pytest.mark.parametrize("title, shown", [
    ("12. Enlargement: the western Balkans (continuation of debate)",
     "Enlargement: the western Balkans"),
    ("6.8. Protection of the Union's financial interests (vote)",
     "Protection of the Union's financial interests"),
    ("3. Outcome of the Antalya UN climate summit (COP 31)",
     "Outcome of the Antalya UN climate summit (COP 31)"),
    ("5. Asylum procedure regulation (joint debate – Migration and Asylum package)",
     "Asylum procedure regulation (joint debate – Migration and Asylum package)"),
    ("2030 climate targets (debate)", "2030 climate targets"),
    ("18. Common rules promoting the repair of goods ***I (debate)",
     "Common rules promoting the repair of goods"),
])
def test_a_title_loses_its_number_and_kind_and_nothing_else(title, shown):
    assert title_of({"title_en": title}, None) == shown


def test_a_title_in_another_language_is_cut_where_the_english_is():
    node = {"title_en": "3. Climate summit (COP 31)", "title_de": "3. Klimagipfel (COP 31)"}
    assert title_of(node, "de") == "Klimagipfel (COP 31)"
    node = {"title_en": "7. Cost of living (debate)", "title_de": "7. Lebenshaltung (Aussprache)"}
    assert title_of(node, "de") == "Lebenshaltung"
    assert title_of(node, "fr") == "Cost of living"
    assert title_of({}, "fr") is None
    assert title_of(None, "fr") is None


def test_the_parliament_today_has_its_term_seats_and_activity(client):
    body = client.get("/parliament/overview").json()
    assert body["term"] == {"number": 10, "since": "2024-07-16"}
    seats = body["seats"]
    # Virkkunen left in November 2024: three seats, PfE's two first.
    assert seats["total"] == 3
    assert [(g["code"], g["seats"], g["countries"]) for g in seats["groups"]] == [
        ("PfE", 2, 2), ("Renew", 1, 1)]
    assert seats["groups"][0]["parties"][0]["seats"] == 1
    assert {c["country"] for c in seats["countries"]} == {"NLD", "ESP", "FRA"}
    assert body["activity"]["sittings"] == 101
    assert ("activity", "2024-07-16") in client.source.asked


def test_members_sitting_today_or_before(client):
    current = client.get("/parliament/members").json()
    assert current["total"] == 3
    assert [m["name"] for m in current["results"]] == ["Ana Pérez", "Auke Zijlstra",
                                                       "Fabienne Keller"]
    former = client.get("/parliament/members?status=former").json()["results"]
    assert [(m["name"], m["until"], m["terms"]) for m in former] == [
        ("Henna Virkkunen", "2024-11-30", [9, 10])]
    assert client.get("/parliament/members?status=all").json()["total"] == 4


def test_members_by_group_country_and_name_accents_aside(client):
    def names(query):
        return [m["name"] for m in client.get(f"/parliament/members?{query}").json()["results"]]
    assert names("group=PfE") == ["Ana Pérez", "Auke Zijlstra"]
    assert names("country=FRA") == ["Fabienne Keller"]
    assert names("q=perez") == ["Ana Pérez"]
    page = client.get("/parliament/members?limit=1&offset=1").json()
    assert page["total"] == 3
    assert [m["name"] for m in page["results"]] == ["Auke Zijlstra"]
    assert client.get("/parliament/members?country=France").status_code == 422


def test_a_vote_shows_how_each_group_voted_that_day(client):
    body = client.get("/parliament/votes?limit=5").json()
    assert body["total"] == 2124
    vote = body["results"][0]
    assert vote["outcome"] == "adopted"
    assert vote["laws"][0]["celex"] == "32024L1385"
    # Pérez voted with ECR, the group she sat in on 2025-01-15; a voter the
    # graph does not know is counted apart, last.
    assert vote["groups"] == [
        {"group": "ECR", "for": 1, "against": 0, "abstention": 0},
        {"group": "PfE", "for": 0, "against": 1, "abstention": 0},
        {"group": "Renew", "for": 1, "against": 0, "abstention": 0},
        {"group": None, "for": 0, "against": 0, "abstention": 1}]
    assert "voters_for" not in vote
    assert ("final_votes", 5, 0) in client.source.asked
