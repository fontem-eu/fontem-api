"""What a caller that must not guess gets when a service fails it.

The service clients are lenient by default: a page renders without a
converted amount. A loader cannot be: what it writes replaces what was
there. On 2026-12-09 and 2026-12-11 the TED rescan restated 3,899 notices
while fontem-currency was unreachable; each was stored as having no
awarded value, and every run reported "0 failed".
"""
from __future__ import annotations

import httpx

# The service is there but cannot take the request now (502-504 is also what
# the linkerd proxy answers when nothing is listening behind it).
_NOT_NOW = frozenset({408, 429, 502, 503, 504})


class ServiceError(RuntimeError):
    """The service failed this request: an error status, or no JSON."""


class ServiceUnavailable(ServiceError):
    """The service did not answer at all. The next request will fare no
    better, so a caller waits rather than moving on."""


def raise_unless_answered(call: str, exc: Exception) -> None:
    """Raise what ``exc`` means for ``call``. Returns only for a 4xx: the
    service did answer, and refused the input."""
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    if isinstance(exc, httpx.TransportError) or status in _NOT_NOW:
        raise ServiceUnavailable(f"{call}: {exc}") from exc
    if status is None or status >= 500:
        raise ServiceError(f"{call}: {exc}") from exc
