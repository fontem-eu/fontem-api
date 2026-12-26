"""The home page's figures strip, from the graph: contracts per day and the
newest day's biggest (GraphContractSource.get_daily_figures).

The session is scripted (no Neo4j here); what is pinned is the reading of
the two answers and the window each read is bounded to. The queries were
checked against the non-prod and prod graphs with PROFILE: a range seek on
Contract.publication_date, no label scan.
"""
# `_neo4j` is the attribute the source mounts; swapping its session is how
# these tests script the graph's answers.
# pylint: disable=protected-access
from __future__ import annotations

from unittest.mock import MagicMock

from src.data.graph.graph_contract_source import GraphContractSource

DAYS = [
    {"date": "2026-12-04", "contracts": 1657, "value_eur": 7.63e9, "countries": 31},
    {"date": "2026-12-03", "contracts": 1787, "value_eur": 5.34e9, "countries": 29},
]
BIGGEST = {
    "ted_notice_id": "9a381e41", "contract_key": "fd70b466", "title": "Cable link",
    "title_original": "Καλωδιακή σύνδεση", "value_eur": 1.483e9, "country": "GRC",
    "authority": "ADMIE",
}


def _source(*answers):
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    session.run.side_effect = [MagicMock(data=MagicMock(return_value=a)) for a in answers]
    src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)
    return src, session


def test_days_newest_first_and_the_newest_days_biggest():
    src, session = _source(DAYS, [BIGGEST])
    got = src.get_daily_figures("2026-11-29", "2026-12-06", lang="pt")
    assert got == {"days": DAYS, "biggest": BIGGEST}
    first, second = session.run.call_args_list
    assert first.kwargs == {"since": "2026-11-29", "until": "2026-12-06"}
    # The biggest is looked for on the newest day with publications only.
    assert second.kwargs == {"day": "2026-12-04", "next": "2026-12-05"}
    # In the reader's language, with the stored original beside it.
    assert "title_pt" in second.args[0]
    assert "name_pt" in second.args[0]


def test_a_window_with_no_publication_has_no_biggest_to_look_for():
    src, session = _source([])
    assert src.get_daily_figures("2026-11-29", "2026-12-06") == {"days": [], "biggest": None}
    assert session.run.call_count == 1


def test_a_day_whose_contracts_have_no_trusted_value_has_no_biggest():
    src, _ = _source(DAYS, [])
    assert src.get_daily_figures("2026-11-29", "2026-12-06")["biggest"] is None


def test_the_last_day_of_a_month_runs_into_the_next():
    src, session = _source([{**DAYS[0], "date": "2026-11-30"}], [BIGGEST])
    src.get_daily_figures("2026-11-24", "2026-12-01")
    assert session.run.call_args_list[1].kwargs == {"day": "2026-11-30", "next": "2026-12-01"}
