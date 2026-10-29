"""Two names for one TED notice.

TED names every notice it published before eForms twice: by its Official
Journal reference, ``2019/S 200-484950``, and by its publication number,
``484950-2019``. 1.6M :Contract nodes on prod are stored under the
reference. Its slash and space make it unusable as a URL path segment, so
contract pages are addressed by the publication number, which is also the
form TED's own URLs use.

Almost every such contract has a twin stored under the publication number
(all but 12 on prod, 2026-10-29), so the number already resolves. For the
rest, the reference has to be found from the number, and the number does
not carry the OJ S issue. The issues are few (one per working day, 1-255
in the data), so every candidate is listed and looked up in one index seek.
"""

from __future__ import annotations

import re

_OJ_S = re.compile(r"(\d{4})/S (\d{1,3})-(\d{6})")
_PUBLICATION_NUMBER = re.compile(r"(\d{6})-(\d{4})")

# Past the last issue any year has had (255), with room to spare.
_LAST_ISSUE = 260


def url_id(notice_id: str) -> str:
    """The id a contract URL carries: the publication number for an OJ S
    reference, any other id unchanged."""
    m = _OJ_S.fullmatch(notice_id)
    return f"{m[3]}-{m[1]}" if m else notice_id


def oj_s_references(publication_number: str) -> list[str]:
    """Every OJ S reference the publication number can stand for.

    The loaders wrote the issue both ways, zero-padded
    (``2016/S 001-000002``) and not (``2011/S 1-000181``), so both are
    listed. Empty for anything that is not a publication number.
    """
    m = _PUBLICATION_NUMBER.fullmatch(publication_number)
    if not m:
        return []
    number, year = m.groups()
    refs = {f"{year}/S {issue}-{number}" for issue in range(1, _LAST_ISSUE + 1)}
    refs |= {f"{year}/S {issue:03d}-{number}" for issue in range(1, 100)}
    return sorted(refs)
