"""BASE's companion files, indexed for the contract loader (load_base_pt).

- **Procedure notices** (``anunciosYYYY.json``, IMPIC on dados.gov.pt): the
  notice a procedure was opened with in the national gazette — when it was
  published, the tender deadline and period, the gazette link and the
  procurement documents. A contract names its notice in ``nAnuncio``; an
  amendment republishes the same number, so the index keeps the first
  publication date and the latest deadline.
- **Contract modifications** (``modcontratsYYYY.json``): every change
  recorded after signing — date, the contract price after the change, its
  legal ground, the new duration and any subcontractors. A file holds the
  modifications recorded that year, of contracts of any year, so the loader
  reads every year from the first contract year on.

Both are streamed (ijson) and kept as small tuples: ~33k notices and ~15k
modifications a year.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

from src.etl.base_pt_values import amount, iso_date, whole_number

_DIGITS = re.compile(r"\D")


def _text(raw: Any) -> str | None:
    s = str(raw or "").strip()
    return s or None


def _items(path: Path) -> Iterator[dict]:
    """The records of one companion file: a JSON array, or an object holding one."""
    import ijson  # pylint: disable=import-outside-toplevel
    with open(path, "rb") as fh:
        head = fh.read(256).lstrip()
    with open(path, "rb") as fh:
        if head.startswith(b"["):
            yield from ijson.items(fh, "item")
            return
        prefix = next((p for p, event, _ in ijson.parse(fh) if event == "start_array"), None)
    if prefix is None:  # no list of records in the file
        return
    with open(path, "rb") as fh:
        yield from ijson.items(fh, f"{prefix}.item")


@dataclass(frozen=True)
class Notice:
    published: str | None
    deadline: str | None
    days: int | None
    url: str | None
    documents_url: str | None


@dataclass(frozen=True)
class Modification:
    date: str | None
    price: float | None
    ground: str | None
    days: int | None
    subcontractors: tuple[tuple[str, str], ...] = field(default_factory=tuple)


def notice_index(paths: Iterable[Path]) -> dict[str, Notice]:
    """nAnuncio -> its notice (first publication, latest deadline and links)."""
    out: dict[str, Notice] = {}
    for path in paths:
        for rec in _items(path):
            key = _text(rec.get("nAnuncio"))
            if not key:
                continue
            new = Notice(published=iso_date(rec.get("dataPublicacao")),
                         deadline=iso_date(rec.get("DataLimitePropostas")),
                         days=whole_number(rec.get("PrazoPropostas")),
                         url=_text(rec.get("url")),
                         documents_url=_text(rec.get("PecasProcedimento")))
            old = out.get(key)
            if old is None:
                out[key] = new
                continue
            first = min(d for d in (old.published, new.published) if d) \
                if (old.published or new.published) else None
            later = new if (new.published or "") >= (old.published or "") else old
            out[key] = Notice(published=first, deadline=later.deadline or old.deadline,
                              days=later.days if later.days is not None else old.days,
                              url=old.url or new.url,
                              documents_url=later.documents_url or old.documents_url)
    return out


def modification_index(paths: Iterable[Path]) -> dict[str, list[Modification]]:
    """idcontrato -> its modifications, oldest first."""
    out: dict[str, list[Modification]] = {}
    for path in paths:
        for rec in _items(path):
            key = _text(rec.get("idcontrato"))
            if not key:
                continue
            subs = tuple((_DIGITS.sub("", str(s.get("NIPCEntidade") or "")),
                          _text(s.get("Entidade")) or "")
                         for s in rec.get("modifEntidadesSubcontrat") or [] if isinstance(s, dict))
            price = amount(rec.get("modifContratoPrecoAlterado"))
            out.setdefault(key, []).append(Modification(
                date=iso_date(rec.get("modifContratoData")),
                price=price if price else None,
                ground=_text(rec.get("modifContratoFundamento")),
                days=whole_number(rec.get("modifPrazoExecucao")),
                subcontractors=tuple(s for s in subs if s[1])))
    for mods in out.values():
        mods.sort(key=lambda m: m.date or "")
    return out
