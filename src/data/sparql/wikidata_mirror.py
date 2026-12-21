"""What Wikidata says about one item, read from our mirror.

The mirror lives only in prod Virtuoso, so every environment reads it there
(``WIKIDATA_SPARQL_URL``), read-only. It holds two copies of Wikidata: the
May 2026 bulk load and a graph the relay keeps current. An item edited since
the load is in both and the bulk copy is stale, so an item is read from the
live graph whenever that graph holds it.

No figures. The mirror is Wikidata's truthy slice, without qualifiers, so a
revenue, a headcount or a population would come without the year it is for.
On a platform whose figures each trace to a source and a date, an undated
one is left out rather than shown.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

# Plain http inside the cluster: a pod-to-pod hop with no TLS to speak to.
DEFAULT_URL = "http://virtuoso.fontem-prod.svc.cluster.local:8890/sparql"  # NOSONAR

LIVE_GRAPH = "https://fontem.eu/graph/wikidata"
# RDF identifiers, not endpoints: the store holds them with http://.
BULK_GRAPH = "http://data.fontem.eu/graph/wikidata/truthy"  # NOSONAR
WD = "http://www.wikidata.org/entity/"  # NOSONAR
WDT = "http://www.wikidata.org/prop/direct/"  # NOSONAR
LABEL = "http://www.w3.org/2000/01/rdf-schema#label"  # NOSONAR
DESCRIPTION = "http://schema.org/description"  # NOSONAR

#: What a profile shows, in this order.
FACT_PROPERTIES = (
    "P31",    # instance of
    "P452",   # industry
    "P17",    # country
    "P159",   # headquarters location
    "P571",   # inception — shown as a year, see _value
    "P1454",  # legal form
    "P1448",  # official name
    "P127",   # owned by
    "P749",   # parent organisation
    "P355",   # subsidiary
    "P414",   # stock exchange
    "P169",   # chief executive officer
    "P488",   # chairperson
    "P6",     # head of government — with their party (P102)
    "P856",   # official website
)
INCEPTION = "P571"
HEAD_OF_GOVERNMENT = "P6"
PARTY = "P102"
WEBSITE = "P856"

#: Values shown per property; the rest are counted. Siemens lists 39
#: subsidiaries.
MAX_VALUES = 10

QID = re.compile(r"^Q\d{1,12}$")
_YEAR = re.compile(r"^(-?\d{1,4})-")


class MirrorUnavailable(RuntimeError):
    """The mirror did not answer."""


@dataclass
class WikidataMirror:
    """Read-only reader of the Wikidata mirror, with a small TTL cache.

    The relay keeps the mirror current to the minute, so an hour of cache
    costs little freshness and spares the store a profile page's worth of
    queries on every view.
    """

    sparql_endpoint: str
    timeout: float = 10.0
    cache_ttl: float = 3600.0
    cache_size: int = 2048
    _cache: dict = field(default_factory=dict, repr=False)

    @classmethod
    def from_env(cls) -> "WikidataMirror":
        return cls(
            sparql_endpoint=os.environ.get("WIKIDATA_SPARQL_URL") or DEFAULT_URL,
            timeout=float(os.environ.get("WIKIDATA_SPARQL_TIMEOUT") or 10.0),
        )

    # ── transport ────────────────────────────────────────────────────

    def _select(self, query: str) -> list[dict[str, Any]]:
        """Bindings with their types and language tags kept."""
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(
                    self.sparql_endpoint, data={"query": query},
                    headers={"Accept": "application/sparql-results+json"},
                )
                resp.raise_for_status()
                return resp.json()["results"]["bindings"]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise MirrorUnavailable(f"{type(exc).__name__}: {exc}") from exc

    def _cached(self, key: tuple, build):
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and now - hit[0] < self.cache_ttl:
            return hit[1]
        value = build()
        if len(self._cache) >= self.cache_size:
            self._cache.clear()
        self._cache[key] = (now, value)
        return value

    # ── reads ────────────────────────────────────────────────────────

    def item(self, qid: str, lang: str = "en") -> dict | None:
        """The item's label, description and facts; None if the mirror has
        no such item."""
        if not QID.match(qid):
            return None
        return self._cached(("item", qid, lang), lambda: self._item(qid, lang))

    def _item(self, qid: str, lang: str) -> dict | None:
        graph = self._graph_of(qid)
        if graph is None:
            return None
        head = self._head(qid, graph, lang)
        if not head.get("label"):
            head["label"] = self._any_labels([qid]).get(qid)
        return {
            "qid": qid,
            "url": f"https://www.wikidata.org/wiki/{qid}",
            "label": head.get("label") or qid,
            "description": head.get("description"),
            "facts": self._facts(qid, graph, lang),
            "source": "Wikidata",
            "license": "CC0-1.0",
        }

    def _graph_of(self, qid: str) -> str | None:
        for graph in (LIVE_GRAPH, BULK_GRAPH):
            if self._select(
                f"SELECT (1 AS ?x) WHERE {{ GRAPH <{graph}> {{ <{WD}{qid}> ?p ?o }} }} LIMIT 1"
            ):
                return graph
        return None

    def _head(self, qid: str, graph: str, lang: str) -> dict:
        """Label and description, in the reader's language or English.

        One query each. Joined in one, Virtuoso guesses the cost from how
        many labels items have and refuses above 60 s: it guessed 750 s for
        France, whose panel answered 503 every time. Apart, each takes
        milliseconds.
        """
        head = {}
        for name, predicate in (("label", LABEL), ("description", DESCRIPTION)):
            rows = self._select(
                f"SELECT ?v WHERE {{ GRAPH <{graph}> {{ <{WD}{qid}> <{predicate}> ?v . "
                f"FILTER(lang(?v) IN (\"{lang}\", \"en\")) }} }}"
            )
            by_lang = {r["v"].get("xml:lang"): r["v"]["value"] for r in rows}
            if value := by_lang.get(lang) or by_lang.get("en"):
                head[name] = value
        return head

    def _facts(self, qid: str, graph: str, lang: str) -> list[dict]:
        props = " ".join(f"<{WDT}{p}>" for p in FACT_PROPERTIES)
        rows = self._select(
            "SELECT DISTINCT ?p ?o ?olabel WHERE { "
            f"GRAPH <{graph}> {{ VALUES ?p {{ {props} }} <{WD}{qid}> ?p ?o }} "
            + _in_lang(f"?o <{LABEL}> ?{{v}}", "olabel", lang)
            + "} LIMIT 500"
        )
        by_prop = _group(rows, qid)
        self._fill_missing_labels(by_prop)
        if HEAD_OF_GOVERNMENT in by_prop:
            self._add_parties(by_prop[HEAD_OF_GOVERNMENT], lang)
        labels = self._property_labels(lang)
        facts = []
        for prop in FACT_PROPERTIES:
            values = by_prop.get(prop)
            if not values:
                continue
            fact = {"property": prop, "label": labels.get(prop, prop),
                    "values": values[:MAX_VALUES]}
            if len(values) > MAX_VALUES:
                fact["more"] = len(values) - MAX_VALUES
            facts.append(fact)
        return facts

    def _fill_missing_labels(self, by_prop: dict[str, list[dict]]) -> None:
        """Items with no label in the reader's language or English get one
        in whatever language they have, rather than their bare id: a
        Spanish association may be labelled in Spanish alone."""
        bare = [v for values in by_prop.values() for v in values
                if "qid" in v and not v.get("label")]
        found = self._any_labels(sorted({v["qid"] for v in bare})) if bare else {}
        for value in bare:
            value["label"] = found.get(value["qid"]) or value["qid"]

    def _any_labels(self, qids: list[str]) -> dict[str, str]:
        """One label per item, any language. A separate, bounded query:
        an unfiltered label OPTIONAL in the facts query would multiply its
        rows by every label of every value (a country has ~300)."""
        if not qids:
            return {}
        values = " ".join(f"<{WD}{q}>" for q in qids)
        rows = self._select(
            f"SELECT ?o (SAMPLE(?l) AS ?label) WHERE {{ VALUES ?o {{ {values} }} "
            f"?o <{LABEL}> ?l }} GROUP BY ?o"
        )
        return {r["o"]["value"][len(WD):]: r["label"]["value"]
                for r in rows if "label" in r}

    def _add_parties(self, heads: list[dict], lang: str) -> None:
        qids = [h["qid"] for h in heads if "qid" in h]
        if not qids:
            return
        values = " ".join(f"<{WD}{q}>" for q in qids)
        rows = self._select(
            f"SELECT DISTINCT ?h ?party WHERE {{ VALUES ?h {{ {values} }} "
            f"?h <{WDT}{PARTY}> ?pt . "
            + _in_lang(f"?pt <{LABEL}> ?{{v}}", "party", lang)
            + "}"
        )
        parties: dict[str, str] = {}
        for row in rows:
            if "party" in row:
                parties.setdefault(row["h"]["value"][len(WD):], row["party"]["value"])
        for head in heads:
            if head.get("qid") in parties:
                head["party"] = parties[head["qid"]]

    def _property_labels(self, lang: str) -> dict[str, str]:
        return self._cached(("props", lang), lambda: self._fetch_property_labels(lang))

    def _fetch_property_labels(self, lang: str) -> dict[str, str]:
        values = " ".join(f"<{WD}{p}>" for p in FACT_PROPERTIES)
        # The live graph first: a property relabelled since the bulk load
        # carries both labels, and only the live one is current.
        candidates = [(var, graph, want) for var, (graph, want) in zip(
            "abcd", ((LIVE_GRAPH, lang), (BULK_GRAPH, lang),
                     (LIVE_GRAPH, "en"), (BULK_GRAPH, "en")))]
        optionals = " ".join(
            f"OPTIONAL {{ GRAPH <{graph}> {{ ?p <{LABEL}> ?{var} "
            f"FILTER(lang(?{var}) = \"{want}\") }} }}"
            for var, graph, want in candidates)
        rows = self._select(
            f"SELECT ?p ?label WHERE {{ VALUES ?p {{ {values} }} {optionals} "
            "BIND(COALESCE(?a, ?b, ?c, ?d) AS ?label) }"
        )
        labels: dict[str, str] = {}
        for row in sorted(rows, key=lambda r: r.get("label", {}).get("value", "")):
            if "label" in row:
                labels.setdefault(row["p"]["value"][len(WD):], row["label"]["value"])
        return labels


def _in_lang(pattern: str, var: str, lang: str) -> str:
    """OPTIONAL clauses binding ``?var`` to the pattern's literal in
    ``lang``, falling back to English. ``pattern`` names its literal
    ``?{v}``."""
    first, fallback = f"{var}_1", f"{var}_2"
    return (
        f"OPTIONAL {{ {pattern.replace('{v}', first)} FILTER(lang(?{first}) = \"{lang}\") }} "
        f"OPTIONAL {{ {pattern.replace('{v}', fallback)} FILTER(lang(?{fallback}) = \"en\") }} "
        f"BIND(COALESCE(?{first}, ?{fallback}) AS ?{var}) "
    )


def _group(rows: list[dict], qid: str) -> dict[str, list[dict]]:
    """Displayable values per property, each value once.

    Keyed on the value, not the dict built from it: an item relabelled
    since the bulk load comes back once per label.
    """
    by_prop: dict[str, list[dict]] = {}
    seen: set[tuple[str, str]] = set()
    for row in rows:
        prop = row["p"]["value"][len(WDT):]
        value = _value(prop, row, qid)
        key = (prop, row["o"]["value"])
        if value is not None and key not in seen:
            seen.add(key)
            by_prop.setdefault(prop, []).append(value)
    return by_prop


def _value(prop: str, row: dict, qid: str) -> dict | None:
    """One value as the panel shows it, or None to leave it out."""
    obj = row["o"]
    raw = obj["value"]
    if obj["type"] == "uri":
        if raw.startswith(WD):
            target = raw[len(WD):]
            if target == qid:
                return None   # "owned by: itself" — treasury stock, in Wikidata's words
            # No label in the reader's language or English: left empty here
            # and filled from any language by _fill_missing_labels.
            return {"qid": target, "label": row.get("olabel", {}).get("value")}
        return {"url": raw} if prop == WEBSITE else None
    if prop == INCEPTION:
        # Truthy dates carry no precision: a year-precise inception reads
        # "1847-01-01". The year is the part that is always right.
        match = _YEAR.match(raw)
        return {"value": match.group(1)} if match else None
    return {"value": raw}
