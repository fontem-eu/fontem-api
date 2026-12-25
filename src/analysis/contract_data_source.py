"""Contract Data Source — Abstract interface for procurement data queries."""
from __future__ import annotations

from abc import ABC, abstractmethod


class ContractDataSource(ABC):
    """Interface for contract/procurement data queries.

    Separate from FinancialDataSource — contracts are a different concern.
    Inject a concrete implementation (GraphContractSource or a test mock).
    """

    @abstractmethod
    def get_company_contracts(
        self, gmr_id: str, years: int = 5, limit: int = 50,
        lang: str | None = None, sort: str | None = None,
    ) -> dict:
        """Return contracts awarded to a company. `lang` picks the
        translated Authority name (`name_<lang>`) with a fallback to the
        original `name` when the translation is missing. `sort` orders
        the list server-side — the ordering has to happen before
        `limit`, or the page is an arbitrary slice that the caller then
        sorts among itself."""

    @abstractmethod
    def get_authority_contracts(
        self, authority_id: str, years: int = 5, limit: int = 50,
        lang: str | None = None, sort: str | None = None,
    ) -> dict:
        """Return contracts issued by an authority. `lang` → translated
        name coalesced with the stored original. `sort` orders the list
        server-side, before `limit` applies."""

    @abstractmethod
    def get_contract_detail(
        self, notice_id: str, lang: str | None = None,
    ) -> dict | None:
        """Return full detail for a single contract. `lang` → translated
        Authority name coalesced with the stored original."""

    @abstractmethod
    def get_contract_context(
        self, notice_id: str, lang: str | None = None,
    ) -> dict | None:
        """What the graph knows around one contract, for its page.

        ``{ted_notice_id, contract_key, cpv: {code, division}, buyer,
        supplier, pair, sector}``: ``pair`` is every other contract
        between this buyer and this supplier (count, value, first and
        last award date, the most recent ones), ``supplier`` its public
        contracts and main buyers (null when the contract names no
        supplier), ``sector`` the buyer's other contracts in the same
        CPV division. Resolved from any of the contract's ids, as
        get_contract_detail resolves them; ``None`` when there is no
        such contract."""

    @abstractmethod
    def get_sector_summary(
        self, country: str | None = None, year: int | None = None,
    ) -> list[dict]:
        """Return aggregated contract values by CPV division."""

    @abstractmethod
    def get_daily_figures(
        self, since: str, until: str, lang: str | None = None,
    ) -> dict:
        """Contracts published per day in [since, until) (ISO dates).

        ``{"days": [{date, contracts, value_eur, countries}], "biggest":
        {...} | None}``: days newest first, a day with none left out;
        biggest is the largest contract of the newest day, by the value the
        totals count, as ``{ted_notice_id, contract_key, title,
        title_original, value_eur, country, authority}`` (a national
        register's contract has no TED notice id; it is reached by its
        contract_key). Counted once per underlying contract, summed over
        trusted values only, as every other total on the site."""

    @abstractmethod
    def get_spending_cube(self, since: str, until: str) -> list[dict]:
        """Contracts published in [since, until) (ISO dates), grouped by
        buyer country (alpha-3), CPV division (the code's first two
        characters, '' without one) and the first four characters of the
        contract's NUTS code ('' without one): ``{country, division,
        nuts2, contracts, value_eur, with_bids, single}``. Counted once
        per underlying contract and summed over trusted values, as every
        other total on the site; ``with_bids`` counts the contracts with a
        known number of tenders, ``single`` those with exactly one."""

    @abstractmethod
    def get_company_cohesion_grants(
        self, gmr_id: str, limit: int = 50, lang: str | None = None,
    ) -> dict:
        """EU cohesion grants a company attained (FILED_BY disclosures).
        `lang` → each grant's title in that language where a translation
        exists, else the original (and `title_original` when translated).
        Each row carries its `disclosure_id`, the key get_cohesion_grant
        takes."""

    @abstractmethod
    def get_cohesion_grant(
        self, disclosure_id: str, lang: str | None = None,
    ) -> dict | None:
        """One EU cohesion grant by its disclosure_id (the Kohesio QID),
        with its named beneficiaries; None when there is no such grant.
        `lang` → the title in that language where translated, with
        `title_original` beside it."""

    @abstractmethod
    def get_title_translations(self, lang: str, **asked: list[str] | None) -> dict:
        """Asked by keyword: ``contract_keys``, ``notice_ids``,
        ``cohesion_ids``, ``authority_ids``, ``buyer_contract_keys``.

        Translated titles, in `lang`, of the contracts and cohesion
        grants named, and translated names of the authorities named:
        ``{"contracts": {contract_key: {...}}, "notices": {ted_notice_id:
        {...}}, "cohesion": {disclosure_id: {...}}, "authorities":
        {authority_id: {...}}, "buyers": {contract_key: {...}}}``, each
        value ``{"title": <translation>, "original": <stored title or
        name>}``. ``buyers`` is the buyer a briefing card names for that
        contract: the first by name among its buyers.
        Only what has a translation in `lang` is returned; for everything
        else the caller keeps the text it already holds. For surfaces whose
        text is stored elsewhere (briefing items, the search index)."""

    @abstractmethod
    def get_register_cards(
        self, lang: str | None, petition_ids: list[str] | None = None,
        lobbyist_ids: list[str] | None = None,
    ) -> dict:
        """What a search card shows of the petitions and lobbying registrants
        named, in `lang` (src/api/register_texts):
        ``{"petitions": {petition_id: {"title", "title_original", "summary"}},
        "lobbyists": {disclosure_id: {"summary", "summary_lang"}}}``. For the search index,
        which holds one text per entity, the original."""

    @abstractmethod
    def get_single_bidder_stats(
        self, country: str | None = None, cpv: str | None = None,
    ) -> dict:
        """Single-bidder rate (the EC SMSB headline indicator) over
        contracts with a known bidder count, optionally scoped."""

    @abstractmethod
    def get_single_bidder_by_country(
        self, min_sample: int = 20, limit: int = 40,
    ) -> list[dict]:
        """Single-bidder rate per authority country (the cross-country
        benchmark)."""

    @abstractmethod
    def get_stored_publication_number(self, notice_id: str) -> str | None:
        """Return the TED publication-number stored on the Contract row
        keyed by ``notice_id`` (the eForms UUID), or ``None`` if the
        contract has no stored pub-num. Used by the /ted-link
        redirector to skip the runtime TED v3 search when the value
        has already been resolved at ETL time."""
