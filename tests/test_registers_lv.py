"""Latvia's register ETL (src/etl/registers/lv.py, Zucman Z2): the Register of
Enterprises via OpenSanctions, whole -- companies, the people it names and
the links between them -- cached so a monthly run emits only what changed."""
import json

import pytest

from src.etl import gmr_id
from src.etl.load_ftm import edge_iri
from src.etl.registers import lv
from src.etl.registers.common import MemoryState

DS = "lv_business_register"

MARTINS = {"id": "lv-00003dc2", "schema": "Person",
           "first_seen": "2023-08-26T11:04:49", "last_seen": "2026-11-14T18:06:04",
           "properties": {"name": ["Mārtiņš Balodis"], "firstName": ["Mārtiņš"],
                          "lastName": ["Balodis"], "nationality": ["lv"], "country": ["lv"],
                          "idNumber": ["270389-*****"]}}
JELENA = {"id": "lv-000085c1", "schema": "Person",
          "properties": {"name": ["Tatarčuka Jeļena"], "idNumber": ["040465-*****"]}}
SIA = {"id": "oc-companies-lv-41202015799", "schema": "Company",
       "properties": {"name": ["SIA \"Rīgas Koki\""], "registrationNumber": ["41202015799"],
                      "jurisdiction": ["lv"],
                      "legalForm": ["Sabiedrība ar ierobežotu atbildību"]}}
PARENT = {"id": "oc-companies-lv-40003272411", "schema": "Company",
          "properties": {"name": ["AS \"Koku Grupa\""], "registrationNumber": ["40003272411"],
                         "jurisdiction": ["lv"], "legalForm": ["Akciju sabiedrība"]}}
TRADER = {"id": "oc-companies-lv-12345678901", "schema": "Company",
          "properties": {"name": ["IK \"Kalējs\""], "registrationNumber": ["12345678901"],
                         "jurisdiction": ["lv"], "legalForm": ["Individuālais komersants"]}}
FOREIGN = {"id": "lv-company-0g-holding-sa", "schema": "LegalEntity",
           "properties": {"name": ["0g Holding SA"]}}
BOARD = {"id": "lv-directorship-lv-000085c1-oc-companies-lv-41202015799",
         "schema": "Directorship",
         "properties": {"organization": [SIA["id"]], "director": [JELENA["id"]],
                        "startDate": ["2016-01-21"], "role": ["BOARD_MEMBER", "EXECUTIVE_BOARD"]}}
STAKE = {"id": "lv-ownership-martins-sia", "schema": "Ownership",
         "properties": {"owner": [MARTINS["id"]], "asset": [SIA["id"]],
                        "sharesCount": ["600"], "sharesValue": ["600"],
                        "sharesCurrency": ["EUR"], "startDate": ["2019-05-02"]}}
GROUP = {"id": "lv-ownership-parent-sia", "schema": "Ownership",
         "properties": {"owner": [PARENT["id"]], "asset": [SIA["id"]], "sharesCount": ["400"]}}
ABROAD = {"id": "lv-ownership-foreign-parent", "schema": "Ownership",
          "properties": {"owner": [FOREIGN["id"]], "asset": [PARENT["id"]]}}

RECORDS = [MARTINS, JELENA, SIA, PARENT, TRADER, FOREIGN, BOARD, STAKE, GROUP, ABROAD]


# ── mapping ─────────────────────────────────────────────────────────────


def test_a_person_carries_what_the_register_publishes():
    p = lv.person_payload(MARTINS)
    assert p == {
        "gmr_id": gmr_id.from_ftm(DS, MARTINS["id"]), "name": "Mārtiņš Balodis",
        "first_name": "Mārtiņš", "last_name": "Balodis", "nationality": "LVA",
        "country": "LVA", "id_number": "270389-*****", "source_dataset": DS,
        "ftm_id": MARTINS["id"],
    }


def test_a_person_without_a_name_is_named_by_its_parts():
    rec = {"id": "lv-x", "schema": "Person",
           "properties": {"firstName": ["Anna"], "lastName": ["Ozola"]}}
    assert lv.person_payload(rec)["name"] == "Anna Ozola"


def test_a_sole_trader_is_a_company_the_register_marks_so():
    kind, sole = lv.classify(TRADER)
    assert (kind, sole) == (lv.ORG, True)
    assert lv.classify(SIA) == (lv.ORG, False)
    assert lv.classify(MARTINS) == (lv.PERSON, False)
    assert lv.classify(FOREIGN) == (lv.ORG, False)
    assert lv.classify(BOARD) == (lv.LINK, False)


def test_a_company_keeps_the_id_z1s_loader_gave_it():
    """22.5k Latvian companies are in prod from load_ftm: same rule, same ids."""
    gid, tier = lv.mint_company(SIA)
    assert gid == gmr_id.from_national_id("LVA", "41202015799")
    assert tier == "new_national_id"


def test_a_person_directs_a_company():
    ids = {JELENA["id"]: "p-jelena", SIA["id"]: "c-sia"}
    kinds = {JELENA["id"]: lv.PERSON, SIA["id"]: lv.ORG}
    [link] = lv.links(BOARD, ids, kinds)
    assert link.iri == edge_iri("p-jelena", "directs", "c-sia")
    assert link.payload["src_iri"].endswith("/Person/p-jelena")
    assert link.payload["dst_iri"].endswith("/Company/c-sia")
    assert link.payload["predicate"] == "directs"
    props = link.payload["properties"]
    assert props["role"] == "BOARD_MEMBER; EXECUTIVE_BOARD"
    assert props["current"] is True
    assert props["source_dataset"] == DS
    assert link.payload["valid_from"] == "2016-01-21"


def test_a_person_owns_shares():
    ids = {MARTINS["id"]: "p-m", SIA["id"]: "c-sia"}
    kinds = {MARTINS["id"]: lv.PERSON, SIA["id"]: lv.ORG}
    [link] = lv.links(STAKE, ids, kinds)
    assert link.payload["predicate"] == "owns"
    assert link.payload["properties"]["shares_count"] == 600.0
    assert link.payload["properties"]["shares_currency"] == "EUR"


def test_a_company_link_keeps_load_ftms_iri():
    ids = {PARENT["id"]: "c-parent", SIA["id"]: "c-sia"}
    kinds = {PARENT["id"]: lv.ORG, SIA["id"]: lv.ORG}
    [link] = lv.links(GROUP, ids, kinds)
    assert link.iri == edge_iri("c-parent", "owns", "c-sia")
    assert link.payload["src_iri"].endswith("/Company/c-parent")


def test_a_link_to_something_not_loaded_is_skipped():
    assert lv.links(BOARD, {SIA["id"]: "c-sia"}, {SIA["id"]: lv.ORG}) == []


# ── a run ───────────────────────────────────────────────────────────────


class Resolver:
    """/resolve stand-in: knows one company already (the parent)."""

    def __init__(self):
        self.asked = []

    def __call__(self, org):
        self.asked.append(org["id"])
        return ("existing-parent", "registered_as") if org["id"] == PARENT["id"] else None


@pytest.fixture(name="export")
def _export(tmp_path):
    def write(records):
        path = tmp_path / "entities.ftm.json"
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records))
        return path
    return write


def _run(path, state, resolver, **kw):
    events = []
    summary = lv.load(path, "v1", state=state, resolve=resolver,
                      emit=lambda et, iri, payload: events.append((et, iri, payload)), **kw)
    return summary, events


def test_the_first_run_emits_everything_it_minted(export):
    summary, events = _run(export(RECORDS), MemoryState(), Resolver())
    kinds = [e[0] for e in events]
    # SIA, the sole trader and the foreign parent are new; PARENT was found.
    assert kinds.count("UpsertCompany") == 3
    assert kinds.count("UpsertPerson") == 2
    assert kinds.count("UpsertRelationship") == 4
    trader = next(p for et, _, p in events
                  if et == "UpsertCompany" and p.get("registered_as") == "12345678901")
    assert trader["entity_kind"] == "SOLE_PROPRIETOR"
    group = next(p for et, _, p in events
                 if et == "UpsertRelationship" and "/Company/existing-parent" in p["src_iri"])
    assert group["predicate"] == "owns"
    assert summary["companies_new"] == 3
    assert summary["companies_matched"] == 1


def test_a_second_run_of_the_same_export_emits_nothing(export):
    state = MemoryState()
    _run(export(RECORDS), state, Resolver())
    resolver = Resolver()
    summary, events = _run(export(RECORDS), state, resolver, force=True)
    assert not events
    assert not resolver.asked
    assert summary["unchanged"] > 0


def test_only_what_changed_is_emitted_again(export):
    state = MemoryState()
    _run(export(RECORDS), state, Resolver())
    renamed = {**JELENA, "properties": {**JELENA["properties"], "name": ["Tatarčuka-Ozola Jeļena"]}}
    resolver = Resolver()
    _, events = _run(export([renamed if r is JELENA else r for r in RECORDS]), state, resolver,
                     force=True)
    assert [(e[0], e[2]["name"]) for e in events] == [("UpsertPerson", "Tatarčuka-Ozola Jeļena")]
    assert events[0][2]["gmr_id"] == gmr_id.from_ftm(DS, JELENA["id"])
    assert not resolver.asked


def test_a_loaded_version_is_not_read_again(export):
    state = MemoryState()
    _run(export(RECORDS), state, Resolver())
    summary, events = _run(export(RECORDS), state, Resolver())
    assert summary == {"version": "v1", "unchanged_version": True}
    assert not events


def test_a_slice_keeps_whole_links(export):
    """Shared takes a slice (owner: minimal representative data): the first
    companies with links, and every record those links touch."""
    _, events = _run(export(RECORDS), MemoryState(), Resolver(), slice_companies=1)
    rels = [p for et, _, p in events if et == "UpsertRelationship"]
    ends = ({p["src_iri"].rsplit("/", 1)[1] for p in rels}
            | {p["dst_iri"].rsplit("/", 1)[1] for p in rels})
    nodes = {p["gmr_id"] for et, _, p in events if et in ("UpsertCompany", "UpsertPerson")}
    assert rels
    assert ends <= nodes | {"existing-parent"}
    assert len(rels) < 4


# ── commits before the cache remembers ─────────────────────────────────


class _Recording(MemoryState):
    """A state that notes when it remembers, next to the run's checkpoints."""

    def __init__(self, log):
        super().__init__()
        self.log = log

    def remember(self, dataset, kind, rows):
        self.log.append(("remember", kind, len(rows)))
        super().remember(dataset, kind, rows)


def test_a_batch_is_committed_before_the_cache_remembers_it(export):
    """The cache must never say "loaded" for events that did not land: each
    batch's events are committed (checkpoint) before its records are kept."""
    log = []
    lv.load(export(RECORDS), "v1", state=_Recording(log), resolve=Resolver(),
            emit=lambda *e: log.append(("emit", e[0])),
            checkpoint=lambda: log.append(("checkpoint",)))
    for i, entry in enumerate(log):
        if entry[0] == "remember":
            assert log[i - 1] == ("checkpoint",), log[:i + 1]


def test_a_failed_commit_leaves_the_batch_unremembered(export):
    state = MemoryState()

    def failing():
        raise RuntimeError("commit failed")

    path, resolver = export(RECORDS), Resolver()
    with pytest.raises(RuntimeError):
        lv.load(path, "v1", state=state, resolve=resolver,
                emit=lambda *_: None, checkpoint=failing)
    assert not state.records
    assert state.last_version(lv.DATASET) is None


class _FakeLog:
    """EventLog.batch's shape: a generator context manager, one transaction."""

    def __init__(self):
        self.committed, self.rolled_back, self.pending = [], 0, None

    def batch(self, *_, **__):
        import contextlib  # pylint: disable=import-outside-toplevel

        @contextlib.contextmanager
        def _tx():
            emitted = []

            class _B:
                def upsert(self, event_type, **_kw):
                    emitted.append(event_type)
            try:
                yield _B()
                self.committed.append(list(emitted))
            except BaseException:
                self.rolled_back += 1
                raise
        return _tx()


def test_the_committer_commits_at_each_checkpoint_and_rolls_back_on_abort():
    log = _FakeLog()
    committer = lv._Committer(log, pace=None)  # pylint: disable=protected-access
    committer.checkpoint()                      # nothing open: nothing to do
    committer.emit("UpsertPerson", "iri:1", {})
    committer.emit("UpsertCompany", "iri:2", {})
    committer.checkpoint()
    committer.emit("UpsertRelationship", "iri:3", {})
    committer.abort()
    assert log.committed == [["UpsertPerson", "UpsertCompany"]]
    assert log.rolled_back == 1


# ── records with nothing to know them by (prod, 2026-12-03) ─────────────

NAMELESS = {"id": "oc-companies-lv-000327888", "schema": "Company", "properties": {}}
NOBODY = {"id": "lv-nobody", "schema": "Person", "properties": {"nationality": ["lv"]}}


def test_a_record_with_no_name_and_no_number_is_skipped():
    """/resolve answers 400 to a company with neither name nor identifier
    (it stopped prod's first load twice), and a nameless person is no
    UpsertPerson at all: such records are counted and left out."""
    assert lv.classify(NAMELESS) == (lv.OTHER, False)
    assert lv.classify(NOBODY) == (lv.OTHER, False)


def test_a_skipped_record_is_never_resolved_and_its_links_drop(export):
    resolver = Resolver()
    link = {"id": "lv-own-nameless", "schema": "Ownership",
            "properties": {"owner": [NAMELESS["id"]], "asset": [SIA["id"]]}}
    summary, events = _run(export(RECORDS + [NAMELESS, NOBODY, link]), MemoryState(), resolver)
    assert NAMELESS["id"] not in resolver.asked
    assert not any(NAMELESS["id"] in json.dumps(p) for _, _, p in events)
    assert summary["skipped_nameless"] == 2


class _Flaky:
    """/resolve that fails once, then answers."""

    def __init__(self):
        self.calls = 0

    def __call__(self, org, **_kw):
        self.calls += 1
        if self.calls == 1:
            return None          # resolve_entity's answer to a failed call
        return _NoMatch()


class _NoMatch:  # pylint: disable=too-few-public-methods
    hint, match, candidates = "no_match", None, ()


def test_one_failed_resolve_is_retried_before_the_run_gives_up(monkeypatch):
    monkeypatch.setattr(lv, "RESOLVE_RETRY_SECONDS", 0)
    flaky = _Flaky()
    monkeypatch.setattr("src.etl.load_ftm.resolve_entity",
                        lambda **kw: flaky(kw))
    resolve = lv.consolidator_resolver(client=None)
    assert resolve(SIA) is None
    assert flaky.calls >= 2


def test_a_resolver_that_keeps_failing_stops_the_run(monkeypatch):
    monkeypatch.setattr(lv, "RESOLVE_RETRY_SECONDS", 0)
    monkeypatch.setattr("src.etl.load_ftm.resolve_entity", lambda **kw: None)
    resolve = lv.consolidator_resolver(client=None)
    with pytest.raises(lv.ResolverDown):
        resolve(SIA)
