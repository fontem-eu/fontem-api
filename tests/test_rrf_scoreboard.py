"""The Scoreboard export without a browser: the Qlik engine conversation.

The calls and their order are the page's own (scripts/qlik_engine_api.js,
scripts/classes/exportButton.js); a live run on 2026-11-22 returned the same
2,707 rows as the button's file.
"""
# pylint: disable=missing-function-docstring,missing-class-docstring,too-few-public-methods
from __future__ import annotations

import json

import httpx
import pytest

from src.etl import rrf_scoreboard as sb

XLSX = b"PK\x03\x04 a zip"


def _http(token="tok", download=XLSX, status=200):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/hub"):
            return httpx.Response(200, headers={"set-cookie": "X-Qlik-Public-Session=s1; Path=/"})
        if request.url.path.endswith("/qps/csrftoken"):
            return httpx.Response(204, headers={"qlik-csrf-token": token} if token else {})
        if "/tempcontent/" in request.url.path:
            return httpx.Response(status, content=download)
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


class _Socket:
    """Answers OpenDoc, CreateSessionObject and ExportData like the engine,
    with an unsolicited notice first, as the real engine sends."""

    def __init__(self, export_result=None, error_on=None):
        self.sent = []
        self._queue = [json.dumps({"jsonrpc": "2.0", "method": "OnConnected",
                                   "params": {"qSessionState": "SESSION_CREATED"}})]
        self._export = export_result or {"qUrl": "/tempcontent/a/b.xlsx?serverNodeId=n"}
        self._error_on = error_on

    def send(self, text):
        msg = json.loads(text)
        self.sent.append(msg)
        if msg["method"] == self._error_on:
            self._queue.append(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                           "error": {"code": 2, "message": "nope"}}))
            return
        result = {
            "OpenDoc": {"qReturn": {"qHandle": 1}},
            "CreateSessionObject": {"qReturn": {"qHandle": 2}},
            "ExportData": self._export,
        }[msg["method"]]
        self._queue.append(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}))

    def recv(self, timeout=None):  # pylint: disable=unused-argument
        return self._queue.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _connect(socket, seen_urls):
    def connect(url, **kwargs):
        seen_urls.append((url, kwargs))
        return socket
    return connect


def test_the_export_is_the_buttons_three_steps(tmp_path):
    client, seen = _http()
    socket, urls = _Socket(), []
    out = sb.fetch_export(tmp_path / "x.xlsx", client=client, connect=_connect(socket, urls))
    assert out.read_bytes() == XLSX
    assert [m["method"] for m in socket.sent] == ["OpenDoc", "CreateSessionObject", "ExportData"]
    assert socket.sent[0]["params"] == [sb.APP_ID]
    assert socket.sent[1]["handle"] == 1
    assert socket.sent[1]["params"] == [sb.TABLE_DEF]
    assert socket.sent[2]["handle"] == 2
    assert socket.sent[2]["params"] == sb.EXPORT_PARAMS
    url, kwargs = urls[0]
    assert url.startswith("wss://dashboard.tech.ec.europa.eu/")
    assert "qlik-csrf-token=tok" in url
    assert "X-Qlik-Public-Session=s1" in kwargs["additional_headers"]["Cookie"]
    assert seen[1].headers["X-Qlik-Xrfkey"]


def test_the_table_definition_keeps_the_pages_columns():
    labels = [d["qDef"].get("qFieldLabels", d["qDef"]["qFieldDefs"])[0]
              for d in sb.TABLE_DEF["qHyperCubeDef"]["qDimensions"]]
    labels += [m["qDef"]["qLabel"] for m in sb.TABLE_DEF["qHyperCubeDef"]["qMeasures"]]
    assert labels == ["Country", "Recipient", "Associated measure(s)",
                      "Identification number <br/>(for legal persons)", "Amounts (€)",
                      "Recipient List Measure Descriptions"]


def test_no_csrf_token_fails_before_the_socket(tmp_path):
    client, _ = _http(token=None)
    with pytest.raises(sb.ExportError, match="csrf"):
        sb.fetch_export(tmp_path / "x.xlsx", client=client,
                        connect=lambda *a, **k: pytest.fail("no socket without a token"))


def test_an_engine_error_is_raised(tmp_path):
    client, _ = _http()
    connect = _connect(_Socket(error_on="CreateSessionObject"), [])
    with pytest.raises(sb.ExportError, match="CreateSessionObject"):
        sb.fetch_export(tmp_path / "x.xlsx", client=client, connect=connect)


def test_a_download_that_is_not_an_xlsx_is_refused(tmp_path):
    client, _ = _http(download=b"<html>maintenance</html>")
    connect = _connect(_Socket(), [])
    with pytest.raises(sb.ExportError, match="not an xlsx"):
        sb.fetch_export(tmp_path / "x.xlsx", client=client, connect=connect)
    assert not (tmp_path / "x.xlsx").exists()


def test_no_qurl_is_an_error(tmp_path):
    client, _ = _http()
    connect = _connect(_Socket(export_result={"qWarnings": []}), [])
    with pytest.raises(sb.ExportError, match="qUrl"):
        sb.fetch_export(tmp_path / "x.xlsx", client=client, connect=connect)


def test_fingerprint_ignores_blank_rows_and_sees_any_cell():
    rows = [("Country", "Recipient"), ("Malta", "Enemalta"), (None, None)]
    assert sb.fingerprint(rows) == sb.fingerprint(rows[:2])
    assert sb.fingerprint(rows) != sb.fingerprint([("Country", "Recipient"),
                                                    ("Malta", "Enemalta plc")])
    assert sb.fingerprint([("1",)]) == sb.fingerprint([(1,)])  # cell text, not type
