"""
TED Company / Authority Matcher
================================
Maps an eForms Organization to an existing or new gmr_id, calling
gmr-consolidator's /resolve endpoint for the deterministic tiers.
Creating a new node stays local because /resolve is read-only by
design — it never invents new gmr_ids.

A contract is attached to a company already there only when an official
number says so. What a loader writes on a record cannot be taken back,
and the same name in the same country was another company in 1 of 20
cases where the record had an LEI (prod, 2026-12-14; 449 records held
two companies). Whether two records are one company is the
consolidator's to say: its :SAME_AS can be corrected.

Layers:
  1. VAT direct match (in-process cache, hot path)
  2. /resolve: the VAT, LEI or CIK of a record; or, for an organization
     without a number, a record that has none either and bears its name
  5. Deterministic new gmr_id from the VAT, or the name

(3 was a similar name, 4 a Dice score: gone, still in old match_layer.)

Both lookups are strict: an unreachable resolver raises. Reading it as
"no match" minted a second AGRICOLA CANAVESANA beside the registered one
(2026-12-11), and the pair then resolves as ambiguous, so every later
load lands on the mint again.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from . import gmr_id
from ._hooks import resolve_entity

logger = logging.getLogger(__name__)


#: The /resolve tiers that found the record by an official number.
NUMBER_TIERS = frozenset({"lei", "vat", "cik", "registered_as"})


@dataclass
class MatchResult:
    """Result of matching an organization to a Company node."""

    gmr_id: str
    layer: int
    confidence: float
    created_new: bool = False
    resolver_tier: str | None = None


@dataclass
class MatcherStats:
    """Counters for match quality reporting."""

    layer_counts: dict[int, int] = field(
        default_factory=lambda: {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
    )
    total: int = 0
    resolver_failures: int = 0

    def record(self, layer: int):
        """Record a match at the given layer."""
        self.layer_counts[layer] = self.layer_counts.get(layer, 0) + 1
        self.total += 1

    def summary(self) -> dict:
        """Return a summary dict for the data quality dashboard."""
        return {
            "total": self.total,
            "by_layer": dict(self.layer_counts),
            "resolver_failures": self.resolver_failures,
        }


class TedMatcher:
    """Matches eForms Organization objects to Company gmr_ids.

    Parameters
    ----------
    session:
        An active Neo4j session for warming the VAT cache. (Lookups
        themselves go through /resolve.)
    """

    def __init__(self, session) -> None:
        self._session = session
        self._vat_cache: dict[str, str] = {}
        self.stats = MatcherStats()

        # Warm the VAT cache from existing Company nodes
        result = session.run(
            "MATCH (c:Company) WHERE c.vat IS NOT NULL "
            "RETURN c.vat AS vat, c.gmr_id AS gid"
        )
        for record in result:
            vat_val = record["vat"]
            gid = record["gid"]
            if isinstance(vat_val, list):
                for v in vat_val:
                    if v:
                        self._vat_cache[v] = gid
            elif vat_val:
                self._vat_cache[vat_val] = gid
        logger.info(
            "TedMatcher: warmed VAT cache with %d entries",
            len(self._vat_cache),
        )

    def match_company(
        self, name: str, country: str, vat: str | list | None = None,
    ) -> MatchResult:
        """Resolve an organization to a gmr_id."""
        # Normalize VAT: eforms may return a list in older formats
        if isinstance(vat, list):
            vat = vat[0] if vat else None

        # Layer 1: VAT direct match (cached). Skips an HTTP round-trip
        # for repeated awardees within a single ingestion run.
        if vat and vat in self._vat_cache:
            self.stats.record(1)
            return MatchResult(
                gmr_id=self._vat_cache[vat], layer=1, confidence=1.0,
            )

        # Layer 2: ask /resolve, which tries the numbers first and the name
        # and country after them.
        result = resolve_entity(
            entity_type="Company", name=name, country=country, vat=vat,
            strict=True,
        )
        if result is None:
            self.stats.resolver_failures += 1
        elif result.match is not None and self._is_the_one(result.match, vat):
            self.stats.record(2)
            if vat:
                self._vat_cache[vat] = result.match.gmr_id
            return MatchResult(
                gmr_id=result.match.gmr_id, layer=2,
                confidence=result.match.confidence,
                resolver_tier=result.match.tier,
            )

        # Layer 5: create new node with deterministic UUID
        if vat:
            gid = gmr_id.from_vat(country or "XX", vat)
            self._vat_cache[vat] = gid
        else:
            gid = gmr_id.from_name(country or "XX", name or "UNKNOWN")
        self.stats.record(5)
        return MatchResult(
            gmr_id=gid, layer=5, confidence=0.0, created_new=True,
        )

    @staticmethod
    def _is_the_one(match, vat: str | None) -> bool:
        """The record an official number names; or a name alone, for an
        organization that gives no number: neither says more than the other."""
        if match.tier in NUMBER_TIERS:
            return True
        return match.tier == "name_country" and not vat and not match.identified

    def match_authority(  # pylint: disable=unused-argument
        self, name: str, country: str, _vat: str | None = None,
    ) -> str:
        """Resolve an authority to an authority_id.

        Tries /resolve for the deterministic tiers; falls back to a
        deterministic UUID derived from (country, name) for new
        authorities.
        """
        result = resolve_entity(
            entity_type="Authority", name=name, country=country,
            strict=True,
        )
        if result is None:
            self.stats.resolver_failures += 1
        if result is not None and result.hint == "matched" and result.match is not None:
            return result.match.gmr_id

        import uuid  # pylint: disable=import-outside-toplevel
        namespace = gmr_id.GMR_NAMESPACE
        canonical = f"ted_auth:{(country or 'XX').upper()}:{(name or '').strip().upper()}"
        return str(uuid.uuid5(namespace, canonical))
