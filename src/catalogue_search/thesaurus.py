"""EuroVoc, read for search: what a word is about, and what else that covers.

A question says "violence"; the data says "Recorded offences by offence category",
broken down into "Rape", "Sexual assault" and "Serious assault". Nothing in the
words links the two. EuroVoc does: "violence" is related to "crime against
individuals", whose narrower terms are "homicide", "sexual offence" and "physical
aggression". `expand` walks those links from the concepts a question names and
returns what to look for, each phrase weighted by how far it is from the question.

The file is built by src/etl/build_eurovoc.py from the Publications Office.
"""
from __future__ import annotations

import functools
import gzip
import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

FILE = Path(__file__).resolve().parent.parent / "data" / "eurovoc.json.gz"

#: How much a phrase found through each link counts, against the question's own
#: words at 1. Broader terms count least: "social problem" is above violence and
#: unemployment alike, but "European Parliament" is above "Member of the European
#: Parliament", and that is how a question about MEPs finds the Parliament.
WEIGHTS = {"self": 1.0, "nt": 0.8, "nt2": 0.6, "rt": 0.6, "rt_nt": 0.45, "bt": 0.3}
#: Words that are a label somewhere in EuroVoc's 24 languages but never what an
#: English question is about ("the" is a word for tea in one of them).
FUNCTION_WORDS = frozenset("""a about after all also an and any are as at be been before but by can
could did do does done for from had has have how if in into is it its last made many may more most
much must new no not now of on one or other our out over said same see she so some such than that
the their them then there these they this those through to too two under up us very was we were what
when where which while who why will with would year years you""".split())
#: The longest label looked for in a question, in words.
MAX_WORDS = 6

_WORD = re.compile(r"\w+")


def fold(text: str) -> str:
    """Lower case without accents: "Violência" and "violencia" are one word."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def stem(word: str) -> str:
    """An English plural made singular, enough for "offences" to meet
    "offence" and "prices" to meet "price". Short words are left alone."""
    if len(word) <= 4:
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("sses", "shes", "ches", "xes", "zes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def words(text: str) -> list[str]:
    """The words of a text as search compares them."""
    return [stem(w) for w in _WORD.findall(fold(text))]


def phrase(text: str) -> str:
    """A text as one space-separated string of compared words."""
    return " ".join(words(text))


@dataclass
class Expansion:
    """What a question is about, as EuroVoc has it."""

    #: The concepts the question names, by their English label.
    named: list[str] = field(default_factory=list)
    #: Phrase (compared form) -> weight, and phrase -> the English label it came from.
    phrases: dict[str, float] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    #: Phrase -> the question's words it stands for, each as strongly as the link
    #: that led to it: "rape" covers "violence" at WEIGHTS["rt_nt"].
    covers: dict[str, dict[str, float]] = field(default_factory=dict)
    #: The question's words that name a concept, and those that name a place.
    known: set[str] = field(default_factory=set)
    places: set[str] = field(default_factory=set)


class Thesaurus:
    """EuroVoc in memory: every label in every language, and the links."""

    def __init__(self, concepts: dict[str, dict]) -> None:
        self._concepts = concepts
        self._by_label: dict[str, set[str]] = {}
        for cid, concept in concepts.items():
            for labels in concept.get("l", {}).values():
                for label in labels:
                    key = phrase(label)
                    if key:
                        self._by_label.setdefault(key, set()).add(cid)

    def english(self, cid: str) -> list[str]:
        """A concept's English labels, preferred first."""
        return list(self._concepts.get(cid, {}).get("l", {}).get("en", []))

    def _links(self, cid: str, rel: str) -> list[str]:
        return list(self._concepts.get(cid, {}).get(rel, []))

    def named_in(self, text: str) -> list[str]:
        """The concepts whose label appears in a text, longest labels first, a
        word used once: "sexual violence" wins over "violence" inside it."""
        return list(dict.fromkeys(cid for cid, _ in self._named(text)))

    def _named(self, text: str) -> list[tuple[str, tuple[str, ...]]]:
        """Each concept a text names, with the words that name it."""
        found: list[tuple[str, tuple[str, ...]]] = []
        tokens = words(text)
        used = [False] * len(tokens)
        for size in range(min(MAX_WORDS, len(tokens)), 0, -1):
            for start in range(len(tokens) - size + 1):
                if any(used[start:start + size]):
                    continue
                if size == 1 and (len(tokens[start]) < 3 or tokens[start] in FUNCTION_WORDS):
                    continue
                span = tuple(tokens[start:start + size])
                cids = self._by_label.get(" ".join(span))
                if cids:
                    found += [(cid, span) for cid in sorted(cids)]
                    used[start:start + size] = [True] * size
        return found

    def _reach(self, cid: str) -> list[tuple[str, float]]:
        """A named concept and the ones its links lead to, each with its weight."""
        reached = [(cid, WEIGHTS["self"])]
        for narrower in self._links(cid, "nt"):
            reached.append((narrower, WEIGHTS["nt"]))
            reached += [(deeper, WEIGHTS["nt2"]) for deeper in self._links(narrower, "nt")]
        for related in self._links(cid, "rt"):
            reached.append((related, WEIGHTS["rt"]))
            reached += [(narrower, WEIGHTS["rt_nt"]) for narrower in self._links(related, "nt")]
        reached += [(broader, WEIGHTS["bt"]) for broader in self._links(cid, "bt")]
        return reached

    def expand(self, text: str) -> Expansion:
        """The concepts a text names, their narrower, related and broader
        concepts, and the English phrases to look for, each with its weight and
        the words of the text it stands for. A place (EuroVoc's geography
        domain: countries, regions, groups of countries) is marked as one."""
        out = Expansion()
        weights: dict[str, float] = {}
        stands_for: dict[str, list[tuple[tuple[str, ...], float]]] = {}
        for cid, span in self._named(text):
            out.named += [n for n in self.english(cid)[:1] if n not in out.named]
            out.known.update(span)
            if self._concepts.get(cid, {}).get("geo"):
                out.places.update(span)
            for reached, weight in self._reach(cid):
                weights[reached] = max(weights.get(reached, 0.0), weight)
                stands_for.setdefault(reached, []).append((span, weight))
        for cid, weight in weights.items():
            for label in self.english(cid):
                key = phrase(label)
                if not key:
                    continue
                _cover(out.covers.setdefault(key, {}), key, stands_for[cid])
                if out.phrases.get(key, 0.0) < weight:
                    out.phrases[key] = weight
                    out.labels[key] = label
        return out


def _cover(covered: dict[str, float], key: str,
           spans: list[tuple[tuple[str, ...], float]]) -> None:
    """What a phrase found in an entry says of the question's words. A phrase
    that is only part of the words naming a concept ("air" of "air pollution")
    covers itself, not the concept."""
    own = set(key.split())
    for span, weight in spans:
        for word in (own & set(span)) if own < set(span) else span:
            covered[word] = max(covered.get(word, 0.0), weight)


@functools.lru_cache(maxsize=1)
def load(path: Path = FILE) -> Thesaurus:
    """The thesaurus, read once. Empty when the file is missing: search then
    goes by the question's own words and by meaning."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return Thesaurus(json.load(handle)["concepts"])
    except FileNotFoundError:
        return Thesaurus({})
