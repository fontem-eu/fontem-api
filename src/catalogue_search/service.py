"""The catalogue index for the running API: built from what the API itself
declares, kept for a while, and embedded through fontem-linguistics.

The entries come from the places that already know: each producer's own
DESCRIPTION (src.etl.registry), the statistics store's data set table (each data
set described as this code's seed list has it: the store's copy is refreshed only
by the next sync), and the documentation manifest. Built on first use and rebuilt
after REFRESH_S, so a new data set is found within hours without a deploy.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

import httpx

from src.catalogue_search.index import CatalogueIndex, Embed, dataset_entry, doc_entry, source_entry
from src.catalogue_search.thesaurus import load
from src.etl.other_sources import OTHER_SOURCES
from src.etl.registry import discover
from src.stats_etl.datasets import SEED_DATASETS

logger = logging.getLogger(__name__)

REFRESH_S = 6 * 3600
MANIFEST = Path(__file__).resolve().parent.parent / "docs" / "manifest.json"
#: The service takes at most 256 texts per call.
EMBED_BATCH = 256
_SEEDS = {seed.code: seed for seed in SEED_DATASETS}


def linguistics_embedder(base_url: str, timeout: float = 3.0) -> Embed:
    """LaBSE vectors from fontem-linguistics, the model the ask router uses."""
    url = base_url.rstrip("/") + "/embed_batch"

    def embed(texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        # The entries' first embedding is a few hundred texts on a cold service.
        patient = timeout if len(texts) == 1 else 60.0
        with httpx.Client(timeout=patient) as client:
            for start in range(0, len(texts), EMBED_BATCH):
                resp = client.post(url, json={"texts": texts[start:start + EMBED_BATCH],
                                              "backend": "labse-local"})
                resp.raise_for_status()
                out += [r["vector"] for r in resp.json()["results"]]
        return out
    return embed


def _docs() -> list[dict]:
    try:
        return json.loads(MANIFEST.read_text(encoding="utf-8")).get("articles", [])
    except (OSError, ValueError):
        return []


def build(stats_source, embed: Embed | None) -> CatalogueIndex:
    """Every source, data set and article, as one index."""
    # The graph's producers, and the other sources that name a store to query
    # (Wikidata); the rest of OTHER_SOURCES are credited, not queried.
    entries = [source_entry(d.as_dict())
               for d in (*discover(), *(o for o in OTHER_SOURCES if o.store))]
    if stats_source is not None and getattr(stats_source, "configured", False):
        try:
            entries += [dataset_entry(_as_described(row))
                        for row in stats_source.list_datasets()
                        if row.get("enabled", True) and row.get("code")]
        except Exception as exc:  # pylint: disable=broad-except
            # The graph's sources still answer; half a catalogue beats an error.
            logger.warning("catalogue search: statistics catalogue unavailable (%s)",
                           type(exc).__name__)
    entries += [doc_entry(a) for a in _docs() if a.get("id")]
    return CatalogueIndex(entries, load(), embed)


def _as_described(row: dict) -> dict:
    """A data set's row with the label and notes the code gives it."""
    seed = _SEEDS.get(row["code"])
    if seed is None:
        return row
    return {**row, "label": seed.label or row.get("label"),
            "notes": seed.notes or row.get("notes")}


class CatalogueSearch:  # pylint: disable=too-few-public-methods
    """The index, rebuilt every REFRESH_S. Thread-safe: routes run in a pool."""

    def __init__(self, stats_source, embed: Embed | None = None) -> None:
        self._stats = stats_source
        self._embed = embed
        self._index: CatalogueIndex | None = None
        self._at = 0.0
        self._lock = threading.Lock()

    def index(self) -> CatalogueIndex:
        with self._lock:
            if self._index is None or time.time() - self._at > REFRESH_S:
                self._index = build(self._stats, self._embed)
                self._at = time.time()
                threading.Thread(target=self._index.warm, daemon=True,
                                 name="catalogue-embed").start()
            return self._index

    def search(self, query: str, limit: int = 8) -> dict:
        return self.index().search(query, limit)


def from_env(stats_source) -> CatalogueSearch:
    url = os.environ.get("LINGUISTICS_URL", "").strip()
    return CatalogueSearch(stats_source, linguistics_embedder(url) if url else None)
