"""What TED notices say of each company record (src/ted_notices/profiles.py)."""
# pylint: disable=redefined-outer-name
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import psycopg
import pytest
from fontem_event_schemas import validate, builders

from src.etl import load_ted_company_profiles as job
from src.etl.dry_run_log import DryRunEventLog
from src.ted_notices import profiles, store
from tests.test_ted_notices import DSN, needs_db

TRESCAL = "5a0c3f9e-46a4-5d5b-9a43-1d1c6b2a0001"
OTHER = "5a0c3f9e-46a4-5d5b-9a43-1d1c6b2a0002"


def _row(**said):
    base = {"postcode": None, "town": None, "nuts": None, "website": None, "email_domain": None,
            "size": None, "listed": None, "natural_person": None, "owner_countries": None,
            "published": date(2025, 1, 1)}
    return {**base, **said}


def test_a_winner_is_its_organisation_of_that_name():
    held = [("ORG-1", "Buyer", ["buyer"]), ("ORG-2", "Trescal", ["winner"]),
            ("ORG-3", "TRESCAL SAS", ["winner"]), ("ORG-4", "Trescal", ["subcontractor"])]
    links, unmatched = profiles.link(held, [(TRESCAL, "Trescal"), (OTHER, "Elsewhere AB")])
    assert links == [("ORG-2", TRESCAL)]
    assert unmatched == 1


def test_a_name_spelt_otherwise_is_found_as_the_graph_compares_names():
    held = [("ORG-2", "Trescal  S.A.S.", ["winner"])]
    assert profiles.link(held, [(TRESCAL, "TRESCAL SAS")]) == ([("ORG-2", TRESCAL)], 0)


def test_one_winner_on_each_side_is_paired_whatever_the_spelling():
    held = [("ORG-1", "Buyer", ["buyer"]), ("ORG-2", "Trescal France", ["winner"])]
    assert profiles.link(held, [(TRESCAL, "Trescal")]) == ([("ORG-2", TRESCAL)], 0)
    two = held + [("ORG-3", "Other", ["winner"])]
    assert profiles.link(two, [(TRESCAL, "Trescal")]) == ([], 1)


def test_a_legacy_notice_without_roles_still_links():
    links = profiles.link([("C1", "Trescal", None)], [(TRESCAL, "Trescal")])
    assert links == ([("C1", TRESCAL)], 0)


def test_a_profile_holds_every_place_most_given_first():
    rows = [_row(postcode="94523", town="RUNGIS CEDEX", published=date(2024, 1, 1)),
            _row(postcode="F-31000", town="Toulouse", published=date(2026, 1, 1)),
            _row(postcode="31000", town="TOULOUSE", nuts="fr623"),
            _row(postcode="0000-000", town=" - "),
            _row(postcode="94523", town="Rungis cedex", published=date(2023, 1, 1))]
    got = profiles.profile(rows)
    assert got["notice_postal_codes"] == ["31000", "94523"]  # a tie: the latest first
    assert got["notice_cities"][0].casefold() == "toulouse"
    assert len(got["notice_cities"]) == 3
    assert got["notice_nuts"] == ["FR623"]


def test_websites_are_hosts_and_mailboxes_never_kept():
    rows = [_row(website="https://www.trescal.com/fr/", email_domain="trescal.com"),
            _row(website="trescal.fr", email_domain="someone@trescal.com"),
            _row(website="http://", email_domain="localhost")]
    got = profiles.profile(rows)
    assert got["notice_websites"] == ["trescal.com", "trescal.fr"]
    assert got["notice_email_domains"] == ["trescal.com"]


def test_the_latest_size_and_listing_count_and_a_person_is_one_once_said():
    rows = [_row(size="sme", listed=True, natural_person=False, published=date(2020, 1, 1)),
            _row(size="large", published=date(2025, 1, 1)),
            _row(listed=False, published=date(2024, 1, 1), owner_countries=["FRA", "fr", "DEU"]),
            _row(owner_countries=["FRA"])]
    got = profiles.profile(rows)
    assert (got["notice_size"], got["notice_listed"], got["notice_natural_person"]) == (
        "large", False, False)
    assert got["notice_owner_countries"] == ["FRA", "DEU"]


def test_a_natural_persons_websites_and_mail_domains_are_left_out():
    rows = [_row(website="jean-dupont.fr", email_domain="jean-dupont.fr", natural_person=True,
                 postcode="69001", town="Lyon")]
    got = profiles.profile(rows)
    assert got["notice_websites"] is None
    assert got["notice_email_domains"] is None
    assert got["notice_postal_codes"] == ["69001"]
    assert got["notice_natural_person"] is True


def test_a_profile_is_a_valid_event():
    got = profiles.profile([_row(postcode="94523", town="Rungis", website="trescal.com",
                                 size="large", owner_countries=["FRA"])])
    validate("UpsertCompany", 1, builders.upsert_company(gmr_id=TRESCAL, notice_profile=got))


def test_an_empty_profile_is_all_null():
    assert not any(profiles.profile([]).values())


@pytest.fixture
def conn():
    """A store with the ``ted`` schema and two notices of Trescal's."""
    with psycopg.connect(DSN, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS ted CASCADE")
        store.ensure_schema(connection)
        profiles.ensure_schema(connection)
        profiles.ensure_schema(connection)  # again: nothing to do
        for nid, stage, published in (("100-2025", "award", "2025-03-01"),
                                      ("200-2026", "award", "2026-02-01"),
                                      ("300-2026", "call", "2026-02-01")):
            connection.execute(
                "INSERT INTO ted.notice (notice_id, version, published, stage, doc) "
                "VALUES (%s, 1, %s, %s, '{}')", (nid, published, stage))
        for nid, ref, name, postcode in (("100-2025", "C1", "Trescal", "94523"),
                                         ("200-2026", "ORG-2", "TRESCAL", "31000"),
                                         ("300-2026", "ORG-1", "Trescal", "75001")):
            connection.execute(
                "INSERT INTO ted.party (notice_id, ref, roles, name, postcode) "
                "VALUES (%s, %s, %s, %s, %s)", (nid, ref, ["winner"], name, postcode))
        yield connection


class _Graph:
    """The graph's answers: the winners of each notice, the records it holds."""

    def __init__(self, winners, held):
        self.winners, self.held = winners, held

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, cypher, ids):
        if cypher is profiles.WINNERS_CYPHER:
            return [{"id": i, "ids": [r for r, _ in self.winners[i]],
                     "names": [n for _, n in self.winners[i]]} for i in ids if i in self.winners]
        return [{"id": i} for i in ids if i in self.held]


@needs_db
def test_a_record_gets_the_places_of_all_its_notices_once(conn):
    graph = _Graph({"100-2025": [(TRESCAL, "Trescal")], "200-2026": [(TRESCAL, "TRESCAL")]},
                   held={TRESCAL})
    records, linked = job.link_notices(conn, graph, since=None)
    assert records == {TRESCAL}
    assert linked["links"] == 2
    assert linked["notices"] == 2
    log = DryRunEventLog()
    sent = job.emit_profiles(conn, graph, log, [sorted(records)])
    assert sent["emitted"] == 1
    payload = log.sample[0]["payload"]
    assert payload["notice_postal_codes"] == ["31000", "94523"]  # the call's 75001 is not a win
    real = SimpleNamespace(batch=log.batch, close=log.close)  # notes what it emits
    job.emit_profiles(conn, graph, real, [sorted(records)])
    again = job.emit_profiles(conn, graph, real, [sorted(records)])
    assert again["emitted"] == 0
    assert again["unchanged"] == 1


@needs_db
def test_a_record_the_graph_does_not_hold_is_not_made(conn):
    graph = _Graph({"100-2025": [(TRESCAL, "Trescal")]}, held=set())
    records, _ = job.link_notices(conn, graph, since=date(2025, 1, 1))
    log = DryRunEventLog()
    sent = job.emit_profiles(conn, graph, log, [sorted(records)])
    assert sent["not_in_graph"] == 1
    assert sent["emitted"] == 0
    assert not log.sample


@needs_db
def test_a_second_link_of_a_notice_replaces_the_first(conn):
    job.link_notices(conn, _Graph({"100-2025": [(TRESCAL, "Trescal")]}, set()), since=None)
    job.link_notices(conn, _Graph({"100-2025": [(OTHER, "Trescal")]}, set()), since=None)
    assert conn.execute("SELECT gmr_id::text FROM ted.party_record").fetchall() == [(OTHER,)]
    assert list(profiles.all_records(conn)) == [[OTHER]]
