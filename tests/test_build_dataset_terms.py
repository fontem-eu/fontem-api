"""The data-set labels in 24 languages (src/etl/build_dataset_terms.py).

The service translating them refuses work once its daily limit is spent, and
on 2026-12-18 a run that lost its connection after several batches had
written nothing: the file was written once, at the end.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import json

import httpx
import pytest

from src.etl import build_dataset_terms as builder

ROWS = [{"code": "crim", "label": "Recorded offences", "theme": "crime", "dim_labels": {}},
        {"code": "apro", "label": "Crop production", "theme": "agriculture", "dim_labels": {}},
        {"code": "demo", "label": "Population", "theme": "population", "dim_labels": {}}]


class _Service:
    """The linguistics service: a job answers at once, in Portuguese and
    German; from the `refuse_from`-th job on it answers 429."""

    def __init__(self, refuse_from: int | None = None) -> None:
        self.jobs: list[list[dict]] = []
        self.refuse_from = refuse_from

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            if self.refuse_from is not None and len(self.jobs) + 1 >= self.refuse_from:
                return httpx.Response(429, json={"detail": "daily cap $3.00 would be exceeded"})
            self.jobs.append(json.loads(request.content)["items"])
            return httpx.Response(200, json={"job_id": str(len(self.jobs)), "status": "queued"})
        items = self.jobs[int(request.url.path.rsplit("/", 1)[-1]) - 1]
        return httpx.Response(200, json={"job_id": "x", "status": "completed", "cost_usd": 0.001,
                                         "results": [_answer(item) for item in items]})


def _answer(item: dict) -> dict:
    subject, colon, label = item["text"].rpartition(":")
    said = f"{subject}: [{label.strip()}]" if colon else f"[{item['text']}]"
    return {"id": item["id"], "translations": {"pt": f"pt {said}", "de": f"de {said}"}}


@pytest.fixture()
def run(tmp_path, monkeypatch):
    terms = tmp_path / "dataset_terms_i18n.json"
    monkeypatch.setattr(builder, "TERMS", terms)
    monkeypatch.setattr(builder, "BATCH", 1)
    monkeypatch.setattr(builder, "POLL_S", 0.0)
    monkeypatch.setattr(builder, "catalogue", lambda dsn: ROWS)
    monkeypatch.setattr(builder, "subject_labels", lambda row: [])
    monkeypatch.setenv("STATS_DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("LINGUISTICS_URL", "http://linguistics")
    monkeypatch.setattr("sys.argv", ["build_dataset_terms"])

    real = httpx.Client

    def go(service: _Service) -> dict:
        def client(**kwargs):
            return real(transport=httpx.MockTransport(service), **kwargs)
        monkeypatch.setattr(builder.httpx, "Client", client)
        builder.main()
        return json.loads(terms.read_text("utf-8")) if terms.exists() else {}
    return go


def test_every_label_is_written_in_each_language_the_service_answered(run):
    found = run(_Service())
    assert set(found) == {"Recorded offences", "Crop production", "Population"}
    assert found["Population"] == {"de": "de [Population]", "pt": "pt [Population]"}


def test_a_refusal_stops_the_run_and_keeps_what_came_before(run):
    service = _Service(refuse_from=3)
    found = run(service)
    assert len(service.jobs) == 2
    assert set(found) == {"Recorded offences", "Crop production"}


def test_a_rerun_sends_only_what_is_still_missing(run):
    run(_Service(refuse_from=2))
    service = _Service()
    found = run(service)
    assert [[i["text"] for i in job] for job in service.jobs] == [["Crop production"],
                                                                 ["Population"]]
    assert len(found) == 3


def test_a_label_is_kept_from_the_answer_about_its_data_set():
    """"Rape" alone came back as the oilseed crop: a label goes out after its
    data set's name, and only the part after the colon is kept."""
    asked = "Recorded offences: Rape"
    assert builder.label_of("Rape", asked, "Infractions enregistrées : Viol") == "Viol"
    assert builder.label_of("Rape", asked, "Viol") is None
    assert builder.label_of("Population", "Population", " População ") == "População"
