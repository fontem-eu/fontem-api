"""The triggers that run. Each is made when asked for: one may open a large
file, and a run about another has no use for it."""
from __future__ import annotations

from typing import Callable

from src.triggers.model import Trigger


def _inpi_rne() -> Trigger:
    from src.inpi_rne.trigger import InpiRegister  # pylint: disable=import-outside-toplevel
    return InpiRegister()


TRIGGERS: dict[str, Callable[[], Trigger]] = {"inpi-rne": _inpi_rne}
