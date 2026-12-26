"""A service that goes away under the TED loader (2026-12-09, 2026-12-11).

While fontem-currency was unreachable the loader stored notices as having no
awarded value; while the consolidator was, it minted companies that exist.
Neither may happen: the notice waits, or the run fails.
"""
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import httpx
import pytest

from src.etl import _hooks, load_ted_contracts
from src.etl.ted_matcher import TedMatcher
from src.services.currency.client import CurrencyClient
from src.services.errors import ServiceError, ServiceUnavailable

from .test_load_ted_contracts import (
    _fx_svc, _mock_driver_and_session, _mock_log, _mock_matcher, _vendor_notice,
)

DAY = date(2026, 1, 1)
CURRENCY_CALLS = {
    "parse_value": ("1",),
    "resolve_currency": ("EUR",),
    "convert_detailed": (1, "EUR", DAY),
    "rates": ("GBP", DAY, DAY),
}


def _down(_request):
    raise httpx.ConnectError("Temporary failure in name resolution")


def _answers(status, body="{}"):
    return lambda _request: httpx.Response(status, text=body)


def _currency(handler, **kw):
    client = CurrencyClient(base_url="http://test", **kw)
    client._client = httpx.Client(  # pylint: disable=protected-access
        base_url="http://test", transport=httpx.MockTransport(handler))
    return client


# ── the clients ────────────────────────────────────────────────


@pytest.mark.parametrize("call", CURRENCY_CALLS)
@pytest.mark.parametrize("handler, error", [
    (_down, ServiceUnavailable),
    (_answers(503), ServiceUnavailable),
    (_answers(500), ServiceError),
    (_answers(200, "<html>"), ServiceError),
])
def test_strict_currency_client_raises(call, handler, error):
    method = getattr(_currency(handler, strict=True), call)
    with pytest.raises(ServiceError) as caught:
        method(*CURRENCY_CALLS[call])
    assert isinstance(caught.value, ServiceUnavailable) is (error is ServiceUnavailable)


def test_a_refused_amount_is_still_unknown():
    """A 4xx is an answer about the input, not an outage."""
    assert _currency(_answers(422), strict=True).parse_value("n/a") == (None, False)


def test_the_client_stays_lenient_by_default():
    assert _currency(_down).to_eur(1, "EUR", DAY) is None


@pytest.mark.parametrize("strict", [True, False])
def test_resolve_entity_raises_only_when_strict(strict):
    def ask():
        with httpx.Client(transport=httpx.MockTransport(_down)) as client:
            return _hooks.resolve_entity(
                entity_type="Company", name="Acme Holding", client=client, strict=strict)
    if strict:
        with pytest.raises(ServiceUnavailable):
            ask()
    else:
        assert ask() is None


def test_the_matcher_mints_nothing_while_the_resolver_is_down():
    session = MagicMock()
    session.run.return_value = []
    matcher = TedMatcher(session)
    with patch.object(_hooks.httpx, "Client",
                      return_value=_RealClient(transport=httpx.MockTransport(_down))):
        with pytest.raises(ServiceUnavailable):
            matcher.match_company("AGRICOLA CANAVESANA S.r.l.", "ITA")
        with pytest.raises(ServiceUnavailable):
            matcher.match_authority("Hessen Mobil Kassel", "DEU")
    assert matcher.stats.total == 0


_RealClient = httpx.Client


# ── the notice ─────────────────────────────────────────────────


class _Log:
    """An event log that keeps what its batches commit."""

    def __init__(self):
        self.open = False
        self.events = []
        self.waits = []

    @contextmanager
    def batch(self, *_args, **_kw):
        pending = []
        emit = MagicMock()
        emit.upsert.side_effect = lambda kind, **kw: pending.append((kind, kw["payload"]))
        self.open = True
        try:
            yield emit
            self.events += pending
        finally:
            self.open = False

    def kinds(self):
        return [kind for kind, _ in self.events]


@pytest.fixture(name="log")
def _log(monkeypatch):
    log = _Log()

    def sleep(seconds):
        assert not log.open, "waiting inside the batch holds its transaction open"
        log.waits.append(seconds)
    monkeypatch.setattr(load_ted_contracts.time, "sleep", sleep)
    monkeypatch.setattr(load_ted_contracts, "_should_ingest", lambda *_a, **_kw: True)
    return log


def _ctx(currency_svc):
    return load_ted_contracts.IngestContext(
        matcher=_mock_matcher("auth-1", "company-1"), currency_svc=currency_svc)


def _failing(error, times):
    """A currency service that fails ``times`` requests, then works."""
    svc = _fx_svc()
    svc.parse_value.side_effect = (
        [error] * times + [(Decimal("1000"), False)] * 50)
    return svc


def test_a_notice_waits_out_an_outage_and_keeps_its_value(log):
    svc = _failing(ServiceUnavailable("currency.parse_value: gone"), 3)
    out = load_ted_contracts.ingest_notice(_vendor_notice(), MagicMock(), log, _ctx(svc))
    assert out == "emitted"
    assert log.waits == [2, 4, 8]
    # One commit, with the parents the rolled-back attempts had emitted too.
    assert log.kinds() == ["UpsertAuthority", "UpsertCompany", "UpsertContract"]
    assert log.events[-1][1]["value_eur"] == 1000.0


def test_an_outage_past_the_patience_ends_the_run(log, monkeypatch):
    monkeypatch.setattr(load_ted_contracts, "_SERVICE_PATIENCE_S", 300)
    svc = _failing(ServiceUnavailable("currency.parse_value: gone"), 50)
    notice, session, ctx = _vendor_notice(), MagicMock(), _ctx(svc)
    with pytest.raises(ServiceUnavailable):
        load_ted_contracts.ingest_notice(notice, session, log, ctx)
    assert 300 <= sum(log.waits) <= 360
    assert max(log.waits) == 60
    assert not log.events


def test_a_notice_the_service_cannot_handle_fails_alone(log):
    ctx = _ctx(_failing(ServiceError("currency.parse_value: 500"), 4))
    with pytest.raises(ServiceError):
        load_ted_contracts.ingest_notice(_vendor_notice(), MagicMock(), log, ctx)
    assert log.waits == [2, 4, 8]
    assert not log.events
    # The next notice names the same buyer and winner, and writes both.
    load_ted_contracts.ingest_notice(_vendor_notice(), MagicMock(), log, ctx)
    assert log.kinds() == ["UpsertAuthority", "UpsertCompany", "UpsertContract"]
    # Once they are written, a third does not repeat them.
    load_ted_contracts.ingest_notice(_vendor_notice(), MagicMock(), log, ctx)
    assert log.kinds()[3:] == ["UpsertContract"]


# ── the runs ───────────────────────────────────────────────────


@pytest.fixture(name="outage")
def _outage(monkeypatch):
    monkeypatch.setattr(load_ted_contracts, "TedMatcher", MagicMock())
    monkeypatch.setattr(load_ted_contracts.TedRawStore, "from_env", lambda: None)
    monkeypatch.setattr(load_ted_contracts, "parse_notice_xml", lambda _xml: _vendor_notice())
    monkeypatch.setattr(load_ted_contracts.ted_search, "fetch_xml", lambda *_a, **_kw: b"")
    ingest = MagicMock(side_effect=ServiceUnavailable("currency.parse_value: gone"))
    monkeypatch.setattr(load_ted_contracts, "ingest_notice", ingest)
    return ingest


def test_an_outage_ends_an_archive_run(outage, monkeypatch):
    monkeypatch.setattr(load_ted_contracts, "stream_notices",
                        lambda _path: iter([_vendor_notice(), _vendor_notice()]))
    driver, log = _mock_driver_and_session()[0], _mock_log()[0]
    with pytest.raises(ServiceUnavailable):
        load_ted_contracts.load_contracts(driver, log, "/fake.tar.gz")
    assert outage.call_count == 1


def test_an_outage_ends_a_targeted_run(outage):
    driver, log = _mock_driver_and_session()[0], _mock_log()[0]
    with pytest.raises(ServiceUnavailable):
        load_ted_contracts.load_notices(driver, log, ["1-2026", "2-2026"])
    assert outage.call_count == 1


def test_an_outage_leaves_the_day_to_the_next_run(outage, monkeypatch):
    """Advancing past a half-loaded day would lose the rest of it."""
    outage.side_effect = ["emitted", ServiceUnavailable("currency.parse_value: gone")]
    record = {"notice-identifier": "n", "publication-number": "1-2026",
              "links": {"xml": {"MUL": "https://ted/x.xml"}}}
    monkeypatch.setattr(load_ted_contracts, "_should_ingest", lambda *_a, **_kw: True)
    monkeypatch.setattr(load_ted_contracts.ted_search, "search_day",
                        lambda *_a, **_kw: iter([record, record]))
    advance = MagicMock()
    monkeypatch.setattr(load_ted_contracts, "_advance_watermark", advance)
    driver, log = _mock_driver_and_session()[0], _mock_log()[0]
    with pytest.raises(ServiceUnavailable):
        load_ted_contracts.load_contracts_incremental(driver, log, DAY, DAY)
    advance.assert_not_called()


def test_the_loader_asks_for_the_strict_client(monkeypatch):
    client = MagicMock(side_effect=RuntimeError("far enough"))
    monkeypatch.setattr(load_ted_contracts, "CurrencyClient", client)
    with pytest.raises(RuntimeError, match="far enough"):
        load_ted_contracts.main([])
    assert client.call_args.kwargs["strict"] is True
