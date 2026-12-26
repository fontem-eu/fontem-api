"""load_eu_parliament: what is said and voted in plenary, from the
Parliament's records to events.

The fixture is cut from the API's answer for the sitting of 24 November 2026
(and one decision of 5 April 2022): whole records, with fewer languages and
three voters a side.
"""
# pylint: disable=redefined-outer-name
from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import gzip
import json
from pathlib import Path

import httpx
import pytest
from fontem_event_schemas import validate

from src.etl import load_eu_parliament as lp
from src.etl.parliament import records, tallies
from src.etl.parliament.source import Parliament, SourceError
from src.etl.parliament.state import Loaded

FIXTURE = Path(__file__).parent / "fixtures" / "parliament" / "sitting_2026_11_24.json"
DAY = dt.date(2026, 11, 24)
UTC = dt.timezone.utc

KELLER = {
    "identifier": "22858", "label": "Fabienne KELLER", "givenName": "Fabienne",
    "familyName": "Keller", "bday": "1959-10-20", "hasEmail": "mailto:someone@example.eu",
    "hasMembership": [
        {"organization": "org/7035",
         "membershipClassification": "def/ep-entities/EU_POLITICAL_GROUP",
         "memberDuring": {"startDate": "2024-07-16"}},
        {"organization": "org/6935",
         "membershipClassification": "def/ep-entities/NATIONAL_POLITICAL_GROUP",
         "memberDuring": {"startDate": "2024-07-16"}},
        {"organization": "org/5482",
         "membershipClassification": "def/ep-entities/NATIONAL_POLITICAL_GROUP",
         "memberDuring": {"startDate": "2019-07-02", "endDate": "2024-07-15"}},
        {"organization": "org/ep-10", "role": "def/ep-roles/MEMBER_PARLIAMENT",
         "represents": ["http://publications.europa.eu/resource/authority/country/FRA"],
         "memberDuring": {"startDate": "2024-07-16"}},
        {"organization": "org/ep-9", "role": "def/ep-roles/MEMBER_PARLIAMENT",
         "represents": ["http://publications.europa.eu/resource/authority/country/FRA"],
         "memberDuring": {"startDate": "2019-07-02", "endDate": "2024-07-15"}},
    ],
}
RENEW = {"identifier": "7035", "label": "Renew", "prefLabel": {"en": "Renew Europe Group"}}
BODIES = [RENEW, {"identifier": "6935", "label": "Ren", "prefLabel": {"fr": "Renaissance"}},
          {"identifier": "5482", "label": "Agir",
           "prefLabel": {"fr": "Agir - La Droite constructive"}}]


@pytest.fixture
def raw():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture
def sitting(raw):
    return records.parse_sitting(raw["sitting"], {})


def _speech(sitting, number):
    return next(s for s in sitting.speeches if s["speech_id"].endswith(number))


# ── Records ───────────────────────────────────────────────────────────


def test_every_record_is_a_valid_event(sitting):
    assert (len(sitting.debates), len(sitting.speeches), len(sitting.votes)) == (3, 4, 1)
    for event, payloads in (("UpsertDebate", sitting.debates), ("UpsertSpeech", sitting.speeches),
                            ("UpsertParliamentVote", sitting.votes)):
        for payload in payloads:
            validate(event, 1, payload)


def test_a_speech_keeps_its_own_language_beside_the_translation(sitting):
    speech = _speech(sitting, "2017106165908")
    assert speech["language"] == "fr"
    assert speech["text"].startswith("Madame la Présidente, Monsieur le Commissaire")
    assert speech["text_en"].startswith("Madam President, Commissioner, ladies and gentlemen")
    assert speech["text_en_origin"] == "machine"
    assert (speech["speaker_name"], speech["speaker_group"]) == ("Laurence Farreng", "Renew")
    assert speech["speaker_role"] == "on behalf of the Group Renew"
    assert "Farreng" not in speech["text"]
    assert "<" not in speech["text"]


def test_a_speech_made_in_english_has_no_translation(sitting):
    speech = _speech(sitting, "2017106130019")
    assert speech["language"] == "en"
    assert "text_en" not in speech


def test_a_blue_card_question_and_a_written_statement_are_told_apart(sitting):
    question = _speech(sitting, "2017106054291")
    assert (question["kind"], question["speaker_role"]) == ("speech", "blue card question")
    assert _speech(sitting, "2017107613782")["kind"] == "written_statement"


def test_the_reports_own_remarks_are_not_speech(sitting):
    assert sitting.skipped["PROCEEDING_ACTIVITY"] == 1
    assert not [s for s in sitting.speeches if "vote closed" in s["text"].lower()]


def test_a_translation_never_stands_in_for_a_missing_original(raw):
    """Without the Estonian text there is nothing to quote: the statement is
    counted as left out, not loaded as if made in another language."""
    work = raw["sitting"]["speeches"][3]["recorded_in_a_realization_of"][0]
    del work["api:xmlFragment"]["et"]
    sitting = records.parse_sitting(raw["sitting"], {})
    assert sitting.skipped["original not among the texts"] == 1
    assert len(sitting.speeches) == 3


def test_an_older_untagged_translation_is_not_called_a_machines(raw):
    work = raw["sitting"]["speeches"][0]["recorded_in_a_realization_of"][0]
    work["api:xmlFragment"]["en"] = work["api:xmlFragment"]["en"].replace(
        ' xml:lang="fr-t-en-mtec"', "")
    speech = _speech(records.parse_sitting(raw["sitting"], {}), "2017106165908")
    assert speech["text_en_origin"] == "unstated"


def test_a_roll_call_names_its_voters_and_its_procedure(sitting):
    vote, = sitting.votes
    assert (vote["votes_for"], vote["votes_against"], vote["votes_abstention"]) == (463, 193, 10)
    assert vote["voters_for"] == ["197672", "256870", "257065"]
    assert vote["corrected_to_against"] == ["197552"]
    assert vote["procedure_ids"] == ["2026-2074"]
    assert vote["titles"]["en"].startswith("Multiannual plan for the fisheries")


def test_a_lapsed_roll_call_is_not_a_vote(sitting):
    assert sitting.skipped["roll call without a count"] == 1


def test_an_older_vote_finds_its_procedure_by_the_document_it_cites(raw):
    raw["sitting"]["decisions"] = [raw["older_decision"]]
    documents = records.documents_by_procedure([
        {"process_id": "2021-0202", "created_a_realization_of": ["eli/dl/doc/A-9-2022-0045"]}])
    vote, = records.parse_sitting(raw["sitting"], documents).votes
    assert vote["procedure_ids"] == ["2021-0202"]


def test_a_blended_agenda_puts_each_speech_under_its_own_debate(raw):
    """28 April 2026: two numberings a step apart, so the next item lists the
    speech too and both items have two start times."""
    activities = raw["sitting"]["activities"]
    sport = next(a for a in activities if a["activity_id"].endswith("ITM-16"))
    times = ["2026-11-24T18:00:00+01:00", "2026-11-24T19:00:00+01:00"]
    sport["activity_start_date"] = times
    following = {**sport, "activity_id": "MTG-PL-2026-11-24-PVCRE-ITM-17",
                 "recorded_in_a_realization_of": ["eli/dl/doc/CRE-10-2026-11-24-ITM-017"]}
    for order in ([sport, following], [following, sport]):
        raw["sitting"]["activities"] = [a for a in activities if a is not sport] + order
        sitting = records.parse_sitting(raw["sitting"], {})
        assert _speech(sitting, "2017106165908")["debate_id"].endswith("ITM-16")
        debate = next(d for d in sitting.debates if d["debate_id"].endswith("ITM-16"))
        validate("UpsertDebate", 1, debate)
        assert "start_time" not in debate
        assert debate["end_time"]


def test_a_speech_two_items_claim_and_no_section_settles_has_no_debate(raw):
    activities = raw["sitting"]["activities"]
    sport = next(a for a in activities if a["activity_id"].endswith("ITM-16"))
    sport["recorded_in_a_realization_of"] = []
    activities.append({**sport, "activity_id": "MTG-PL-2026-11-24-PVCRE-ITM-17"})
    sitting = records.parse_sitting(raw["sitting"], {})
    assert "debate_id" not in _speech(sitting, "2017106165908")


def test_the_chair_running_the_sitting_is_not_a_speech_like_the_others(raw):
    chaired = _speech(records.parse_sitting(raw["sitting"], {}), "2017106130019")
    assert (chaired["speaker_name"], chaired["kind"]) == ("President", "chair")
    work = raw["sitting"]["speeches"][1]["recorded_in_a_realization_of"][0]["api:xmlFragment"]
    work["en"] = work["en"].replace(">President<", ">Presidenti Maria<")
    assert _speech(records.parse_sitting(raw["sitting"], {}), "2017106130019")["kind"] == "speech"


def _roll_call(number, at, subject=None, title=None):
    out = {"activity_id": f"MTG-PL-2026-11-24-DEC-{number}", "activity_date": "2026-11-24",
           "activity_start_date": f"2026-11-24T{at}+01:00", "decision_method": "x/VOTE_ROLLCALL",
           "decision_outcome": "x/ADOPTED", "number_of_votes_favor": 0}
    if subject:
        out.update(referenceText={"en": subject}, inverse_consists_of=["eli/dl/event/ITEM-1"])
    return {**out, **({"activity_label": {"en": title}} if title else {})}


def _finals(raw, *decisions):
    raw["sitting"]["decisions"] = list(decisions)
    raw["sitting"]["votes"] = [{"activity_id": "ITEM-1"}]
    votes = records.parse_sitting(raw["sitting"], {}).votes
    return [v["vote_id"].rsplit("-", 1)[1] for v in votes if v.get("final")]


def test_the_final_vote_of_an_item_is_the_one_on_the_whole_text(raw):
    whole = _roll_call(2, "12:10:00", "Motion for a resolution (as a whole)")
    assert _finals(raw, whole, _roll_call(1, "12:05:00", "Recital F")) == ["2"]


def test_an_item_that_ends_on_a_part_has_no_final_vote(raw):
    assert _finals(raw, _roll_call(1, "12:05:00", "§ 3"),
                   _roll_call(2, "12:10:00", "Request for referral back (Rule 60(4))")) == []


@pytest.mark.parametrize("title, final", [
    ("A9-0045/2022 - Cyrus Engerer - Commission Proposal", True),
    ("Energy - A9-0269/2021 - Z. Krasnodębski - Provisional Agreement - Am 256", True),
    ("A9-0062/2022 - Nicolae Ştefănuță - Motion for resolution (text as a whole)", True),
    ("A9-0062/2022 - Nicolae Ştefănuță - § 8 - Am 21", False),
    ("A9-0259/2021 - Andrius Kubilius - Recital AP - Am 7", False),
])
def test_until_2023_the_label_says_whether_a_vote_was_final(raw, title, final):
    assert bool(_finals(raw, _roll_call(1, "12:00:00", title=title))) is final


def test_a_number_two_procedures_share_names_both():
    """2025/0803 as the API has it: its lists are in no common order."""
    payload = records.parse_procedure({
        "process_id": "2025-0803", "label": ["2025/0803(CNS)", "2025/0803(NLE)"],
        "process_type": ["def/ep-procedure-types/NLE", "def/ep-procedure-types/CNS"],
        "process_title": {"en": ["Appointment of the European Chief Prosecutor",
                                 "Collection of statistical information by the ECB"]},
        "current_stage": "http://publications.europa.eu/resource/authority/procedure-phase/RDG1",
    }, None)
    validate("UpsertLegislativeProcedure", 1, payload)
    assert payload["label"] == "2025/0803(CNS) / 2025/0803(NLE)"
    assert payload["procedure_type"] == "CNS / NLE"
    assert payload["stage"] == "RDG1"
    assert "Chief Prosecutor" in payload["titles"]["en"]
    assert "ECB" in payload["titles"]["en"]


def test_titles_are_text_not_markup(raw):
    """'Request by the S&amp;D Group', Monday's agenda of 19 October 2026."""
    raw["sitting"]["votes"][0]["activity_label"]["en"] = "Request by the S&amp;D Group"
    vote, = records.parse_sitting(raw["sitting"], {}).votes
    assert vote["titles"]["en"] == "Request by the S&D Group"


def test_a_vote_without_a_procedure_takes_its_agenda_points(raw):
    """The methane regulation, 26 November 2026: the vote results name no
    procedure, the agenda item they carried out does."""
    point = "eli/dl/event/MTG-PL-2026-11-24-OJ-ITM-V-106"
    vote = raw["sitting"]["votes"][0]
    vote["inverse_consists_of"] = ["eli/dl/event/MTG-PL-2026-11-24"]
    vote["executed"] = [point]
    raw["sitting"]["activities"].append({
        "activity_id": "MTG-PL-2026-11-24-PVCRE-ITM-6-3", "activity_date": "2026-11-24",
        "executed": [point], "inverse_consists_of": ["eli/dl/proc/2026-0325"]})
    parsed, = records.parse_sitting(raw["sitting"], {}).votes
    assert parsed["procedure_ids"] == ["2026-0325"]


def test_a_document_two_procedures_share_decides_nothing():
    shared = [{"process_id": p, "created_a_realization_of": ["eli/dl/doc/A-9-2022-0045"]}
              for p in ("2021-0202", "2021-0203")]
    assert records.documents_by_procedure(shared) == {}


def test_a_member_is_their_office_and_no_private_detail():
    politician = records.parse_member(KELLER, {b["identifier"]: b for b in BODIES})
    validate("UpsertPolitician", 1, politician)
    assert politician["name"] == "Fabienne Keller"
    assert politician["country"] == "FRA"
    assert [m["term"] for m in politician["mandates"]] == [9, 10]
    assert politician["groups"] == [
        {"code": "Renew", "name": "Renew Europe Group", "start_date": "2024-07-16"}]
    assert [p["name"] for p in politician["national_parties"]] == [
        "Agir - La Droite constructive", "Renaissance"]
    assert "1959" not in json.dumps(politician)
    assert "example.eu" not in json.dumps(politician)


# ── Source ────────────────────────────────────────────────────────────


def _parliament(answer) -> Parliament:
    """A client whose every request gets `answer(url, params)`."""
    def get(url, *, params=None, timeout, follow_redirects):
        assert timeout
        assert follow_redirects
        response = answer(url, params or {})
        response.request = httpx.Request("GET", url)
        return response
    return Parliament(get=get, min_interval_s=0)


def test_a_list_shorter_than_its_total_is_refused():
    """Paging lost 7% of a sitting's speeches without any error."""
    source = _parliament(lambda *_: httpx.Response(
        200, json={"data": [{"id": "a"}, {"id": "a"}], "meta": {"total": 2}}))
    with pytest.raises(SourceError, match="1 records, 2 announced"):
        source.sitting(DAY)


def _listing(served: int, listed: int):
    """/speeches listing more records than it serves, as on 16 September 2026."""
    def answer(url, _params):
        if "/speeches" not in url:
            return httpx.Response(204)
        return httpx.Response(200, json={
            "data": [{"id": f"eli/dl/event/S-{n}"} for n in range(served)],
            "searchResults": {"hits": [{"id": f"eli/dl/event/S-{n}"} for n in range(listed)]},
            "meta": {"total": listed}})
    return _parliament(answer)


def test_speeches_the_source_cannot_serve_are_named_and_the_rest_loaded():
    raw = _listing(served=432, listed=434).sitting(DAY)
    assert len(raw["speeches"]) == 432
    assert raw["broken"] == ["S-432", "S-433"]


def test_a_sitting_missing_much_is_still_refused():
    source = _listing(served=400, listed=434)
    with pytest.raises(SourceError, match="400 records, 434 announced"):
        source.sitting(DAY)


def test_a_sitting_with_unserved_speeches_is_tried_again_after_a_week():
    at = dt.datetime(2026, 12, 1, tzinfo=UTC)
    loaded = {DAY: Loaded(DAY, at, "x", broken=2)}
    assert not lp.due([DAY], loaded, {}, now=at + dt.timedelta(days=6))
    assert lp.due([DAY], loaded, {}, now=at + dt.timedelta(days=8)) == [DAY]


def test_a_sitting_is_asked_for_whole_with_its_text():
    asked = []
    def answer(url, params):
        asked.append((url.rsplit("/v2/", 1)[1], params))
        return httpx.Response(204)
    assert _parliament(answer).sitting(DAY) == {
        "speeches": [], "broken": [], "activities": [], "decisions": [], "votes": []}
    path, params = asked[0]
    assert path == "speeches"
    assert "offset" not in params
    assert params["include-output"] == "xml_fragment"
    assert params["limit"] == 1000
    assert params["sitting-date"] == params["sitting-date-end"] == "2026-11-24"


def test_ids_are_asked_for_in_addresses_the_api_accepts():
    """Over about 1 KB it answers 403."""
    asked = []
    def answer(url, _params):
        asked.append(url)
        return httpx.Response(200, json={"data": [
            {"id": f"eli/dl/proc/{i}", "process_id": i, "label": i}
            for i in url.rsplit("/", 1)[1].split(",")]})
    ids = [f"2024-{n:04d}" for n in range(45)]
    assert [p["process_id"] for p in _parliament(answer).procedures(ids)] == ids
    assert len(asked) == 3
    assert max(map(len, asked)) < 900


def test_a_procedure_the_api_has_as_an_id_alone_still_loads():
    """2021-0211, the emissions trading reform, kept eight sittings out."""
    source = _parliament(lambda *_: httpx.Response(
        200, json={"data": [{"id": "eli/dl/proc/2021-0211", "type": "Process"}]}))
    procedure, = source.procedures(["2021-0211"])
    payload = records.parse_procedure(procedure, ["32023L0959"])
    validate("UpsertLegislativeProcedure", 1, payload)
    assert payload == {"process_id": "2021-0211", "label": "2021/0211",
                       "act_celexes": ["32023L0959"]}


def test_the_feeds_say_which_reports_are_out_and_which_were_revised():
    rss = ("<rss><channel><item><link>https://www.europarl.europa.eu/doceo/document/"
           "CRE-10-2026-11-26_EN.html</link><pubDate>Fri, 27 Nov 2026 11:13:47 GMT</pubDate>"
           "</item></channel></rss>")
    atom = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://data.europarl.europa.eu/'
            "eli/dl/doc/CRE-10-2026-11-24</id><updated>2026-12-08T21:24:44.241Z</updated></entry>"
            "<entry><id>https://data.europarl.europa.eu/eli/dl/doc/PV-10-2026-11-24</id>"
            "<updated>2026-12-09T00:00:00Z</updated></entry></feed>")
    source = _parliament(lambda url, _: httpx.Response(200, text=rss if "/rss/" in url else atom))
    assert source.published_reports() == {
        dt.date(2026, 11, 26): dt.datetime(2026, 11, 27, 11, 13, 47, tzinfo=UTC)}
    assert source.revised_reports() == {
        DAY: dt.datetime(2026, 12, 8, 21, 24, 44, 241000, tzinfo=UTC)}


def test_the_law_a_procedure_produced_comes_from_cellar_by_number():
    def answer(_url, params):
        assert "<http://publications.europa.eu/resource/procedure/2022_66>" in params["query"]
        # The act names its dossier until September 2025, the dossier its act since.
        assert "cdm:resource_legal_produced_by_dossier" in params["query"]
        assert "cdm:dossier_produces_resource_legal" in params["query"]
        return httpx.Response(200, json={"results": {"bindings": [{
            "procedure": {"value": "http://publications.europa.eu/resource/procedure/2022_66"},
            "celex": {"value": "32024L1385"}}]}})
    assert _parliament(answer).acts(["2022-0066", "2023-0212"]) == {"2022-0066": ["32024L1385"]}


# ── Loading ───────────────────────────────────────────────────────────


def test_due_is_what_is_missing_or_revised_since():
    at = dt.datetime(2026, 11, 28, tzinfo=UTC)
    days = [dt.date(2021, 6, 23), dt.date(2026, 11, 23), DAY, dt.date(2026, 11, 25),
            dt.date(2026, 12, 14)]
    loaded = {d: Loaded(d, at, "x") for d in (DAY, dt.date(2026, 11, 25))}
    revised = {DAY: at + dt.timedelta(days=10), dt.date(2026, 11, 25): at - dt.timedelta(days=1)}
    assert lp.due(days, loaded, revised, now=dt.datetime(2026, 11, 30, tzinfo=UTC)) == [
        dt.date(2026, 11, 23), DAY]


class _Source:
    """The source as the loader uses it, over the fixture."""

    def __init__(self, raw):
        self.raw = raw

    def sitting(self, _day):
        return copy.deepcopy(self.raw)

    def member_ids(self, _term):
        return {"22858"}

    def members(self, ids):
        return [{**KELLER, "identifier": i} for i in sorted(ids)]

    def bodies(self, ids):
        return [b for b in BODIES if b["identifier"] in ids]

    def procedures(self, ids):
        return [{"process_id": i, "label": f"{i[:4]}/{i[5:]}(INI)",
                 "process_type": "def/ep-procedure-types/INI"} for i in sorted(ids)]

    def acts(self, _ids):
        return {}


class _Log:
    """Captures what is emitted, batch by batch."""

    def __init__(self):
        self.batches = []

    @contextlib.contextmanager
    def batch(self, _batch_id, producer, *, chunk):
        assert producer == "load_eu_parliament"
        assert chunk > 1
        self.batches.append([])
        yield self

    def upsert(self, event, *, iri, domain, payload):
        assert domain == "parliament"
        validate(event, 1, payload)
        self.batches[-1].append((event, iri))


def test_a_sitting_is_one_batch_with_people_before_their_speeches(raw, tmp_path):
    log = _Log()
    lp.Loader(_Source(raw["sitting"]), None, log, str(tmp_path)).sitting(DAY)
    assert len(log.batches) == 1
    batch = log.batches[0]
    events = [event for event, _ in batch]
    assert events == sorted(events, key=[
        "UpsertPolitician", "UpsertLegislativeProcedure", "UpsertDebate", "UpsertSpeech",
        "UpsertParliamentVote"].index)
    assert events.count("UpsertSpeech") == 4
    assert ("UpsertSpeech", "http://data.fontem.eu/id/Speech/"
            "MTG-PL-2026-11-24-OTH-2017106165908") in batch


def test_the_artifact_keeps_every_language_the_events_leave_out(raw, tmp_path):
    lp.Loader(_Source(raw["sitting"]), None, None, str(tmp_path)).sitting(DAY)
    path, = tmp_path.glob("sittings/2026-11-24/*.json.gz")
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        assert json.load(fh) == raw["sitting"]
    assert path.with_name(path.name.replace(".json.gz", ".manifest.json")).exists()


def test_a_report_reissued_with_the_same_words_emits_nothing(raw, tmp_path):
    same = lp.content_hash(records.parse_sitting(raw["sitting"], {}))
    log = _Log()
    loader = lp.Loader(_Source(raw["sitting"]), None, log, str(tmp_path))
    loader.sitting(DAY, known_hash=same)
    assert not log.batches
    assert not list(tmp_path.iterdir())
    assert loader.totals["unchanged"] == 1
    loader.sitting(DAY, known_hash="what it said before")
    assert len(log.batches) == 1


def test_a_sitting_without_text_yet_is_left_for_the_next_run(raw, tmp_path):
    log = _Log()
    loader = lp.Loader(_Source({**raw["sitting"], "speeches": []}), None, log, str(tmp_path))
    loader.sitting(DAY)
    assert not log.batches
    assert loader.totals["waiting"] == 1


class _Sittings(_Source):
    """Two sittings; in the first, a vote count is not a number."""
    BAD, GOOD = dt.date(2026, 3, 10), DAY

    def sittings(self, _year):
        return [self.BAD, self.GOOD]

    def revised_reports(self):
        return {}

    def sitting(self, day):
        raw = super().sitting(day)
        if day == self.BAD:
            raw["decisions"][0]["number_of_votes_favor"] = ["463", "464"]
        return raw


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_sitting_that_fails_neither_stops_the_rest_nor_passes(raw, tmp_path, dry_run):
    """10 March 2026 stopped the archive load for every sitting after it."""
    source, log = _Sittings(raw["sitting"]), _Log()
    loader = lp.Loader(source, None, None if dry_run else log, None if dry_run else str(tmp_path))
    args = argparse.Namespace(start=dt.date(2026, 1, 1), end=dt.date(2026, 11, 30),
                              refresh_procedures=False, replay=False)
    assert lp.run(args, loader, source, None) == 1
    assert loader.totals["loaded"] == 1
    if not dry_run:
        assert len(log.batches) == 1   # nothing half-written for the failed one
        assert [p.name for p in tmp_path.glob("sittings/*")] == [str(_Sittings.GOOD)]


def test_a_commissioner_is_loaded_from_what_the_report_prints():
    printed = {"name": "Johannes Hahn", "role": "Member of the Commission", "group": ""}
    payload = records.other_speaker("101463", printed)
    validate("UpsertPolitician", 1, payload)
    assert payload["is_member"] is False
    assert payload["role"] == "Member of the Commission"


# ── Schedule ──────────────────────────────────────────────────────────


def test_both_jobs_are_scheduled_watched_and_credited():
    from src.data_quality.assertions.catalog import (  # pylint: disable=import-outside-toplevel
        SOURCE_CADENCE_HOURS)
    root = Path(__file__).parent.parent
    chart = (root / "deployment-etl/templates/cronjob-eu-parliament.yaml").read_text("utf-8")
    catalogue = (root / "src/catalogue/sources.yaml").read_text("utf-8")
    for job in ("etl-eu-parliament", "etl-eu-parliament-procedures"):
        assert f'"name" "{job}"' in chart
        assert job in catalogue
        assert job in SOURCE_CADENCE_HOURS


# ── Replays and tallies ───────────────────────────────────────────────


def test_a_replay_emits_from_the_artifact_and_keeps_no_other(raw, tmp_path):
    lp.Loader(_Source(raw["sitting"]), None, None, str(tmp_path)).sitting(DAY)
    path, = tmp_path.glob("sittings/2026-11-24/*.json.gz")
    before, log = sorted(tmp_path.rglob("*")), _Log()
    source = _Source(None)   # the sitting must not be asked for again
    lp.Loader(source, None, log, str(tmp_path)).replay(DAY, str(path))
    assert len(log.batches) == 1
    assert sorted(tmp_path.rglob("*")) == before


def test_tallies_count_each_side_and_zero_the_rest():
    written = []

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def run(self, query, rows=None):
            if rows is not None:
                written.extend(rows)
                return type("R", (), {"consume": lambda self: None})()
            if "voters_for" in query:
                return [{"for": ["1", "2"], "against": ["3"], "abstention": None},
                        {"for": ["1"], "against": ["2"], "abstention": ["3"]}]
            return [{"person_id": p} for p in ("1", "2", "3", "101463")]

    driver = type("D", (), {"session": lambda self, **_: _Session()})()
    assert tallies.write(driver) == 4
    assert written == [
        {"person_id": "1", "for": 2, "against": 0, "abstention": 0},
        {"person_id": "2", "for": 1, "against": 1, "abstention": 0},
        {"person_id": "3", "for": 0, "against": 1, "abstention": 1},
        {"person_id": "101463", "for": 0, "against": 0, "abstention": 0}]
