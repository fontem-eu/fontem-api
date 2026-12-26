"""Company holders of the owners' tables into the graph (src/infofin/holders.py):
a record a holder of an issuer, its stakes on an ``owns`` edge; persons and
families stay in the tables. The table is Dassault Systèmes' of 2010, a real one."""
# pylint: disable=redefined-outer-name
from __future__ import annotations

import json
from pathlib import Path

import psycopg
import pytest

from src.amf.graph import holder_key
from src.etl import load_info_financiere as job
from src.etl.dry_run_log import DryRunEventLog
from src.infofin import cache, facts, graph, holders, index, reading
from tests.test_infofin_numbers import _Store
from tests.test_ted_notices import DSN, needs_db

FILINGS = Path(__file__).resolve().parent / "fixtures" / "infofin" / "filings"
DASSAULT, OTHER = "c-dassault-systemes", "c-another-issuer"
GIMD = "Groupe Industriel Marcel Dassault"


class _Log:
    """An event log that keeps each event's type, IRI and payload."""

    def __init__(self):
        self.events = []

    def batch(self, _batch_id, producer):  # pylint: disable=unused-argument
        log = self

        class _Batch:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def upsert(self, event_type, iri, domain, payload):  # pylint: disable=unused-argument
                log.events.append((event_type, iri, payload))
        return _Batch()

    def of(self, kind: str) -> list[dict]:
        """The payloads of one type of event."""
        return [payload for event_type, _, payload in self.events if event_type == kind]


@pytest.fixture
def conn(monkeypatch):
    """A store that has read Dassault Systèmes' annual report of 2010, filed by it."""
    with psycopg.connect(DSN, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS infofin CASCADE")
        for module in (index, cache, graph, reading, facts, holders):
            module.ensure_schema(connection)
        connection.execute(
            "INSERT INTO infofin.unit (agent, uin, title, type_code, type_codes, file, "
            "transmitted, raw) VALUES ('A', 'u1', 'Document de référence', '003000', "
            "ARRAY['003000'], 'A/1.pdf', '2011-03-30', '{}')")
        connection.execute("INSERT INTO infofin.file (file, status, bytes) "
                           "VALUES ('A/1.pdf', 200, 9)")
        connection.execute("INSERT INTO infofin.doc_read (file, reader, status, pages, chars) "
                           "VALUES ('A/1.pdf', 1, 'read', 200, 100000)")
        connection.execute("INSERT INTO infofin.emitted (agent, uin, digest, company) "
                           "VALUES ('A', 'u1', 'x', %s)", (DASSAULT,))
        store = _Store({"A/1.pdf": (FILINGS / "dassault-systemes-2010.pdf").read_bytes()})
        monkeypatch.setattr(cache.Cache, "from_env", classmethod(lambda cls: store))
        job.step_facts(connection, kinds=["shareholder"], max_reads=10, readers=1)
        yield connection


@needs_db
def test_the_tables_say_who_each_holder_is(conn):
    parties = dict(conn.execute("SELECT name, party FROM infofin.shareholder").fetchall())
    assert parties[GIMD] == "company"
    assert parties["Bernard Charlès"] == "person"
    assert parties["Charles Edelstenne et ses ayant-droits"] == "family"
    assert parties["Public"] is None
    viewed = conn.execute("SELECT DISTINCT party FROM infofin.company_shareholder "
                          "WHERE name = 'Bernard Charlès'").fetchall()
    assert viewed == [("person",)]


@needs_db
def test_a_company_holder_becomes_a_record_owning_its_issuer_with_every_stake(conn):
    log = _Log()
    counts = job.step_holders(conn, log)
    assert counts["holders emitted"] == 1
    (company,) = log.of("UpsertCompany")
    gid = holders.holder_id(DASSAULT, holder_key(GIMD))
    assert (company["gmr_id"], company["name"]) == (gid, GIMD)
    (owns,) = log.of("UpsertRelationship")
    assert (owns["src_iri"], owns["dst_iri"], owns["predicate"]) == (
        f"{holders.IRI}Company/{gid}", f"{holders.IRI}Company/{DASSAULT}", "owns")
    props = owns["properties"]
    assert (props["as_of"], props["shares"], props["pct_capital"], props["current"]) == (
        "2010-12-31", 51_887_334, 42.76, True)
    assert props["as_of_dates"] == ["2008-12-31", "2009-12-31", "2010-12-31"]
    assert [s["as_of"] for s in json.loads(props["stakes"])] == props["as_of_dates"]
    assert props["source_dataset"] == "fr-info-financiere"
    assert owns["valid_from"] == "2008-12-31"


@needs_db
def test_persons_families_and_crowds_never_reach_the_graph(conn):
    log = _Log()
    job.step_holders(conn, log)
    named = {payload["name"] for payload in log.of("UpsertCompany")}
    assert named == {GIMD}
    assert not log.of("UpsertPerson")


@needs_db
def test_a_record_is_emitted_once_and_again_when_it_changes(conn):
    log = _Log()
    job.step_holders(conn, log)
    assert job.step_holders(conn, log)["holders emitted"] == 0
    conn.execute("UPDATE infofin.shareholder SET pct_capital = 43 WHERE name = %s "
                 "AND seq = 0", (GIMD,))
    again = job.step_holders(conn, log)
    assert again["holders emitted"] == 1
    assert log.of("UpsertRelationship")[-1]["properties"]["pct_capital"] == 43


@needs_db
def test_a_dry_run_notes_nothing(conn):
    job.step_holders(conn, DryRunEventLog())
    assert job.step_holders(conn, _Log())["holders emitted"] == 1


@needs_db
def test_a_record_of_an_issuer_link_that_moved_is_taken_back(conn):
    log = _Log()
    job.step_holders(conn, log)
    old = holders.holder_id(DASSAULT, holder_key(GIMD))
    conn.execute("UPDATE infofin.emitted SET company = %s", (OTHER,))
    counts = job.step_holders(conn, log)
    assert (counts["holders emitted"], counts["holders taken back"]) == (1, 1)
    (edge,) = log.of("RetractRelationship")
    assert (edge["src_iri"], edge["dst_iri"], edge["source_dataset"]) == (
        f"{holders.IRI}Company/{old}", f"{holders.IRI}Company/{DASSAULT}", "fr-info-financiere")
    (node,) = log.of("RetractMintedEntity")
    assert node["entity_iri"] == f"{holders.IRI}Company/{old}"
    assert log.of("UpsertRelationship")[-1]["dst_iri"] == f"{holders.IRI}Company/{OTHER}"


@needs_db
def test_a_holder_that_now_reads_as_a_person_is_taken_back(conn):
    log = _Log()
    job.step_holders(conn, log)
    conn.execute("UPDATE infofin.shareholder SET party = 'person' WHERE name = %s", (GIMD,))
    counts = job.step_holders(conn, log)
    assert (counts["holders emitted"], counts["holders taken back"]) == (0, 1)


def test_one_holder_spelt_two_ways_is_one_record_named_as_last_printed():
    rows = [("c", "Financière Agache SA", "2019-12-31", False, 10, 1.0, None, None, "f", 3, None),
            ("c", "FINANCIERE AGACHE", "2020-12-31", False, 12, 1.2, None, None, "g", 4,
             "Groupe Familial Arnault")]
    records = list(holders.records(rows).values())
    assert len(records) == 1
    record = records[0]
    assert record.name == "FINANCIERE AGACHE"
    assert [s.as_of for s in record.stakes] == ["2019-12-31", "2020-12-31"]
    _, company = holders.company_event(record)
    assert company["aliases"] == ["Financière Agache SA"]
    _, owns = holders.edge_event(record, "2020-12-31")
    assert owns["properties"]["groups"] == ["Groupe Familial Arnault"]


def test_an_older_stake_is_not_current():
    rows = [("c", "Fonds IdInvest", "2019-12-31", True, None, 5.0, None, None, "f", 3, None)]
    record = next(iter(holders.records(rows).values()))
    _, owns = holders.edge_event(record, "2021-12-31")
    assert owns["properties"]["current"] is False
    assert owns["properties"]["year_only"] is True
    assert "shares" not in owns["properties"]
    assert "groups" not in owns["properties"]
