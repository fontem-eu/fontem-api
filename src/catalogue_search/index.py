"""The data catalogue, searchable by what a question is about.

Everything Dargle holds is one entry: each statistical data set (with what its
breakdowns are called), each source that feeds the graph (what it covers, which
records it makes, what it answers), and each documentation article on a data
store. A question finds them three ways at once:

  * its own words, in the entry's title, description and breakdowns;
  * EuroVoc (thesaurus.py): the words it names widened to their narrower and
    related concepts, so "violence" meets "Rape" and "Serious assault";
  * meaning: LaBSE embeddings of the question and of each entry, which also
    carry a question asked in another language.

Words and meaning are each scaled to 0..1 and added, so an entry found by both
rises above one found by either. Each result says how much of the question it
covers (fit), what it lacks (missing) and how to query it: for a data set, the
dimension values that matched and a query to start from.

What a question is about is its subject words: those EuroVoc names or the
catalogue has somewhere, less the places (every data set is broken down by
country and region, so "in Spain" says where to look, not what for). A word
neither knows ("granted", "risen") cannot be judged and is left out.
"""
from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass, field
from typing import Callable

from src.catalogue_search.thesaurus import Expansion, Thesaurus, phrase, words

logger = logging.getLogger(__name__)

#: Words that say nothing about a subject.
STOPWORDS = frozenset(words(
    "a an and are as at be by did do does for from has have how in is it its many "
    "much of on or the their there this to was were what when where which who why with "
    "data number per total eu european europe country countries member state states year "
    "years show shows rate share level"))
#: Breakdowns that name places, dates and units: every data set has them.
NOT_A_SUBJECT = frozenset({"geo", "time", "freq", "unit", "unit_mult", "unit_measure",
                           "currency", "_dims", "s_adj", "statinfo"})
#: How much a word or phrase counts where it is found.
FIELDS = {"title": 2.0, "breakdown": 1.0, "text": 1.0}
#: How much meaning counts against the words, both scaled to 0..1: enough to
#: order entries the words tie on and to find what no word does, not enough to
#: put what merely sounds alike above what the question names.
DENSE_WEIGHT = 0.5
#: Breakdown values shown per result.
SHOWN_BREAKDOWNS = 8

Embed = Callable[[list[str]], list[list[float]]]


@dataclass
class Entry:  # pylint: disable=too-many-instance-attributes
    """One thing Dargle holds."""

    kind: str  # "dataset", "source" or "doc"
    id: str
    title: str
    text: str = ""
    #: dimension -> {code: label}, for a data set.
    breakdowns: dict[str, dict[str, str]] = field(default_factory=dict)
    how: dict = field(default_factory=dict)
    #: Compared forms, made once.
    title_words: str = ""
    text_words: str = ""
    value_words: dict[tuple[str, str], str] = field(default_factory=dict)

    def prepare(self) -> None:
        self.title_words = f" {phrase(self.title)} "
        self.text_words = f" {phrase(self.text)} "
        self.value_words = {(dim, code): f" {phrase(label)} "
                            for dim, values in self.breakdowns.items()
                            for code, label in values.items()}

    def summary(self) -> str:
        """What is embedded: enough to say what it is about."""
        values = [label for values in self.breakdowns.values() for label in values.values()]
        return f"{self.title}. {self.text[:400]} {'; '.join(values[:40])}"[:1200]


def dataset_entry(row: dict) -> Entry:
    """A statistical data set: its label, theme, notes and breakdowns."""
    labels = row.get("dim_labels") or {}
    named = labels.get("_dims") or {}
    breakdowns = {dim: {str(c): str(v) for c, v in values.items() if isinstance(v, str)}
                  for dim, values in labels.items()
                  if isinstance(values, dict) and dim.lower() not in NOT_A_SUBJECT}
    dims = [d for d in row.get("dim_ids") or [] if d not in ("geo", "time")]
    text = " ".join(filter(None, [row.get("theme"), row.get("notes"),
                                  " ".join(named.get(d, d) for d in dims)]))
    return Entry(
        kind="dataset", id=row["code"], title=row.get("label") or row["code"], text=text,
        breakdowns=breakdowns,
        how={"tool": "query_graph", "lang": "sql", "dataset_code": row["code"],
             "dimensions": {d: named.get(d, d) for d in dims},
             "regions": f"NUTS levels {row.get('nuts_levels')}" if row.get("nuts_levels") else None,
             "time": row.get("time_unit"), "source": row.get("source")})


def _first_sentence(text: str | None, limit: int = 240) -> str:
    """Enough of a long description to say what it covers."""
    text = " ".join((text or "").split())
    end = text.find(". ")
    return (text if end < 0 else text[:end + 1])[:limit]


#: A source kept outside the graph: the language it is queried in, and the
#: article that gives its prefixes and example queries.
STORES = {"rdf": ("sparql", "store-rdf")}


def source_entry(desc: dict) -> Entry:
    """A source the graph is built from, or another store that can be queried,
    by its own description. The whole of it is searched; a result carries its
    caution, its first sentence and how to query it."""
    parts = [desc.get("summary"), desc.get("coverage"), desc.get("use"),
             " ".join(desc.get("answers") or ()), " ".join(desc.get("entities") or ())]
    how: dict = {"caution": desc.get("caution"), "tool": "query_graph"}
    if desc.get("store") in STORES:
        lang, article = STORES[desc["store"]]
        how |= {"lang": lang, "coverage": _first_sentence(desc.get("coverage")),
                "examples": f"get_doc {article}: its prefixes and example queries"}
    else:
        how |= {"lang": "cypher", "records": list(desc.get("entities") or ()),
                "coverage": _first_sentence(desc.get("coverage")),
                "properties": ("get_schema with labels=<these records> gives their "
                               "properties and links")}
    return Entry(
        kind="source", id=desc.get("producer") or desc.get("label", ""),
        title=desc.get("label") or desc.get("producer", ""),
        text=" ".join(p for p in parts if p), how=how)


def doc_entry(article: dict) -> Entry:
    """A documentation article: how to read a data store."""
    return Entry(kind="doc", id=article["id"], title=article.get("title") or article["id"],
                 text=" ".join([article.get("summary") or "", " ".join(article.get("tags") or ())]),
                 how={"tool": "get_doc", "article_id": article["id"]})


@dataclass
class Scored:
    entry: Entry
    lexical: float = 0.0
    dense: float = 0.0
    fused: float = 0.0
    matched: dict[str, float] = field(default_factory=dict)
    #: The question's subject words it has, itself or through EuroVoc, each as
    #: strongly as the link that led there (1 for the word itself).
    covered: dict[str, float] = field(default_factory=dict)


class CatalogueIndex:
    """The entries, the thesaurus, and (when an embedder answers) their vectors."""

    def __init__(self, entries: list[Entry], thesaurus: Thesaurus,
                 embed: Embed | None = None) -> None:
        self.entries = entries
        for entry in entries:
            entry.prepare()
        self._thesaurus = thesaurus
        self._embed = embed
        self._vectors: list[list[float]] | None = None
        self._warming = threading.Lock()

    def warm(self) -> None:
        """Embed the entries now, so the first question does not wait for it.
        Questions asked meanwhile go by words and EuroVoc alone."""
        if self._embed is None or self._vectors is not None:
            return
        with self._warming:
            if self._vectors is None:
                try:
                    self._vectors = self._embed([e.summary() for e in self.entries])
                except Exception as exc:  # pylint: disable=broad-except
                    logger.warning("catalogue search: entries not embedded (%s)",
                                   type(exc).__name__)

    def _found(self, key: str) -> int:
        """How many entries have a phrase anywhere."""
        padded = f" {key} "
        return sum(1 for e in self.entries
                   if padded in e.title_words or padded in e.text_words
                   or any(padded in v for v in e.value_words.values()))

    def _idf(self, key: str) -> float:
        """Rarer phrases say more: "rape" more than "rate"."""
        return math.log(1 + len(self.entries) / (1 + self._found(key)))

    def _subject(self, own: set[str], expansion: Expansion) -> set[str]:
        """The question's words that say what it is about (see the module)."""
        return {w for w in own - expansion.places if w in expansion.known or self._found(w)}

    def _looked_for(self, query: str, expansion: Expansion) -> dict[str, float]:
        """Phrase -> weight: the question's own words, then EuroVoc's."""
        wanted = {w: 1.0 for w in words(query) if w not in STOPWORDS and len(w) > 2}
        for key, weight in expansion.phrases.items():
            if key not in STOPWORDS and wanted.get(key, 0.0) < weight:
                wanted[key] = weight
        return wanted

    def _lexical(self, wanted: dict[str, float], subject: set[str],
                 expansion: Expansion) -> list[Scored]:
        """Each entry's word score, times the share of the question's subject
        it covers, so "food prices" puts the price index with its food breakdown
        above every other price."""
        idf = {key: self._idf(key) for key in wanted}
        scored = []
        for entry in self.entries:
            hit = Scored(entry)
            for key, weight in wanted.items():
                field_weight = _field_weight(entry, f" {key} ")
                if field_weight:
                    gain = weight * field_weight * idf[key]
                    hit.lexical += gain
                    hit.matched[key] = gain
                    _cover(hit.covered, key, expansion.covers.get(key, {}), subject)
            if subject:
                hit.lexical *= 0.5 + 0.5 * _share(hit, subject)
            scored.append(hit)
        return scored

    def _dense(self, query: str, scored: list[Scored]) -> None:
        if self._embed is None or self._vectors is None:
            return
        try:
            [qvec] = self._embed([query])
        except Exception as exc:  # pylint: disable=broad-except
            # Meaning is one of three ways in; words and EuroVoc still answer.
            logger.warning("catalogue search: no embeddings (%s)", type(exc).__name__)
            return
        for hit, vec in zip(scored, self._vectors):
            hit.dense = _cosine(qvec, vec)

    def search(self, query: str, limit: int = 8) -> dict:
        """The entries that answer a question, best first, with how to query them."""
        expansion = self._thesaurus.expand(query)
        wanted = self._looked_for(query, expansion)
        subject = self._subject({w for w in words(query) if w in wanted}, expansion)
        scored = self._lexical(wanted, subject, expansion)
        self._dense(query, scored)
        fused = _fuse(scored)
        results = [_result(hit, wanted, expansion, subject) for hit in fused[:limit]]
        return {"query": query, "about": expansion.named, "results": results}


def _cover(covered: dict[str, float], key: str, through: dict[str, float],
           subject: set[str]) -> None:
    """Mark the subject words a matched phrase covers: itself, if it is one,
    and those EuroVoc led to it from."""
    for word, weight in [(key, 1.0), *through.items()]:
        if word in subject:
            covered[word] = max(covered.get(word, 0.0), weight)


def _share(hit: Scored, subject: set[str]) -> float:
    """How much of the question's subject an entry covers, 0..1."""
    return sum(hit.covered.values()) / len(subject)


def _field_weight(entry: Entry, padded: str) -> float:
    """Where in an entry a phrase is found, by the weight of the best place."""
    if padded in entry.title_words:
        return FIELDS["title"]
    if padded in entry.text_words:
        return FIELDS["text"]
    if any(padded in v for v in entry.value_words.values()):
        return FIELDS["breakdown"]
    return 0.0


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def _fuse(scored: list[Scored]) -> list[Scored]:
    """Words and meaning, each scaled to 0..1 over the catalogue, added with
    meaning at DENSE_WEIGHT. An entry neither found is left out."""
    top = max((h.lexical for h in scored), default=0.0)
    dense = [h.dense for h in scored if h.dense]
    low, high = (min(dense), max(dense)) if dense else (0.0, 0.0)
    for hit in scored:
        words_part = hit.lexical / top if top else 0.0
        meaning = (hit.dense - low) / (high - low) if hit.dense and high > low else 0.0
        hit.fused = words_part + DENSE_WEIGHT * meaning
    return sorted((h for h in scored if h.lexical > 0 or h.dense > 0), key=lambda h: -h.fused)


def _result(hit: Scored, wanted: dict[str, float], expansion: Expansion,
            subject: set[str]) -> dict:
    entry = hit.entry
    why = [expansion.labels.get(key, key) for key, _ in
           sorted(hit.matched.items(), key=lambda kv: -kv[1])[:6]]
    out = {"kind": entry.kind, "id": entry.id, "title": entry.title, "matched": why}
    if subject:
        # The share of what the question is about that the entry has, so the
        # caller can tell data that answers from data that merely sits nearby.
        out["fit"] = round(_share(hit, subject), 2)
        if subject - hit.covered.keys():
            out["missing"] = sorted(subject - hit.covered.keys())
    else:
        # No word the catalogue or EuroVoc knows: only the ranking can tell.
        out["fit"] = round(min(hit.fused, 1.0), 2)
    out["how"] = {k: v for k, v in entry.how.items() if v}
    if entry.kind == "dataset":
        out["breakdowns"] = _matching_values(entry, wanted)
        out["how"]["example"] = _example(entry, out["breakdowns"])
    return out


def _matching_values(entry: Entry, wanted: dict[str, float]) -> list[dict]:
    """The dimension values the question is about, most relevant first."""
    found = []
    for (dim, code), value_words in entry.value_words.items():
        weight = max((w for key, w in wanted.items() if f" {key} " in value_words), default=0.0)
        if weight:
            found.append((weight, dim, code, entry.breakdowns[dim][code]))
    found.sort(key=lambda f: -f[0])
    return [{"dimension": dim, "code": code, "label": label}
            for _, dim, code, label in found[:SHOWN_BREAKDOWNS]]


def _example(entry: Entry, values: list[dict]) -> str:
    """A first query: the matched value, every other dimension still to be fixed."""
    filters = {v["dimension"]: v["code"] for v in values[:1]}
    others = [d for d in entry.how.get("dimensions", {}) if d not in filters]
    where = f"dataset_code = '{entry.id}'"
    if filters:
        where += f" AND dimensions @> '{_json(filters)}'"
    note = f" -- also fix: {', '.join(others)}" if others else ""
    return (f"SELECT geo_code, time, value, dimensions FROM observation WHERE {where} "
            f"ORDER BY time DESC LIMIT 50{note}")


def _json(obj: dict) -> str:
    return "{" + ", ".join(f'"{k}": "{v}"' for k, v in obj.items()) + "}"
