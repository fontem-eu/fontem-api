"""Tests for the EU goods trade loader (Eurostat Comext bulk files)."""
# pylint: disable=protected-access,redefined-outer-name
import datetime as dt
import io

import pytest
from fontem_event_schemas import validate

from src.etl import comext_labels
from src.etl import load_eu_trade as m

HEADER = ("REPORTER,PARTNER,TRADE_TYPE,PRODUCT_NC,PRODUCT_SITC,PRODUCT_CPA21,"
          "PRODUCT_CPA22,PRODUCT_BEC,PRODUCT_BEC5,PRODUCT_SECTION,FLOW,"
          "STAT_PROCEDURE,SUPPL_UNIT,PERIOD,VALUE_EUR,VALUE_NAC,QUANTITY_KG,"
          "QUANTITY_SUPPL_UNIT")


def _csv(rows, period="202608"):
    """rows: (reporter, partner, product, flow, stat_procedure, eur, kg)."""
    lines = [HEADER]
    for rep, par, prod, flow, stat, eur, kg in rows:
        lines.append(f"{rep},{par},E,{prod},0,0,0,0,0,05,{flow},{stat},NO_SU,"
                     f"{period},{eur},{eur},{kg},0")
    return io.StringIO("\n".join(lines) + "\n")


HISTORICAL_HEADER = (
    "DECLARANT,DECLARANT_ISO,PARTNER,PARTNER_ISO,TRADE_TYPE,PRODUCT_NC,"
    "PRODUCT_SITC,PRODUCT_cpa2002,PRODUCT_cpa2008,PRODUCT_CPA2_1,PRODUCT_BEC,"
    "PRODUCT_SECTION,FLOW,STAT_REGIME,SUPP_UNIT,PERIOD,VALUE_IN_EUROS,"
    "QUANTITY_IN_KG,SUP_QUANTITY")


def _historical_csv(rows, period):
    """The 1988-2001 layout: numeric codes beside the ISO ones, other names."""
    lines = [HISTORICAL_HEADER]
    for rep, par, prod, flow, stat, eur, kg in rows:
        lines.append(f"001,{rep},0001,{par},E,{prod},00151,0122,0143,0143,111,"
                     f"01,{flow},{stat},A,{period},{eur},{kg},0")
    return io.StringIO("\n".join(lines) + "\n")


def _with_totals(rows):
    """Append the TOTAL row Eurostat ships, summing the product rows."""
    total = sum(r[5] for r in rows)
    return rows + [("HU", "RU", "TOTAL", 1, 1, total, 0)]


def _listing_row(name, size, stamp):
    return (f'<tr><td> &nbsp;<a href="/x?file={name}" rel="external" '
            f'target="_blank">{name}</a></td><td title="{size} bytes">1 MB</td>'
            f'<td class="center">7z</td><td> &nbsp;{stamp}</td>'
            f'<td class="center"><a href="/x?downfile={name}">Download</a></td></tr>')


LISTING = "<table>" + "".join([
    _listing_row("full_v2_202607.7z", 46802030, "16/10/2026 10:00:09"),
    _listing_row("full_v2_202608.7z", 25760599, "20/10/2026 16:03:31"),
    _listing_row("full_v2_202552.7z", 97527000, "09/10/2026 19:41:00"),
    _listing_row("full_partxixu_v2_202608.7z", 1600000, "16/10/2026 09:12:09"),
]) + "</table>"


# ── Listing and planning ─────────────────────────────────────────────


def test_listing_keeps_months_and_skips_annual_and_partial_files():
    listing = m.parse_listing(LISTING)
    assert listing == {
        "2026-07": "16/10/2026 10:00:09 46802030",
        "2026-08": "20/10/2026 16:03:31 25760599",
    }


def test_the_historical_listing_names_its_files_without_v2():
    html = "<table>" + _listing_row("full198801.7z", 7631629, "21/03/2022 11:20:46") \
        + _listing_row("full198852.7z", 90000000, "21/03/2022 11:20:46") + "</table>"
    assert m.parse_listing(html) == {"1988-01": "21/03/2022 11:20:46 7631629"}


def test_a_revised_month_rebuilds_its_whole_year():
    listing = {"2025-12": "a", "2026-01": "b", "2026-02": "c"}
    stamps = {"2025-12": "a", "2026-01": "b", "2026-02": "old"}
    assert m.months_to_rebuild(listing, stamps, "2021-01") == {
        2026: ["2026-01", "2026-02"]}


def test_nothing_changed_rebuilds_nothing_unless_asked():
    listing = {"2025-12": "a", "2026-01": "b"}
    assert m.months_to_rebuild(listing, dict(listing), "2021-01") == {}
    assert m.months_to_rebuild(listing, dict(listing), "2021-01",
                               frozenset({2025, 1999})) == {2025: ["2025-12"]}


def test_months_before_since_are_never_loaded():
    listing = {"2020-12": "a", "2021-01": "b"}
    assert m.months_to_rebuild(listing, {}, "2021-01") == {2021: ["2021-01"]}


def test_data_age_counts_from_the_end_of_the_month():
    assert m.data_age_days("2026-08", dt.date(2026, 10, 26)) == 56
    assert m.data_age_days("2024-02", dt.date(2024, 3, 1)) == 1


# ── Aggregation ──────────────────────────────────────────────────────


def test_cn8_rows_sum_to_the_heading_across_procedures():
    rows = _with_totals([
        ("HU", "RU", "27090090", 1, 1, 90_000_000.5, 190_000_000),
        ("HU", "RU", "27090010", 1, 2, 4_203_460.25, 8_022_000),
        ("HU", "RU", "27101943", 1, 1, 1_000.0, 900),
    ])
    out = m.aggregate_month(_csv(rows), "2026-08")
    crude = out[out["product"] == "2709"].iloc[0]
    assert (crude.reporter, crude.partner, crude.flow) == ("HUN", "RUS", "import")
    assert crude.value == pytest.approx(94_203_460.75)
    assert crude.qty == 198_022_000
    assert set(out["product"]) == {"2709", "2710"}  # TOTAL is not a product


def test_namibia_is_a_country_not_a_missing_value():
    rows = _with_totals([("HU", "NA", "08051000", 1, 1, 500.0, 40)])
    out = m.aggregate_month(_csv(rows), "2026-08")
    assert list(out["partner"]) == ["NAM"]


def test_the_1988_2001_layout_reads_like_todays():
    rows = _with_totals([
        ("BE", "SU", "27090090", 1, 1, 70.0, 700),
        ("BE", "SU", "27090010", 1, 5, 30.0, 300),
        ("DE", "CS", "87032319", 2, 1, 12.0, 1),
        ("DE", "RU", "99RRR200", 1, 1, 4.0, 0),
    ])
    out = m.aggregate_month(_historical_csv(rows, "199106"), "1991-06")
    crude = out[out["product"] == "2709"].iloc[0]
    # Belgium stays BEL: Eurostat's BE includes Luxembourg until 1998.
    assert (crude.reporter, crude.partner, crude.flow) == ("BEL", "SUN", "import")
    assert (crude.value, crude.qty) == (100.0, 1000)
    assert set(out["partner"]) == {"SUN", "CSK", "RUS"}
    assert set(out["product"]) == {"2709", "8703", "99RR"}


def test_confidential_product_trade_stays_with_the_country_without_its_offset():
    """1988-1996: heading 0090 books trade with confidential products under
    the real partner and offsets it under QZ; a flow cannot be negative."""
    rows = _with_totals([
        ("DE", "SU", "00900000", 1, 1, 105.0, 50),
        ("DE", "QZ", "00900000", 1, 1, -105.0, -50),
        ("DE", "SU", "27090090", 1, 1, 200.0, 900),
        ("DE", "QY", "27112100", 1, 1, 30.0, -5),
    ])
    out = m.aggregate_month(_historical_csv(rows, "199006"), "1990-06")
    by_key = {(r.partner, r.product): (r.value, r.qty) for r in out.itertuples()}
    assert by_key == {("SUN", "0090"): (105.0, 50), ("SUN", "2709"): (200.0, 900),
                      ("QY", "2711"): (30.0, 0)}


def test_cs_is_czechoslovakia_until_1992_and_serbia_and_montenegro_later():
    assert m.to_graph_code("CS", 1992) == "CSK"
    assert m.to_graph_code("CS", 2005) == "SCG"
    assert m.to_eurostat_code("CSK") == m.to_eurostat_code("SCG") == "CS"


def test_two_codes_for_one_country_in_a_month_are_added_together():
    rows = _with_totals([("IT", "XM", "27101943", 2, 1, 5.0, 2),
                         ("IT", "ME", "27101943", 2, 1, 7.0, 3)])
    out = m.aggregate_month(_csv(rows, "200806"), "2008-06")
    assert list(out["partner"]) == ["MNE"]
    assert (out.iloc[0].value, out.iloc[0].qty) == (12.0, 5)


def test_countries_are_alpha3_and_pseudo_partners_keep_eurostats_code():
    rows = _with_totals([("GR", "XK", "27090090", 1, 1, 5.0, 1),
                         ("GR", "QS", "27100000", 2, 1, 3.0, 1)])
    out = m.aggregate_month(_csv(rows), "2026-08")
    assert set(out["reporter"]) == {"GRC"}
    assert set(out["partner"]) == {"XKX", "QS"}


def test_codes_round_trip_to_what_the_api_expects():
    for eurostat in ("GR", "GB", "XK", "XS", "RU", "NA", "QS", "XC",
                     "SU", "DD", "YU", "AN", "YD", "CS"):
        assert m.to_eurostat_code(m.to_graph_code(eurostat, 1990)) == eurostat
    assert m.Taxonomy.nuts_code("GRC") == "EL"


def test_serbia_is_a_country_under_its_iso_code():
    """Comext writes Serbia as XS, a code that looks like its pseudo-partners;
    it is SRB in the graph and RS in NUTS."""
    assert m.to_graph_code("XS", 2026) == "SRB"
    assert m.Taxonomy.nuts_code("SRB") == "RS"


def test_confidential_chapter_buckets_are_kept():
    rows = _with_totals([("SK", "RU", "27XXXXXX", 1, 1, 3_201_000.0, 0)])
    out = m.aggregate_month(_csv(rows), "2026-08")
    assert list(out["product"]) == ["27XX"]


def test_a_file_whose_products_miss_its_totals_is_refused():
    rows = [("HU", "RU", "27090090", 1, 1, 90.0, 1),
            ("HU", "RU", "TOTAL", 1, 1, 1000.0, 0)]
    csv = _csv(rows)
    with pytest.raises(m.TotalsMismatch):
        m.aggregate_month(csv, "2026-08")


def test_year_table_places_each_month_in_its_column():
    jan = m.aggregate_month(_csv(_with_totals(
        [("HU", "RU", "27090090", 1, 1, 10.0, 100)]), "202601"), "2026-01")
    mar = m.aggregate_month(_csv(_with_totals(
        [("HU", "RU", "27090090", 1, 1, 30.0, 300),
         ("HU", "RU", "27090090", 2, 1, 7.0, 70)]), "202603"), "2026-03")
    table = m.year_table({1: jan, 3: mar})
    imp = table[table["flow"] == "import"].iloc[0]
    exp = table[table["flow"] == "export"].iloc[0]
    assert [imp[f"v{i}"] for i in (1, 2, 3)] == [10.0, 0.0, 30.0]
    assert [imp[f"q{i}"] for i in (1, 2, 3)] == [100, 0, 300]
    assert exp["v3"] == 7.0
    assert exp["v1"] == 0.0
    assert len(table) == 2


# ── Emitting against what the graph holds ────────────────────────────


class FakeBatch:
    def __init__(self, sink):
        self.sink = sink

    def upsert(self, event_type, *, iri, domain, payload):
        validate(event_type, 1, payload)
        self.sink.append((event_type, iri, domain, payload))


class FakeLog:
    def __init__(self):
        self.events = []
        self.batches = 0

    def batch(self, _batch_id, producer, chunk=1):
        assert producer == "load_eu_trade"
        assert chunk >= 1
        log = self

        class _Ctx:
            def __enter__(self):
                log.batches += 1
                return FakeBatch(log.events)

            def __exit__(self, *exc):
                return False
        return _Ctx()

    def close(self):
        pass


class FakeGraph:
    def __init__(self, flows=None, countries=None, hs=None, nuts=(), linked=()):
        self._flows = flows or {}
        self.held_totals = {}
        self.countries = countries or {}
        self.hs = hs or {}
        self.nuts = set(nuts)
        self.linked = set(linked)
        self.saved = None

    def flows(self, year, reporter):
        return {k: v for k, v in self._flows.items()
                if k.startswith(f"{reporter}-") and k.endswith(f"-{year}")}

    def totals(self, year, reporter):
        return {k: v for k, v in self.held_totals.items()
                if k.startswith(f"{reporter}-") and k.endswith(f"-{year}")}

    def watermark(self):
        return {}

    def save_watermark(self, stamps):
        self.saved = dict(stamps)

    def labels(self, label):
        return dict(self.countries if label == "Country" else self.hs)

    def nuts_countries(self):
        return set(self.nuts)

    def nuts_links(self):
        return set(self.linked)


def _table():
    jan = m.aggregate_month(_csv(_with_totals([
        ("HU", "RU", "27090090", 1, 1, 10.0, 100),
        ("HU", "NO", "27112100", 1, 1, 5.0, 50),
    ]), "202601"), "2026-01")
    return m.year_table({1: jan})


def _flow_events(log):
    return [e for e in log.events if e[0] == "UpsertTradeFlow"]


def _total_events(log):
    return [e for e in log.events if e[0] == "UpsertTradeTotal"]


def test_first_load_emits_every_flow_as_a_valid_event():
    log = FakeLog()
    result = m.emit_year(log, FakeGraph(), _table(), 2026)
    assert (result.flows, result.emitted, result.zeroed) == (2, 2, 0)
    iris = sorted(e[1] for e in _flow_events(log))
    assert iris == ["http://data.fontem.eu/id/TradeFlow/HUN-NOR-2711-import-2026",
                    "http://data.fontem.eu/id/TradeFlow/HUN-RUS-2709-import-2026"]
    crude = next(e[3] for e in _flow_events(log) if e[3]["product"] == "2709")
    assert crude["monthly_value_eur"] == [10.0] + [0.0] * 11
    assert crude["value_eur"] == 10.0
    assert crude["source"] == "eurostat-comext"
    assert all(e[2] == "eu_trade" for e in log.events)


def test_flows_the_graph_already_holds_are_not_re_emitted():
    held = {"HUN-RUS-2709-import-2026": ([10.0] + [0.0] * 11, [100] + [0] * 11)}
    log = FakeLog()
    result = m.emit_year(log, FakeGraph(flows=held), _table(), 2026)
    assert result.emitted == 1
    assert [e[3]["product"] for e in _flow_events(log)] == ["2711"]


def test_a_revised_month_re_emits_the_flow():
    held = {"HUN-RUS-2709-import-2026": ([9.0] + [0.0] * 11, [100] + [0] * 11)}
    log = FakeLog()
    m.emit_year(log, FakeGraph(flows=held), _table(), 2026)
    assert {e[3]["product"] for e in _flow_events(log)} == {"2709", "2711"}


def test_a_flow_the_source_dropped_is_zeroed_once():
    held = {"HUN-CHN-8471-export-2026": ([3.0] + [0.0] * 11, [1] + [0] * 11),
            "HUN-CHN-8472-export-2026": ([0.0] * 12, [0] * 12)}
    log = FakeLog()
    result = m.emit_year(log, FakeGraph(flows=held), _table(), 2026)
    assert result.zeroed == 1  # 8472 is already zero: nothing to say
    zero = next(e[3] for e in _flow_events(log) if e[3]["product"] == "8471")
    assert zero["value_eur"] == 0
    assert zero["flow"] == "export"


def test_dry_run_compares_but_emits_nothing():
    result = m.emit_year(None, FakeGraph(), _table(), 2026)
    assert result.emitted == 2


def _two_products_table():
    """Hungary's January: crude and diesel from Russia, gas from Norway."""
    jan = m.aggregate_month(_csv(_with_totals([
        ("HU", "RU", "27090090", 1, 1, 10.0, 100),
        ("HU", "RU", "27101943", 1, 1, 4.25, 3),
        ("HU", "NO", "27112100", 1, 1, 5.0, 50),
    ]), "202601"), "2026-01")
    return m.year_table({1: jan})


def test_totals_sum_a_pairs_products_and_ride_with_its_flows():
    log = FakeLog()
    result = m.emit_year(log, FakeGraph(), _two_products_table(), 2026)
    assert (result.totals, result.totals_emitted) == (2, 2)
    totals = {e[1].rsplit("/", 1)[1]: e[3] for e in _total_events(log)}
    assert set(totals) == {"HUN-RUS-import-2026", "HUN-NOR-import-2026"}
    russia = totals["HUN-RUS-import-2026"]
    assert russia["monthly_value_eur"] == [14.25] + [0.0] * 11
    assert russia["value_eur"] == 14.25
    assert russia["quantity_kg"] == 103
    assert "product" not in russia
    assert russia["source"] == "eurostat-comext"
    # Every euro of the flows is in a total, and the reporter's flows and
    # totals commit together.
    flows = _flow_events(log)
    assert (sum(e[3]["value_eur"] for e in flows)
            == sum(t["value_eur"] for t in totals.values()))
    assert log.batches == 1


def test_totals_the_graph_holds_are_kept_and_dropped_ones_zeroed():
    held = {"HUN-RUS-import-2026": ([14.25] + [0.0] * 11, [103] + [0] * 11),
            "HUN-CHN-export-2026": ([2.0] + [0.0] * 11, [1] + [0] * 11)}
    graph = FakeGraph()
    graph.held_totals = held
    log = FakeLog()
    result = m.emit_year(log, graph, _two_products_table(), 2026)
    assert result.totals_emitted == 2
    by_id = {e[1].rsplit("/", 1)[1]: e[3] for e in _total_events(log)}
    assert set(by_id) == {"HUN-NOR-import-2026", "HUN-CHN-export-2026"}
    assert by_id["HUN-CHN-export-2026"]["value_eur"] == 0


def test_totals_only_backfills_totals_without_reading_the_flows():
    class NoFlows(FakeGraph):
        def flows(self, year, reporter):
            raise AssertionError("the flows are not read for a totals backfill")

    log = FakeLog()
    result = m.emit_year(log, NoFlows(), _two_products_table(), 2026, totals_only=True)
    assert (result.emitted, result.totals_emitted) == (0, 2)
    assert not _flow_events(log)
    assert len(_total_events(log)) == 2


def test_totals_only_is_a_flag_of_the_cli():
    assert m._parse_args(["--years", "2014", "--totals-only"]).totals_only
    assert not m._parse_args([]).totals_only


def test_unchanged_tolerates_float_noise_but_not_a_cent():
    v = [1.0] * 12
    q = [1] * 12
    assert m.unchanged((v, q), [1.0000001] * 12, q)
    assert not m.unchanged((v, q), [1.01] + [1.0] * 11, q)
    assert not m.unchanged((v, [2] + [1] * 11), v, q)
    assert not m.unchanged(None, v, q)


# ── Countries, headings, NUTS ────────────────────────────────────────


def test_country_labels_lose_history_notes_but_keep_names():
    assert m.clean_country_label(
        "United States (incl. Navassa Island (part of 'UM') from 1995 -> 2000)"
    ) == "United States"
    assert m.clean_country_label("Russian Federation (Russia)") == \
        "Russian Federation (Russia)"
    assert m.clean_country_label("Ceuta (incl. Melilla 'XL' -> 1998)") == "Ceuta"


def test_cn_labels_keep_the_newest_vintage():
    raw = ("Petroleum oils (excl. crude); waste oils(2002-2500);"
           "Petroleum oils (excl. crude)(1988-2001)")
    assert m.current_cn_label(raw) == "Petroleum oils (excl. crude); waste oils"
    assert m.current_cn_label("MINERAL FUELS, MINERAL OILS") == "Mineral fuels, mineral oils"
    assert m.current_cn_label("Crude petroleum") == "Crude petroleum"


def test_a_reused_heading_names_what_it_meant_before_the_gap():
    """1990s flows under 8524 are records and tapes, not display modules."""
    raw = ("Flat panel display modules(2022-2500);"
           "Records, tapes and other recorded media(1988-2006)")
    assert m.current_cn_label(raw) == (
        "Flat panel display modules (from 2022; until 2006: "
        "Records, tapes and other recorded media)")


def test_parse_codelist_reads_english_names():
    xml = (b'<m:Structure xmlns:m="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message" '
           b'xmlns:s="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure" '
           b'xmlns:c="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common">'
           b'<s:Codelist id="CXT_FREE_ISO"><s:Code id="RU">'
           b'<c:Name xml:lang="de">Russland</c:Name>'
           b'<c:Name xml:lang="en">Russian Federation (Russia)</c:Name></s:Code>'
           b'<s:Code id="NA"><c:Name xml:lang="en">Namibia</c:Name></s:Code>'
           b'</s:Codelist></m:Structure>')
    assert comext_labels.parse_codelist(xml) == {"RU": "Russian Federation (Russia)",
                                     "NA": "Namibia"}


def test_taxonomy_emits_countries_headings_chapters_and_nuts_links():
    taxonomy = m.Taxonomy(
        countries={"GR": "Greece", "RU": "Russian Federation (Russia)",
                   "QS": "Stores and provisions"},
        cn={"27": "MINERAL FUELS", "2709": "Crude"},
        in_graph_countries={"RUS": "Russian Federation (Russia)"},
        nuts={"EL", "DE"})
    log = FakeLog()
    counts = m.emit_taxonomy(log, taxonomy, {"GRC", "RUS", "QS"}, {"2709"})
    assert counts == {"countries": 2, "hs_codes": 2, "nuts_links": 1}
    by_code = {e[3].get("code"): e[3] for e in log.events
               if e[0] == "UpsertTaxonomyCode"}
    assert by_code["GRC"]["description"] == "EU member state"
    assert by_code["GRC"]["label"] == "Greece"
    assert "not a country" in by_code["QS"]["description"]
    assert by_code["2709"]["parent_code"] == "27"
    assert by_code["2709"]["level"] == 1
    assert by_code["27"]["label"] == "Mineral fuels"
    assert by_code["27"]["level"] == 0
    link = next(e for e in log.events if e[0] == "UpsertRelationship")
    # Greece is GRC in the graph and EL in NUTS. The event IRI is not the
    # Country's own, so Virtuoso's subject wipe cannot take its labels.
    assert link[3]["src_iri"] == "http://data.fontem.eu/id/Country/GRC"
    assert link[3]["dst_iri"] == "http://data.fontem.eu/id/Nuts/EL"
    assert link[1] == "http://data.fontem.eu/id/Country/GRC/nuts"
    assert log.events.index(link) > max(
        log.events.index(e) for e in log.events if e[0] == "UpsertTaxonomyCode")


def test_former_countries_are_named_and_described_as_such():
    taxonomy = m.Taxonomy(countries={
        "SU": "Soviet Union",
        "CS": "Serbia and Montenegro(2004-2005);Czechoslovakia(1976-1992)",
        "YU": "Yugoslavia (incl. Bosnia and Herzegovina 'BA', Croatia 'HR', "
              "Slovenia 'SI' -> 1991; incl. North Macedonia 'MK' -> 1992)"})
    log = FakeLog()
    m.emit_taxonomy(log, taxonomy, {"SUN", "CSK", "SCG", "YUG"}, set())
    by_code = {e[3]["code"]: e[3] for e in log.events}
    assert {c: by_code[c]["label"] for c in by_code} == {
        "SUN": "Soviet Union", "CSK": "Czechoslovakia",
        "SCG": "Serbia and Montenegro", "YUG": "Yugoslavia"}
    assert all("Former country" in e["description"] for e in by_code.values())


def test_taxonomy_already_in_the_graph_emits_nothing():
    taxonomy = m.Taxonomy(countries={"DE": "Germany"}, cn={"27": "X", "2709": "Y"},
                          in_graph_countries={"DEU": "Germany"},
                          in_graph_hs={"27": "X", "2709": "Y"},
                          nuts={"DE"}, linked={"DEU"})
    log = FakeLog()
    assert m.emit_taxonomy(log, taxonomy, {"DEU"}, {"2709"}) == {
        "countries": 0, "hs_codes": 0, "nuts_links": 0}
    assert log.batches == 0


def test_a_relabelled_country_is_linked_to_nuts_again():
    taxonomy = m.Taxonomy(countries={"DE": "Germany"},
                          in_graph_countries={"DEU": "Deutschland"},
                          nuts={"DE"}, linked={"DEU"})
    log = FakeLog()
    assert m.emit_taxonomy(log, taxonomy, {"DEU"}, set())["nuts_links"] == 1


# ── API cross-check ──────────────────────────────────────────────────


def test_api_check_counts_mismatches_and_skips_unreachable_cells():
    table = _table()
    answers = {"2709": 10.0, "2711": 3.0}

    def fetch(reporter, partner, product, _flow, period):
        # The API speaks Eurostat's alpha-2, not the graph's alpha-3.
        assert (reporter, period) == ("HU", "2026-01")
        assert len(partner) == 2
        return answers[product]
    checked, bad = m.verify_against_api(table, 2026, 1, 2, fetch=fetch)
    assert checked == 2
    assert len(bad) == 1
    assert "HUN-NOR-2711-import" in bad[0]

    def down(*_a):
        raise m.httpx.ConnectError("down")
    assert m.verify_against_api(table, 2026, 1, 2, fetch=down) == (0, [])


def test_api_check_skips_partners_a_retired_code_was_folded_into():
    """In 2008 Montenegro was both XM and ME; the API knows ME only, so its
    figure would be part of ours."""
    jun = m.aggregate_month(_csv(_with_totals([
        ("IT", "XM", "27101943", 2, 1, 5.0, 2),
        ("IT", "ME", "27101943", 2, 1, 7.0, 3),
    ]), "200806"), "2008-06")
    table = m.year_table({6: jun})
    assert m.verify_against_api(table, 2008, 6, 4, fetch=lambda *a: 7.0) == (0, [])


# ── main ─────────────────────────────────────────────────────────────


@pytest.fixture
def wired(monkeypatch, tmp_path):
    graph = FakeGraph(nuts={"HU"})
    log = FakeLog()

    class _Resp:
        text = LISTING

        def raise_for_status(self):
            pass

    def fetch_month(period, workdir):
        path = workdir / f"{period}.dat"
        rows = _with_totals([("HU", "RU", "27090090", 1, 1, 94203460.75, 198022000)])
        path.write_text(_csv(rows, period.replace("-", "")).getvalue())
        return path

    monkeypatch.setattr(m, "get_with_retry", lambda *a, **k: _Resp())
    monkeypatch.setattr(m, "fetch_month", fetch_month)
    monkeypatch.setattr(m, "fetch_codelist", lambda name: {
        "CXT_FREE_ISO": {"HU": "Hungary", "RU": "Russian Federation (Russia)"},
        "CXT_NC": {"27": "MINERAL FUELS", "2709": "Crude"}}[name])
    monkeypatch.setattr(m, "api_value", lambda *a: 94203460.75)
    monkeypatch.setattr(m.GraphDatabase, "driver", lambda *a, **k: type(
        "D", (), {"close": lambda self: None})())
    monkeypatch.setattr(m, "Graph", lambda driver: graph)
    monkeypatch.setattr(m.EventLog, "from_env", classmethod(lambda cls: log))
    monkeypatch.setenv("NEO4J_URI", "bolt://x")
    monkeypatch.setenv("NEO4J_PASSWORD", "x")
    return graph, log, tmp_path


def test_main_loads_the_window_and_moves_the_watermark(wired, monkeypatch):
    graph, log, tmp = wired
    monkeypatch.setattr(m, "_today", lambda: dt.date(2026, 10, 26))
    assert m.main(["--since", "2026-01", "--workdir", str(tmp)]) == 0
    assert graph.saved == m.parse_listing(LISTING)
    flows = [e for e in log.events if e[0] == "UpsertTradeFlow"]
    assert len(flows) == 1
    assert flows[0][3]["monthly_quantity_kg"][6:8] == [198022000, 198022000]
    assert "latest=2026-08" in m.LAST_SUMMARY
    assert "mismatches=0" in m.LAST_SUMMARY


def test_main_reads_the_historical_listing_and_loads_newest_year_first(
        wired, monkeypatch):
    graph, log, tmp = wired
    historical = "<table>" + "".join(
        _listing_row(f"full{y}12.7z", 1000, "21/03/2022 11:20:46")
        for y in (1990, 2001)) + "</table>"
    current = "<table>" + _listing_row(
        "full_v2_202608.7z", 2000, "20/10/2026 16:03:31") + "</table>"

    class _Resp:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    def listing(url, **_k):
        return _Resp(historical if m.HISTORICAL_DIR in url else current)

    def fetch_month(period, workdir):
        path = workdir / f"{period}.dat"
        rows = _with_totals([("DE", "SU" if period < "1992" else "RU",
                              "27090090", 1, 1, 5.0, 10)])
        csv = (_historical_csv(rows, period.replace("-", ""))
               if period < "2002" else _csv(rows, period.replace("-", "")))
        path.write_text(csv.getvalue())
        return path

    monkeypatch.setattr(m, "get_with_retry", listing)
    monkeypatch.setattr(m, "fetch_month", fetch_month)
    monkeypatch.setattr(m, "api_value", lambda *a: 5.0)
    monkeypatch.setattr(m, "_today", lambda: dt.date(2026, 10, 26))
    assert m.main(["--since", "1988-01", "--workdir", str(tmp)]) == 0
    flows = [e[3] for e in log.events if e[0] == "UpsertTradeFlow"]
    assert [(f["year"], f["partner"]) for f in flows] == [
        (2026, "RUS"), (2001, "RUS"), (1990, "SUN")]
    assert set(graph.saved) == {"1990-12", "2001-12", "2026-08"}


def test_an_empty_historical_listing_fails_the_run(wired, monkeypatch):
    _graph, _log, tmp = wired

    class _Resp:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    monkeypatch.setattr(m, "get_with_retry", lambda url, **_k: _Resp(
        "<table></table>" if m.HISTORICAL_DIR in url else LISTING))
    assert m.main(["--since", "1988-01", "--workdir", str(tmp)]) == 1


def test_main_fails_when_the_newest_month_is_too_old(wired, monkeypatch):
    _graph, _log, tmp = wired
    monkeypatch.setattr(m, "_today", lambda: dt.date(2027, 3, 1))
    assert m.main(["--since", "2026-01", "--workdir", str(tmp)]) == 3


def test_main_dry_run_moves_nothing(wired):
    graph, log, tmp = wired
    assert m.main(["--since", "2026-01", "--dry-run", "--workdir", str(tmp)]) == 0
    assert graph.saved is None
    assert log.events == []
