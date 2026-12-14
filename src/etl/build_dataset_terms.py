"""Translate what the statistics catalogue is called.

Search finds a data set by its label and by what its breakdowns are called,
in the reader's language (src/search/datasets.py). Eurostat publishes both in
English, French and German only, and the catalogue keeps the English, so the
rest are machine-translated once, here, and committed as
``src/data/dataset_terms_i18n.json`` like the NUTS gazetteer.

They are used to find a data set, and its label to name it on a search card.

A label is translated in the context of its data set: "Rape" on its own came
back as the oilseed crop. Each goes out as "<data set>: <label>", and the part
after the colon is kept; an answer that lost the colon is dropped, not
guessed at.

Only labels the file does not have are sent, so a rerun after a new data set
costs that data set. Data sets nobody has translated yet are still found in
English.

    STATS_DATABASE_URL=… LINGUISTICS_URL=… python -m src.etl.build_dataset_terms
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from typing import Iterator

import httpx
import psycopg

from src.search.datasets import TERMS, subject_labels
from src.search.graph import LANGUAGES

logger = logging.getLogger(__name__)

BATCH = 200
POLL_S = 5.0
PATIENCE_S = 1800.0
_TARGETS = [lang for lang in LANGUAGES if lang != "en"]


def catalogue(dsn: str) -> list[dict]:
    """Every data set on offer, with its labels."""
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        conn.read_only = True
        rows = conn.execute(
            "SELECT code, label, theme, dim_labels FROM fontem_stats.dataset"
            " WHERE enabled ORDER BY code").fetchall()
    return [dict(zip(("code", "label", "theme", "dim_labels"), row)) for row in rows]


def wanted(rows: list[dict], known: dict) -> dict[str, str]:
    """Label -> the text to translate, for each label the file lacks."""
    out: dict[str, str] = {}
    for row in rows:
        if row["label"] not in known:
            out.setdefault(row["label"], row["label"])
        subject = row["label"].split(" × ")[0].replace(":", " ")
        for label in subject_labels(row):
            if label not in known:
                out.setdefault(label, f"{subject}: {label.replace(':', ',')}")
    return out


def label_of(asked: str, text: str, answer: str) -> str | None:
    """The label's translation out of the answer to ``text``."""
    answer = " ".join(answer.split())
    if text == asked:
        return answer or None
    _, colon, label = answer.rpartition(":")
    return (label.strip() or None) if colon else None


def _batches(items: list) -> Iterator[list]:
    for i in range(0, len(items), BATCH):
        yield items[i:i + BATCH]


def translate(client: httpx.Client, texts: dict[str, str]) -> tuple[dict[str, dict], float]:
    """Label -> language -> translation, and what it cost in dollars."""
    out: dict[str, dict] = {}
    cost = 0.0
    for batch in _batches(list(texts.items())):
        job = client.post("/translate/jobs", json={"mode": "realtime", "items": [
            {"id": str(i), "text": text, "source_lang": "en", "targets": _TARGETS}
            for i, (_, text) in enumerate(batch)]})
        job.raise_for_status()
        state, deadline = job.json(), time.monotonic() + PATIENCE_S
        while state["status"] not in ("completed", "failed"):
            if time.monotonic() > deadline:
                raise SystemExit(f"job {state['job_id']} did not finish in time")
            time.sleep(POLL_S)
            state = client.get(f"/translate/jobs/{state['job_id']}").raise_for_status().json()
        cost += state.get("cost_usd") or 0.0
        for result in state.get("results") or []:
            label, text = batch[int(result["id"])]
            found = {lang: kept for lang, answer in (result.get("translations") or {}).items()
                     if (kept := label_of(label, text, answer))}
            if found:
                out[label] = dict(sorted(found.items()))
            else:
                logger.warning("no translation for %r: %s", label, result.get("error"))
        logger.info("%d of %d labels translated, $%.3f", len(out), len(texts), cost)
    return out, cost


def main() -> None:
    """Translate what is missing and write the file."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="count, translate nothing")
    parser.add_argument("--limit", type=int, default=0, help="only the first N labels")
    args = parser.parse_args()
    known = json.loads(TERMS.read_text("utf-8")) if TERMS.exists() else {}
    rows = catalogue(os.environ["STATS_DATABASE_URL"])
    texts = wanted(rows, known)
    if args.limit:
        texts = dict(list(texts.items())[:args.limit])
    logger.info("%d data sets, %d labels known, %d to translate (%d characters)",
                len(rows), len(known), len(texts), sum(map(len, texts.values())))
    if args.dry_run or not texts:
        return
    with httpx.Client(base_url=os.environ["LINGUISTICS_URL"], timeout=60) as client:
        fresh, cost = translate(client, texts)
    TERMS.write_text(json.dumps(dict(sorted({**known, **fresh}.items())), ensure_ascii=False,
                                indent=0) + "\n", "utf-8")
    logger.info("wrote %d labels to %s for $%.3f", len(known) + len(fresh), TERMS.name, cost)


if __name__ == "__main__":
    main()
