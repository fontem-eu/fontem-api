"""INPI's stock of the register: one zip of 5,470 JSON files, 177 GB unpacked.

Reading it whole takes an hour, so an index beside it says which file holds
a SIREN (INPI's files are not in SIREN order) and whether the record may be
republished. Three arrays sorted by SIREN, mapped from disk: a look-up reads
a few pages, not the index.

``python -m src.inpi_rne.stock`` builds the index of the newest stock; a run
that finds none builds it first.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import zipfile
from functools import cached_property
from pathlib import Path
from typing import Iterable, Iterator

import numpy as np

logger = logging.getLogger(__name__)

ROOT = Path(os.environ.get("INPI_DIR", "/edgar-data/inpi"))
_NAME = re.compile(r"stock_RNE_formalites_.*_(\d{8}_\d{4})\.zip$")


#: kind.npy: 1 legal person, 2 sole trader, 3 farm, and 10 more where the
#: record may not be republished (``diffusionINSEE = "N"``).
_KINDS = {"personneMorale": 1, "personnePhysique": 2, "exploitation": 3}
_HIDDEN = 10


def _mark(raw: dict) -> int:
    formality = raw.get("formality") or {}
    content = formality.get("content") or {}
    kind = next((n for k, n in _KINDS.items() if content.get(k)), 3)
    return kind + (_HIDDEN if formality.get("diffusionINSEE") == "N" else 0)


def siren_of(raw: dict) -> int | None:
    """The SIREN a raw record is about."""
    text = str((raw.get("formality") or {}).get("siren") or raw.get("siren") or "")
    return int(text) if len(text) == 9 and text.isdigit() else None


class Stock:
    """One edition of the stock, with its index."""

    def __init__(self, path: Path, index_root: Path | None = None) -> None:
        match = _NAME.search(path.name)
        if not match:
            raise ValueError(f"not a stock of the register: {path.name}")
        self.path, self.edition = path, match.group(1)
        self._dir = (index_root or ROOT / "index") / self.edition

    @classmethod
    def newest(cls, root: Path = ROOT) -> "Stock":
        """The latest stock kept (edition is date and time, so it sorts)."""
        found = [p for p in (root / "stock").glob("stock_RNE_formalites_*.zip")
                 if _NAME.search(p.name)]
        if not found:
            raise FileNotFoundError(f"no stock of the register under {root / 'stock'}")
        return cls(max(found, key=lambda p: _NAME.search(p.name).group(1)), root / "index")

    @cached_property
    def _zip(self) -> zipfile.ZipFile:
        return zipfile.ZipFile(self.path)

    def read(self, member: int) -> list[dict]:
        """Every raw record of one file."""
        return json.loads(self._zip.read(self.members[member]))

    # ── the index ────────────────────────────────────────────────────

    @cached_property
    def members(self) -> list[str]:
        """The zip's JSON files, in the order the index numbers them."""
        return [i.filename for i in self._zip.infolist() if i.filename.endswith(".json")]

    def build_index(self) -> None:
        """Read the whole stock once and write which file holds each SIREN."""
        sirens, files, marks = [], [], []
        for number in range(len(self.members)):
            for raw in self.read(number):
                siren = siren_of(raw)
                if siren is not None:
                    sirens.append(siren)
                    files.append(number)
                    marks.append(_mark(raw))
            if number % 500 == 0:
                logger.info("index: %d of %d files", number, len(self.members))
        keys, values = np.array(sirens, dtype=np.uint32), np.array(files, dtype=np.uint16)
        order = np.lexsort((values, keys))
        self._dir.mkdir(parents=True, exist_ok=True)
        for name, array in (("member", values[order]),
                            ("kind", np.array(marks, dtype=np.uint8)[order]),
                            ("siren", keys[order])):
            partial = self._dir / f"{name}.part.npy"
            np.save(partial, array)
            partial.rename(self._dir / f"{name}.npy")  # siren.npy last: its presence is "built"
        logger.info("index: %d records in %d files", len(keys), len(self.members))

    @cached_property
    def _index(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if not (self._dir / "siren.npy").exists():
            logger.info("no index for the stock of %s yet", self.edition)
            self.build_index()
        return tuple(np.load(self._dir / f"{n}.npy", mmap_mode="r")
                     for n in ("siren", "member", "kind"))

    def _rows(self, sirens: Iterable[int]) -> Iterator[tuple[int, int, int]]:
        """(siren, first row, row after its last) for those in the register."""
        wanted = np.unique(np.fromiter(sirens, dtype=np.uint32))
        keys = self._index[0]
        for siren, a, b in zip(wanted, np.searchsorted(keys, wanted, side="left"),
                               np.searchsorted(keys, wanted, side="right")):
            if b > a:
                yield int(siren), int(a), int(b)

    def locate(self, sirens: Iterable[int]) -> dict[int, list[int]]:
        """siren -> the files with a record of it. A few hundred SIRENs have
        two; one the register does not have is left out."""
        members = self._index[1]
        return {siren: sorted({int(m) for m in members[a:b]})
                for siren, a, b in self._rows(sirens)}

    def hidden(self, sirens: Iterable[int]) -> set[int]:
        """Those of the SIRENs whose record may not be republished."""
        marks = self._index[2]
        return {siren for siren, a, b in self._rows(sirens) if (marks[a:b] >= _HIDDEN).any()}

    def records(self, where: dict[int, list[int]]) -> Iterator[tuple[int, list[dict]]]:
        """(siren, its raw records) for each located SIREN, file by file, so
        that every file is read once however many SIRENs it holds."""
        by_file: dict[int, set[int]] = {}
        for siren, files in where.items():
            for number in files:
                by_file.setdefault(number, set()).add(siren)
        left = {siren: len(files) for siren, files in where.items()}
        held: dict[int, list[dict]] = {}
        for number in sorted(by_file):
            here = by_file[number]
            for raw in self.read(number):
                siren = siren_of(raw)
                if siren in here:
                    held.setdefault(siren, []).append(raw)
            for siren in sorted(here):
                left[siren] -= 1
                if not left[siren]:
                    yield siren, held.pop(siren, [])


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    Stock.newest().build_index()
    return 0


if __name__ == "__main__":
    sys.exit(main())
