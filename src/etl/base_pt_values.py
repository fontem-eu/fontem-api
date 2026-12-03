"""Reading BASE's values: NIFs, dates, amounts, counts.

Shared by the contract loader (load_base_pt) and its companion indexes
(base_pt_companions), which is why they live apart from both.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

_DATE = re.compile(r"^(\d{2})/(\d{2})/(\d{4})")


def nif_valid(nif: str) -> bool:
    """A Portuguese NIF: nine digits, mod-11 check digit."""
    if not re.fullmatch(r"\d{9}", nif or ""):
        return False
    total = sum(int(d) * w for d, w in zip(nif[:8], range(9, 1, -1)))
    check = 11 - total % 11
    return int(nif[8]) == (0 if check >= 10 else check)


def iso_date(raw: Any) -> str | None:
    """BASE writes DD/MM/YYYY; ISO dates pass through."""
    s = str(raw or "").strip()
    if m := _DATE.match(s):
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return s[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", s) else None


def amount(raw: Any) -> float | None:
    """A BASE amount (ijson yields Decimal; strings use a decimal comma)."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float, Decimal)):
        return float(raw)
    s = str(raw).strip().replace(" ", "").replace("€", "")
    if not s:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def whole_number(raw: Any) -> int | None:
    """The leading digits of a count BASE writes as text (\"365 dias\", \"30\")."""
    digits = re.match(r"\d+", str(raw if raw is not None else "").strip())
    return int(digits.group(0)) if digits else None
