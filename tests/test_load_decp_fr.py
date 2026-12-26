"""load_decp_fr: DECP contracts -> events, its keys, its state. No network, no
Neo4j: the known authorities and the event log are doubles."""

import datetime as dt

import pytest
from fontem_event_schemas import validate

from src.etl import gmr_id
from src.etl import load_decp_fr as d
from src.etl.decp_fr_records import HOLDER_COLUMNS, VERSION_COLUMNS
from src.etl.dry_run_log import DryRunEventLog
from tests.decp_fr_rows import BUYER, COLAS, EIFFAGE, SOPREMA, holder, version

TODAY = dt.date(2026, 12, 12)
SIREN = BUYER[:9]


def _events(shard, *versions, known=None):
    buyers = d.Buyers(known or {})
    out = [e for _, events in d.buyer_events(list(versions), shard, buyers, TODAY)
           for e in events]
    for event_type, _, _, payload in out:
        validate(event_type, 1, payload)
    return out


def _payloads(events, event_type):
    return [p for t, _, _, p in events if t == event_type]


def test_one_contract_with_its_buyer_and_clauses():
    events = _events(d.Shard({}), version(
        techniques="Accord-cadre", dureeMois=48, offresRecues=3, formePrix="Unitaire",
        typesPrix="Définitif révisable", considerationsEnvironnementales="Clause environnementale",
        considerationsSociales="Sans objet", attributionAvance=True, tauxAvance=0.05,
        marcheInnovant=False, idAccordCadre="2021 AC-04", origineUE=float("nan"),
        procedure="Appel d’offres ouvert"))
    buyer = _payloads(events, "UpsertAuthority")[0]
    assert buyer["national_id"] == BUYER
    assert buyer["nuts"] == "FR101"
    contract = _payloads(events, "UpsertContract")[0]
    assert contract["contract_key"] == f"decp-fr:{BUYER}2024M01200_45233141"
    assert contract["authority_id"] == buyer["authority_id"]
    assert (contract["value_eur"], contract["framework_max_value_eur"]) == (100_500.0, 100_500.0)
    assert (contract["signed_date"], contract["publication_date"]) == ("2024-03-01", "2024-03-09")
    assert (contract["nuts"], contract["cpv"]) == ("FR101", "45233141")
    assert contract["procedure_type"] == "open"
    assert contract["execution_days"] == 1461
    assert contract["is_green"] is True
    assert contract["is_framework"] is True
    assert "social_considerations" not in contract
    assert "eu_origin_share" not in contract
    assert contract["is_innovative"] is False
    assert contract["advance_rate"] == 0.05
    assert contract["framework_id"] == f"decp-fr:{SIREN}:2021AC-04"
    assert contract["parties"] == [{
        "company_gmr_id": gmr_id.from_national_id("FRA", COLAS[:9]),
        "name": "Colas France", "role": "winner", "sme": False}]


def test_a_known_buyer_is_found_by_siret_then_siren_and_not_announced():
    events = _events(d.Shard({}), version(), known={SIREN: "by-siren"})
    assert _payloads(events, "UpsertContract")[0]["authority_id"] == "by-siren"
    assert not _payloads(events, "UpsertAuthority")
    both = {SIREN: "by-siren", BUYER: "by-siret"}
    assert d.Buyers(both).authority(BUYER) == ("by-siret", False)
    assert d.Buyers(both, {BUYER: "settled"}).authority(BUYER) == ("settled", False)


def test_a_foreign_holder_is_a_company_under_its_vat():
    events = _events(d.Shard({}), version(holders=[
        holder("ESB62652854", None, titulaire_categorie=None)]))
    company = _payloads(events, "UpsertCompany")[0]
    assert (company["country"], company["vat"]) == ("ESP", "ESB62652854")
    party = _payloads(events, "UpsertContract")[0]["parties"][0]
    assert party["company_gmr_id"] == company["gmr_id"]
    assert "sme" not in party


def test_modifications_and_a_call_offs_nature():
    events = _events(d.Shard({}), version(nature="MARCHE SUBSEQUENT"),
                     version(day="2024-09-01", number=1, montant=120_000.0, dureeMois=12))
    contract = _payloads(events, "UpsertContract")[0]
    assert contract["contract_type"] == "Travaux (marché subséquent)"
    assert contract["current_value"] == 120_000.0
    assert contract["modification_count"] == 1
    assert contract["modification_dates"] == ["2024-09-01"]
    assert contract["modified_execution_days"] == 365


def test_an_unchanged_contract_is_not_emitted_again():
    shard = d.Shard({})
    assert _events(shard, version())
    again = d.Shard(shard.contracts)
    assert not _events(again, version())
    assert not d.withdrawn(again)


def test_a_contract_keeps_its_key_when_a_feed_joins():
    shard = d.Shard({})
    first = _payloads(_events(shard, version("2024M01200")), "UpsertContract")[0]
    joined = _events(d.Shard(shard.contracts), version("2024M01200"),
                     version("0024M012", sourceDataset="arnia"))
    contract = _payloads(joined, "UpsertContract")[0]
    assert contract["contract_key"] == first["contract_key"]
    assert len(contract["source_ids"]) == 2
    assert not _payloads(joined, "RetireRegisterContract")


def test_two_contracts_that_turn_out_to_be_one():
    shard = d.Shard({})
    _events(shard, version("2024M01200"),
            version("77AB", sourceDataset="arnia", montant=99_000.0))
    assert len(shard.contracts) == 2
    merged = d.Shard(shard.contracts)
    events = _events(merged, version("2024M01200"), version("77AB", sourceDataset="arnia"))
    retired = _payloads(events, "RetireRegisterContract")
    kept = _payloads(events, "UpsertContract")[0]["contract_key"]
    assert [r["superseded_by"] for r in retired] == [kept]
    assert retired[0]["contract_key"] != kept
    assert [t for t, *_ in events][-1] == "RetireRegisterContract"
    assert len(merged.contracts) == 1


def test_a_withdrawn_contract_goes_but_a_failed_feed_does_not_empty_the_graph(caplog):
    held = {f"k{n}": {"sha": "x", "uids": [f"k{n}"]} for n in range(100)}
    shard = d.Shard(dict(held))
    shard.seen = set(held) - {"k7"}
    event = d.withdrawn(shard)[0]
    assert event[0] == "RetireRegisterContract"
    assert event[3]["reason"] == "no_longer_published"
    validate(event[0], 1, event[3])
    assert "k7" not in shard.contracts
    assert not d.withdrawn(d.Shard(dict(held)))
    assert "kept" in caplog.text


def test_ids_a_url_cannot_carry():
    assert d.source_id(f"{BUYER}2024M012_45") == f"{BUYER}2024M012_45"
    assert d.source_id("2025*CLR13*06_45@2025-01-02").startswith("2025-CLR13-06_45--2025-01-02-")
    assert d.source_id("CaméLot4") != d.source_id("CaméeLot4")


def test_a_file_that_shrank_is_refused():
    d.check_size(95, 100)
    d.check_size(5, None)
    with pytest.raises(SystemExit):
        d.check_size(80, 100)


def test_shards():
    assert d.parse_shards("0-1") == range(2)
    assert d.parse_shards("7") == range(7, 8)
    with pytest.raises(Exception, match="0-99"):
        d.parse_shards("5-100")


class _Driver:  # pylint: disable=too-few-public-methods
    """Answers the known-authorities read."""

    def __init__(self, rows):
        self._rows = rows

    def session(self, **_):
        """Itself, as a context manager."""
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, _query, **_):
        """The canned rows."""
        return self._rows


def test_the_graphs_authorities_by_number():
    known = d.load_known_authorities(_Driver([
        {"number": "217 500 016 00019", "id": "paris", "n": 9},
        {"number": "217500016", "id": "other", "n": 3}, {"number": "57385", "id": "x", "n": 1}]))
    assert known == {"217500016": "paris", BUYER: "paris"}


def _parquet(path, versions):
    """The published file's shape: one row per version and holder."""
    import duckdb  # pylint: disable=import-outside-toplevel
    columns = ["uid", "modification_id", "dateNotification", *VERSION_COLUMNS, *HOLDER_COLUMNS]
    kinds = {"modification_id": "INTEGER", "dateNotification": "DATE", "montant": "DOUBLE",
             "dureeMois": "SMALLINT", "offresRecues": "SMALLINT", "tauxAvance": "FLOAT",
             "datePublicationDonnees": "DATE", "attributionAvance": "BOOLEAN",
             "marcheInnovant": "BOOLEAN", "sousTraitanceDeclaree": "BOOLEAN",
             "origineUE": "FLOAT", "origineFrance": "FLOAT"}
    with duckdb.connect() as con:
        con.execute("CREATE TABLE t (" + ", ".join(
            f'"{c}" {kinds.get(c, "VARCHAR")}' for c in columns) + ")")
        for one in versions:
            for who in one.holders or [dict.fromkeys(HOLDER_COLUMNS)]:
                con.execute(f"INSERT INTO t VALUES ({', '.join('?' * len(columns))})",
                            [one.uid, one.number, one.notified,
                             *(one.row[c] for c in VERSION_COLUMNS),
                             *(who[c] for c in HOLDER_COLUMNS)])
        con.execute(f"COPY t TO '{path}' (FORMAT parquet)")


def test_a_whole_run_over_a_file_then_a_second_one(tmp_path):
    path = tmp_path / "decp.parquet"
    other = "13002574500014"
    _parquet(path, [
        version(holders=[holder(COLAS), holder(SOPREMA, "Soprema Entreprises")]),
        version(day="2024-09-01", number=1, montant=120_000.0),
        version("24X1", acheteur_id="130 025 745 00014", uid=f"{other}24X1_45",
                objet="Travaux de toiture",
                holders=[holder(EIFFAGE, "Eiffage Route", titulaire_departement_code="69"),
                         holder("39876221100165", "Eiffage Route (Agence Sud)",
                                titulaire_departement_code="13")])])
    log, state = DryRunEventLog(), d.State(None, tmp_path)
    emitter = d.Emitter(log)
    counts = d.load_companies(path, range(100), state, emitter)
    counts += d.load_contracts(path, range(100), state, emitter, {}, TODAY, tmp_path)
    assert (counts["companies emitted"], counts["buyers"], counts["emitted"]) == (3, 2, 2)
    assert log.counts == {"UpsertCompany": 3, "UpsertAuthority": 2, "UpsertContract": 2}
    # A buyer typed with spaces is the same buyer.
    assert {e["payload"]["national_id"] for e in log.sample
            if e["event_type"] == "UpsertAuthority"} == {BUYER, other}
    eiffage = next(e["payload"] for e in log.sample if e["payload"].get("name") == "Eiffage Route")
    assert eiffage["registered_as"] == "398762211"
    assert "nuts" not in eiffage
    assert eiffage["activity_code"] == "42.11Z"
    assert eiffage["size_category"] == "GE"

    second = DryRunEventLog()
    emitter = d.Emitter(second)
    d.load_companies(path, range(100), state, emitter)
    counts = d.load_contracts(path, range(100), state, emitter, {}, TODAY, tmp_path)
    assert second.total == 0
    assert counts["unchanged"] == 2

    # A slice reads only its buyers: Paris's SIREN ends in 16.
    sliced = DryRunEventLog()
    d.load_contracts(path, range(16, 17), d.State(None, tmp_path / "slice"), d.Emitter(sliced),
                     {}, TODAY)
    assert sliced.counts["UpsertContract"] == 1


def test_every_company_a_contract_names_is_announced_once(tmp_path):
    """By a number with its activity code, or where nobody is named, as printed."""
    path = tmp_path / "decp.parquet"
    _parquet(path, [version(holders=[
        holder("1000000098121Z", None), holder(COLAS), holder(f"FR70{COLAS[:9]}", None),
        holder("Donnée protégée", None), holder("12345678Z", None)])])
    log, state = DryRunEventLog(), d.State(None, tmp_path)
    counts = d.load_companies(path, range(100), state, d.Emitter(log))
    assert (counts["companies emitted"], counts["companies known by number"]) == (1, 1)
    d.load_contracts(path, range(100), state, d.Emitter(log), {}, TODAY, tmp_path)
    announced = {e["payload"]["gmr_id"]: e["payload"]["name"] for e in log.sample
                 if e["event_type"] == "UpsertCompany"}
    contract = next(e["payload"] for e in log.sample if e["event_type"] == "UpsertContract")
    assert {p["company_gmr_id"] for p in contract["parties"]} == set(announced)
    assert set(announced.values()) == {"Colas France", "SIREN 100000009"}
    assert contract["suppliers_withheld"] == [
        {"name_raw": "Donnée protégée", "reason": "fr.supplier_protected", "role": "winner"}]
    again = DryRunEventLog()
    d.load_companies(path, range(100), state, d.Emitter(again))
    assert again.total == 0
