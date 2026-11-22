"""The Recovery and Resilience Scoreboard's top-100 table, fetched without a browser.

The Scoreboard page (``disbursements.html?table=finalRecipientByCountry``)
draws its "100 largest final recipients" table from a public Qlik Sense
app, and its "Export all" button is three calls against that app's engine
(``scripts/qlik_engine_api.js`` and ``scripts/classes/exportButton.js`` on
the page):

  1. a session cookie from ``/hub`` and a CSRF token from ``/qps/csrftoken``;
  2. over the engine websocket: ``OpenDoc`` the app, ``CreateSessionObject``
     with the table's hypercube definition, ``ExportData`` as OOXML;
  3. a GET of the returned ``qUrl``, which is the XLSX.

Doing the same from Python gives the file the button gives (same rows,
same columns; only the zip timestamps differ), so the monthly CronJob runs
in the ordinary ETL image: no headless browser, no extra image to clear
admission. ``scripts/rrf_top100_export.cjs`` (Playwright, clicks the
button) stays as the manual fallback if the Commission changes the page.

``TABLE_DEF`` mirrors ``top100finalRecipientsTableDef`` in the page's
``scripts/genericObjects/disbursementsTableDef.js``. If the export comes
back with other columns, the loader's header check fails loudly instead
of loading a shifted file.
"""
from __future__ import annotations

import hashlib
import json
import logging
import pathlib
import secrets

import httpx

logger = logging.getLogger(__name__)

SERVER = "https://dashboard.tech.ec.europa.eu/qs_digit_dashboard_mt/public"
APP_ID = "67047f98-760d-49e0-b6a9-31b7b2a66fb1"
PAGE = ("https://ec.europa.eu/economy_finance/recovery-and-resilience-scoreboard/"
        "disbursements.html?table=finalRecipientByCountry")

TABLE_DEF: dict = {
    "qInfo": {"qType": "top100finalRecipientsTableDef"},
    "qHyperCubeDef": {
        "qDimensions": [
            {"qDef": {"qFieldDefs": ["Country"], "qSortCriterias": [{"qSortByAscii": 1}]}},
            {"qDef": {"qFieldDefs": ["=[Recipient]"], "qFieldLabels": ["Recipient"]},
             "qNullSuppression": True},
            {"qDef": {"qFieldDefs": [
                "='• ' & Replace([Recipient List Measures], chr(10), chr(10) & '• ')"],
                "qFieldLabels": ["Associated measure(s)"]}},
            {"qDef": {"qFieldDefs": ["=[Recipient VAT Number]"],
                      "qFieldLabels": ["Identification number <br/>(for legal persons)"]}},
        ],
        "qMeasures": [
            {"qDef": {"qDef": "=Sum([Recipient Total Received Amount])",
                      "qLabel": "Amounts (€)"}},
            {"qDef": {"qDef": "=Only([Recipient List Measure Descriptions])",
                      "qLabel": "Recipient List Measure Descriptions"}},
        ],
        "qColumnOrder": [0, 1, 3, 2, 4],
    },
}

EXPORT_PARAMS = {"qFileType": "OOXML", "qPath": "/qHyperCubeDef", "qExportState": "A"}


class ExportError(RuntimeError):
    """The Scoreboard did not hand over the table."""


def _rpc(ws, state: dict, method: str, handle: int, params) -> dict:
    """One JSON-RPC call on the engine socket; skips the engine's own notices."""
    state["id"] += 1
    ws.send(json.dumps({"jsonrpc": "2.0", "id": state["id"], "method": method,
                        "handle": handle, "params": params}))
    while True:
        message = json.loads(ws.recv(timeout=state["timeout"]))
        if message.get("id") != state["id"]:
            continue  # OnConnected and change notices carry no id of ours
        if "error" in message:
            raise ExportError(f"{method}: {message['error']}")
        return message["result"]


def fetch_export(dest: pathlib.Path, *, timeout: float = 120.0,
                 client: httpx.Client | None = None, connect=None) -> pathlib.Path:
    """Export the table to ``dest`` and return it.

    ``client`` and ``connect`` (a websocket connect callable) are seams for
    tests; production uses httpx and websockets' sync client.
    """
    if connect is None:
        from websockets.sync.client import connect  # pylint: disable=import-outside-toplevel
    own_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=timeout)
    try:
        http.get(f"{SERVER}/hub")
        token = http.get(f"{SERVER}/qps/csrftoken",
                         headers={"X-Qlik-Xrfkey": secrets.token_hex(8).upper()}
                         ).headers.get("qlik-csrf-token")
        if not token:
            raise ExportError("no qlik-csrf-token from /qps/csrftoken")
        cookie = "; ".join(f"{k}={v}" for k, v in http.cookies.items())
        url = (SERVER.replace("https://", "wss://")
               + f"/app/{APP_ID}/engineData?qlik-csrf-token={token}")
        with connect(url, additional_headers={"Cookie": cookie}, max_size=None,
                     open_timeout=timeout) as ws:
            state = {"id": 0, "timeout": timeout}
            app = _rpc(ws, state, "OpenDoc", -1, [APP_ID])["qReturn"]["qHandle"]
            table = _rpc(ws, state, "CreateSessionObject", app, [TABLE_DEF])["qReturn"]["qHandle"]
            q_url = _rpc(ws, state, "ExportData", table, EXPORT_PARAMS).get("qUrl")
        if not q_url:
            raise ExportError("ExportData returned no qUrl")
        response = http.get(SERVER + q_url)
        response.raise_for_status()
        if not response.content.startswith(b"PK"):
            raise ExportError(f"download is not an xlsx ({response.headers.get('content-type')})")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(response.content)
        logger.info("exported the Scoreboard table: %s (%d bytes)", dest, len(response.content))
        return dest
    finally:
        if own_client:
            http.close()


def fingerprint(rows: list[tuple]) -> str:
    """A content hash of a sheet's rows. Two exports of the same table differ
    in their zip timestamps, so file hashes cannot tell "changed" apart."""
    digest = hashlib.sha256()
    for row in rows:
        if any(cell is not None for cell in row):
            digest.update(json.dumps([None if c is None else str(c) for c in row],
                                     ensure_ascii=False).encode())
            digest.update(b"\n")
    return digest.hexdigest()
