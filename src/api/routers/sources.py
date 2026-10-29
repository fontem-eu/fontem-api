"""GET /sources — every data source the platform uses, with its credit.

For the public data sources page: what each source is, what the platform
does with it and how it gets it, and its references as the publishers ask
to be credited (name, publisher, maintainer, link, licence, citation).

Built from the same declarations as /catalogue, so the page cannot drift
from the pipelines: each loader's own DESCRIPTION (src.etl.registry), and
the sources used outside the loaders (src.etl.other_sources). A source
appears here when it declares itself; a test fails a description without
``use`` or ``references``.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any

from fastapi import APIRouter

from src.etl.other_sources import OTHER_SOURCES
from src.etl.registry import discover

router = APIRouter(prefix="/sources", tags=["sources"])

#: The order the page groups sources in; a theme not listed sorts last.
THEMES = ("procurement", "corporate", "securities", "influence", "trade",
          "geography", "climate", "statistics", "reference")

_FIELDS = ("producer", "label", "theme", "summary", "use", "update_freq", "references")


@lru_cache(maxsize=1)
def _sources() -> list[dict[str, Any]]:
    """Read once per process: the declarations change only with a deploy."""
    items = [{k: d.as_dict()[k] for k in _FIELDS} for d in (*discover(), *OTHER_SOURCES)]

    def order(item: dict) -> tuple:
        theme = item["theme"]
        return (THEMES.index(theme) if theme in THEMES else len(THEMES), item["label"])
    return sorted(items, key=order)


@router.get("")
def list_sources() -> dict[str, Any]:
    """Every data source, grouped by theme, each with its use and references."""
    return {"themes": list(THEMES), "sources": _sources()}
