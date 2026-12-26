"""load_venues: the ISO 10383 MIC list as UpsertVenue events."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import pathlib
from unittest.mock import MagicMock

import pytest
from fontem_event_schemas import validate

from src.etl import load_venues

SAMPLE = pathlib.Path(__file__).parent / "fixtures" / "iso10383_mic_sample.csv"


def _sample() -> str:
    return SAMPLE.read_text(encoding="utf-8-sig")


def _by_mic():
    return {v["mic"]: v for v in load_venues.parse(_sample())}


def test_a_record_becomes_a_venue_field_for_field():
    xlis = _by_mic()["XLIS"]
    assert xlis == {
        "mic": "XLIS", "operating_mic": "XLIS", "level": "OPRT",
        "name": "EURONEXT - EURONEXT LISBON", "status": "ACTIVE",
        "operator_name": "EURONEXT LISBON - SOCIEDADE GESTORA DE MERCADOS REGULAMENTADOS S.A.",
        "operator_lei": "529900K0OK4J5I7A5V66", "market_category": "RMKT",
        "country_iso2": "PT", "country": "PRT", "city": "LISBON",
        "website": "WWW.EURONEXT.COM", "created": "2005-06-27",
        "updated": "2023-04-24", "validated": "2023-04-24",
        "source": load_venues.MIC_CSV_URL,
    }


def test_every_record_is_a_valid_upsert_venue():
    for venue in load_venues.parse(_sample()):
        validate("UpsertVenue", 1, venue)


def test_a_segment_names_its_operating_mic():
    enxl = _by_mic()["ENXL"]
    assert (enxl["level"], enxl["operating_mic"], enxl["market_category"]) == (
        "SGMT", "XLIS", "MLTF")


def test_an_expired_venue_stays_with_its_expiry():
    norx = _by_mic()["NORX"]
    assert (norx["status"], norx["expires"]) == ("EXPIRED", "2026-09-28")


def test_a_venue_without_a_country_has_no_alpha3():
    bilt = _by_mic()["BILT"]
    assert bilt["country_iso2"] == "ZZ"
    assert "country" not in bilt


def test_a_changed_header_stops_the_run():
    text = _sample().replace('"OPRT/SGMT"', '"LEVEL"', 1)
    with pytest.raises(RuntimeError):
        load_venues.parse(text)


def test_a_row_of_the_wrong_width_stops_the_run():
    text = _sample() + '"XXXX","XXXX"\n'
    with pytest.raises(RuntimeError):
        load_venues.parse(text)


def test_a_date_that_is_not_yyyymmdd_stops_the_run():
    text = _sample().replace('"20050627"', '"27/06/2005"', 1)
    with pytest.raises(ValueError):
        load_venues.parse(text)


def test_emit_sends_one_upsert_per_venue_in_one_batch():
    log, batch = MagicMock(), MagicMock()
    log.batch.return_value.__enter__ = MagicMock(return_value=batch)
    log.batch.return_value.__exit__ = MagicMock(return_value=False)
    assert load_venues.emit(log, load_venues.parse(_sample())) == 4
    calls = batch.upsert.call_args_list
    assert [c.args[0] for c in calls] == ["UpsertVenue"] * 4
    assert calls[0].kwargs["iri"].endswith("/Venue/XLIS")
    assert {c.kwargs["domain"] for c in calls} == {"venue"}
    assert log.batch.call_args.kwargs["producer"] == "load_venues"


def test_dry_run_from_a_file_reports_and_emits_nothing(monkeypatch):
    monkeypatch.setattr(load_venues.EventLog, "from_env",
                        classmethod(lambda cls: pytest.fail("must not open the event log")))
    assert load_venues.main(["--dry-run", "--file", str(SAMPLE)]) == 0
    assert load_venues.LAST_SUMMARY == (
        "4 venues (3 current, 1 expired, 1 without a country) (dry run)")


def test_the_download_reads_the_published_file():
    client = MagicMock()
    client.get.return_value.content = b"\xef\xbb\xbf" + SAMPLE.read_bytes()
    assert load_venues.fetch_csv(client=client).startswith('"MIC"')
    assert client.get.call_args.args[0] == load_venues.MIC_CSV_URL
