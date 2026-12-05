"""The source catalogue, built: src/catalogue/sources.yaml merged with each
loader's own DataDescription and with when it last loaded.

Pure functions, no I/O beyond reading the YAML: load_source_catalogue feeds
them the environment's last successful runs and emits the result, and the
tests check the result without a database.

A loaded source's name, summary, theme, publisher, url and licence come from
its producer's DataDescription (its first reference), so the catalogue cannot
drift from what the loader says about itself; the YAML adds only what the
loader does not know (its scope, category and country, its CronJobs, the
source_dataset values its data carries) and may override a field.

Status of a producer's source, per environment:
  * a successful run of any of its CronJobs  -> loaded, dated
  * none (the loader exists, has not run)    -> planned, with a note
  * status given in the YAML                 -> that (sources no CronJob
    refreshes, such as reference lists loaded once)
"""
from __future__ import annotations

import pathlib
from dataclasses import dataclass, field
from typing import Any

import yaml

from src.etl.other_sources import OTHER_SOURCES
from src.etl.registry import discover

PATH = pathlib.Path(__file__).with_name("sources.yaml")

#: The fields a catalogue entry may carry (UpsertDataSource's).
FIELDS = ("source_id", "name", "scope", "status", "status_note", "country", "theme",
          "summary", "publisher", "url", "licence", "access", "update_freq", "producer",
          "cronjobs", "dataset_keys", "issue", "last_loaded_at", "category")

NOT_RUN_NOTE = ("The platform has a loader for it, but it has not run in this environment "
                "yet.")


@dataclass
class Catalogue:
    """Categories and sources, ready to emit."""
    categories: list[dict[str, Any]]
    sources: list[dict[str, Any]]
    by_id: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self):
        self.by_id = {s["source_id"]: s for s in self.sources}


def read(path: pathlib.Path | None = None) -> dict[str, Any]:
    """The curated file, parsed."""
    with open(path or PATH, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    raw.setdefault("not_sources", [])
    return raw


def _clean(entry: dict[str, Any]) -> dict[str, Any]:
    """Only the catalogue's fields, with empty values dropped."""
    return {k: entry[k] for k in FIELDS if entry.get(k) not in (None, "", [], ())}


def _from_description(producer: str, overlay: dict[str, Any], described,
                      last_success: dict[str, str]) -> dict[str, Any]:
    ref = described.references[0] if described.references else {}
    entry: dict[str, Any] = {
        "name": described.label, "summary": described.summary, "theme": described.theme,
        "update_freq": described.update_freq or None, "publisher": ref.get("publisher"),
        "url": ref.get("url"), "licence": ref.get("licence"), "producer": producer,
    }
    entry.update(overlay)
    runs = [last_success[c] for c in overlay.get("cronjobs", ()) if c in last_success]
    if runs:
        entry["last_loaded_at"] = max(runs)
    if "status" not in overlay:
        entry["status"] = "loaded" if runs else "planned"
        if not runs:
            entry["status_note"] = NOT_RUN_NOTE
    return entry


def build(raw: dict[str, Any], last_success: dict[str, str] | None = None) -> Catalogue:
    """The catalogue for one environment. ``last_success`` maps a CronJob
    name to when its last successful run finished (ISO 8601)."""
    last_success = last_success or {}
    described = {d.producer: d for d in (*discover(), *OTHER_SOURCES)}
    sources = []
    for producer, overlay in raw["loaded"].items():
        if producer not in described:
            continue  # the tests fail this; the job keeps the rest
        sources.append(_clean(_from_description(producer, overlay, described[producer],
                                                last_success)))
    sources += [_clean(entry) for entry in raw["sources"]]
    categories = [{"category_id": c["id"], "name": c["name"],
                   "description": " ".join(c.get("description", "").split()) or None,
                   "theme": c.get("theme")} for c in raw["categories"]]
    return Catalogue(categories=categories,
                     sources=sorted(sources, key=lambda s: (s["scope"], s.get("country", ""),
                                                            s["source_id"])))
