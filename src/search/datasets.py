"""The data sets' engine: the statistics catalogue, held in memory.

A hundred data sets, found by their label and by what their breakdowns are
called: "Rape" is nowhere in the label of ``crim_off_cat``, only among the
offences it counts. Both are looked for in every language the labels have
been translated to (src/data/dataset_terms_i18n.json, built by
src/etl/build_dataset_terms.py), so "violações" finds it too.
"""
from __future__ import annotations

import functools
import json
import logging
import re
from pathlib import Path
from typing import Callable

from src.search.model import Filters, Found, Hit
from src.search.text import Text

logger = logging.getLogger(__name__)

TERMS = Path(__file__).resolve().parent.parent / "data" / "dataset_terms_i18n.json"

#: Breakdowns that name places, dates and units: every data set has them, and
#: none is about Austria, 2019 or "Number".
_NOT_A_SUBJECT = frozenset({"geo", "time", "freq", "unit", "unit_mult", "unit_measure", "currency",
                            "citizen", "c_birth", "c_resid", "partner", "_dims", "age", "sex",
                            "levels", "s_adj", "statinfo"})
_NOT_A_LABEL = re.compile(r"(total|other|unknown|not |no response|all )", re.IGNORECASE)

#: Every data set weighs the same, like a well-connected entity: there are a
#: hundred, each a whole subject.
IMPORTANCE = 8.0
#: A match on one of its breakdowns.
BREAKDOWN = 0.75


@functools.lru_cache(maxsize=1)
def _terms() -> dict[str, dict[str, str]]:
    """English label -> language -> label."""
    try:
        return json.loads(TERMS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def subject_labels(row: dict) -> list[str]:
    """What a data set's breakdowns are called, without places and units."""
    labels = []
    for dimension, values in (row.get("dim_labels") or {}).items():
        if dimension.lower() not in _NOT_A_SUBJECT and isinstance(values, dict):
            labels += [v for v in values.values()
                       if isinstance(v, str) and len(v) > 2 and not _NOT_A_LABEL.match(v)]
    return list(dict.fromkeys(labels))


def _texts(label: str, weight: float) -> list[Text]:
    translated = _terms().get(label, {}).values()
    return [Text(label, weight), *(Text(t, weight * 0.97) for t in dict.fromkeys(translated))]


def dataset_hit(row: dict) -> Hit:
    """A catalogue row as a hit for any query."""
    texts = _texts(row["label"], 1.0)
    for label in subject_labels(row):
        texts += _texts(label, BREAKDOWN)
    return Hit(
        type="dataset", id=row["code"], title=row["label"], texts=texts,
        titles=dict(_terms().get(row["label"], {})), importance=IMPORTANCE,
        meta={"theme": row.get("theme"), "source": row.get("source"),
              "time_min": row.get("time_min"), "time_max": row.get("time_max")},
        members=frozenset({f"dataset:{row['code']}"}),
    )


class DatasetsEngine:  # pylint: disable=too-few-public-methods
    """Searches the catalogue ``list_datasets`` returns."""

    def __init__(self, list_datasets: Callable[[], list[dict]] | None) -> None:
        self._list = list_datasets

    def search(self, types: list[str] | None, filters: Filters) -> Found:
        """Every data set: the scorer drops those that do not match. Data
        sets have no place or date of their own, so a filter leaves them out."""
        if self._list is None or filters.active or (types is not None and "dataset" not in types):
            return Found()
        try:
            rows = self._list()
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("search: the statistics catalogue did not answer: %s", exc)
            return Found(partial=["dataset"])
        return Found(hits=[dataset_hit(row) for row in rows if row.get("label")])
