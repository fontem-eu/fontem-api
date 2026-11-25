"""Person Data Source — Abstract interface for company officer/director data."""
from __future__ import annotations

from abc import ABC, abstractmethod


class PersonDataSource(ABC):
    """Interface for querying person (director/officer/owner) data: the
    people national company registers name (Zucman Z2), keyed by gmr_id.

    Same dependency injection pattern as FinancialDataSource and
    ContractDataSource — mockable for tests.
    """

    @abstractmethod
    def get_company_directors(
        self, gmr_id: str, include_former: bool = False,
    ) -> list[dict]:
        """Return directors/officers for a company."""

    @abstractmethod
    def get_person(self, gmr_id: str) -> dict | None:
        """Return a person as the register names them, or None."""

    @abstractmethod
    def get_person_roles(self, person_id: str) -> list[dict]:
        """Return a person's board seats and shareholdings."""

    @abstractmethod
    def search_persons(
        self, name: str, limit: int = 10,
    ) -> list[dict]:
        """Search persons by name."""
