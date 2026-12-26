"""A contract Portugal's register (BASE) also publishes is listed at the
register's price, as its page shows it (_value_quality, point 4): the rows
query reads register_value_eur first, sorts on that figure, and a row priced
by the register drops TED's marks about its own value."""
# pylint: disable=protected-access
from src.data.graph.contract_framework import framework_siblings
from src.api.routers import sitemap_entities

from .test_contract_list_grain import _company_source, _queries
from .test_contract_supplier_withheld import _authority_row, _authority_source

PRICE = "coalesce(ct.register_value_eur, ct.value_eur) AS value_eur"


def test_both_lists_read_the_registers_price_first():
    src, session = _authority_source([])
    src.get_authority_contracts("auth-1", sort="value_desc")
    rows_query = _queries(session)[1]
    assert PRICE in rows_query
    assert "ct.register_value_eur AS register_value_eur" in rows_query
    # The sort is over the alias, so it orders by the figure the row shows.
    assert "ORDER BY value_eur IS NULL, value_eur DESC" in rows_query

    src, session = _company_source([])
    src.get_company_contracts("gmr-1")
    assert PRICE in _queries(session)[1]


def test_a_row_the_register_prices_drops_teds_value_marks():
    priced = _authority_row(notice_id="1-2026", value_eur=1000.0, register_value_eur=1000.0,
                            value_low_confidence=True, value_quality_flag="scale_suspect")
    own = _authority_row(notice_id="2-2026", value_low_confidence=True)
    src, _ = _authority_source([priced, own])
    rows = src.get_authority_contracts("auth-1")["contracts"]
    assert (rows[0]["value_eur"], rows[0]["value_low_confidence"],
            rows[0]["value_quality_flag"], rows[0]["value_currency"]) == (1000.0, None, None, None)
    assert rows[1]["value_low_confidence"] is True
    assert rows[1]["value_currency"] == "EUR"


def test_framework_siblings_and_the_sitemap_rank_read_it_too():
    assert "coalesce(c.register_value_eur, c.value_eur)" in sitemap_entities._TOP_AUTHORITIES
    calls = []

    class _Session:
        def run(self, query, **_):
            calls.append(query)

            class _R:
                def data(self):
                    return []

                def single(self):
                    return {"sibling_count": 0}
            return _R()

    framework_siblings(_Session(), "fw-1", {"contract_key": "k", "ted_notice_id": "1-2026"}, "en")
    assert any("coalesce(s.register_value_eur, s.value_eur) AS value_eur" in q for q in calls)
