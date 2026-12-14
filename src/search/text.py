"""Words: how a query and a name are compared, whatever the language.

A reader's query is not translated. What it is matched against is: every
stored translation of a title or a name. So the comparison has to hold in 24
languages without knowing which one it is looking at.

* **Folded.** Case, accents and the final sigma never decide a match:
  "violacoes" finds "Violações", "ΔΗΜΟΣ" finds "Δήμος".
* **Word forms by shared beginning, not by stemmer.** A stemmer needs the
  language, and Postgres's Portuguese one does not even bring "violações" and
  "violação" together. Taking a common ending off (``stem``) and matching what
  starts the same does.
* **Scored by what matched** (``quality``): the same word beats another form
  of it, which beats a word that merely starts the same.

The same file lives in fontem-community-api, which scores data stories with
it: the two services put their results in one list. ``tests/fixtures/
search_quality.json`` holds the cases both must answer alike.
"""
from __future__ import annotations

import functools
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable

#: Words of a query that are looked up. A longer one is a pasted sentence;
#: every word is two clauses in each of up to fifty fields, and Lucene takes
#: 1,024.
MAX_WORDS = 8

#: What accent folding cannot take apart: letters with no base letter. The
#: same pairs as Lucene's ASCIIFoldingFilter, which the graph's indexes use.
_LETTERS = (("ø", "o"), ("đ", "d"), ("ł", "l"), ("æ", "ae"), ("œ", "oe"), ("ß", "ss"),
            ("þ", "th"), ("ð", "d"), ("ı", "i"), ("ħ", "h"), ("ŧ", "t"), ("ς", "σ"), ("ŀ", "l"))

#: The accents a decomposed letter leaves behind, in the alphabets of Europe
#: and Vietnamese.
_MARKS = ("\u0301\u0300\u0302\u0303\u0308\u0327\u030c\u0328\u0307\u0304\u0306\u030a\u030b"
          "\u0326\u0309\u0323\u031b\u0313\u0314\u0342\u0345")

_WORD = re.compile(r"[^\W_]+", re.UNICODE)

#: Endings taken off a word before comparing beginnings, longest first:
#: plurals, cases and genders of the EU's languages, after folding. Only one
#: comes off, and never so much that fewer than ``_MIN_STEM`` letters remain.
_ENDINGS = tuple(sorted({
    # Romance: violações/violação, hospitais/hospital, scuole/scuola
    "oes", "aes", "ais", "eis", "ois", "iones", "ion", "ioni", "ione",
    "aux", "al", "as", "os", "es", "is", "ao", "a", "o", "e", "i", "s",
    "ului", "ilor", "elor", "ul", "ii",
    # Germanic: Schulen/Schule, skolor/skola, sygehuse/sygehus
    "erna", "arna", "orna", "erne", "ene", "ern", "en", "er", "et", "ar", "or", "n", "t",
    # Slavic, Baltic
    "ami", "ach", "ech", "ich", "ych", "ow", "om", "em", "ie", "y", "u", "ov", "ove",
    "iem", "ams", "ai", "us", "ui", "iu",
    "ej", "ego", "emu", "ym", "ymi", "im", "imi", "eho", "ega", "og", "oga",
    # Finnish, Estonian, Hungarian
    "ssa", "lla", "sta", "jen", "ien", "id", "ok", "ek", "ak", "k",
    # Greek
    "ουσ", "εισ", "ησ", "οσ", "ασ", "εσ", "ων", "ου", "οι", "ια", "ιο", "ο", "α", "η", "ι",
    # Bulgarian
    "ите", "ата", "ята", "ия", "ът", "ят", "та", "то", "те", "и", "а", "я", "о", "е",
}, key=lambda e: (-len(e), e)))
_ENDING_SET = frozenset(_ENDINGS) | {""}
_MIN_STEM = 4

#: A word shorter than this is matched whole: too many words start with it.
_MIN_PREFIX = 4


def fold(text: str) -> str:
    """``text`` without case, accents or final sigma.

    Letter by letter rather than by one pattern or table: a search folds two
    million characters of other languages, and most texts have few of these
    (2,812 texts in 25 languages: 33 ms, against 117 ms).
    """
    folded = (text or "").casefold()
    if folded.isascii():
        return folded
    folded = unicodedata.normalize("NFKD", folded)
    for mark in _MARKS:
        if mark in folded:
            folded = folded.replace(mark, "")
    for letter, plain in _LETTERS:
        if letter in folded:
            folded = folded.replace(letter, plain)
    return folded


def words(text: str) -> list[str]:
    """The folded words of ``text``, in order."""
    return _WORD.findall(fold(text))


def stem(word: str) -> str:
    """What other forms of ``word`` start with: it, less one common ending."""
    if len(word) <= _MIN_STEM:
        return word
    for ending in _ENDINGS:
        if len(word) - len(ending) >= _MIN_STEM and word.endswith(ending):
            return word[:-len(ending)]
    return word


#: Words that join others in the site's languages, folded. They say nothing
#: about a name ("Câmara Municipal de Lisboa" is its "Lisbon City Council"),
#: and millions of texts have them. A name that is nothing else keeps them.
_JOINING = frozenset((
    # The English ones the graph's folding analyzer drops by itself.
    "a an and are as at be but by for if in into is it no not of on or such that the their then"
    " there these they this to was will with"
    " de do da dos das del la el los las y e o os um uma para por com em ao aos"    # pt es
    " le les des du et un une pour au aux sur dans par l d"                         # fr
    " di il lo gli della delle dei degli dell per con nel alla"                     # it
    " der die den dem und fur von zu im am zur zum ein eine"                        # de
    " van het een voor met te aan"                                                  # nl
    " og och af av til till for pa i en et ett den det"                             # da sv
    " w z na i dla do ze od v ve za s k pro a u po"                                 # pl cs sk hr sl
    " si din cu pe ale al"                                                          # ro
    " es az egy ja ir un par"                                                       # hu fi lt lv
    " και του τησ των το τα στο στη στην για με η ο οι"                             # el
    " и на за от в с по").split())                                                  # bg


def _telling(tokens: list[str]) -> list[str]:
    """``tokens`` without the joining words, unless that is all there is."""
    return [t for t in tokens if t not in _JOINING] or tokens


# ── The stores' query languages ────────────────────────────────────────

_GREEK_VOWELS = {"α": "ά", "ε": "έ", "η": "ή", "ι": "ί", "ο": "ό", "υ": "ύ", "ω": "ώ"}
_GREEK = re.compile(r"[Ͱ-Ͽ]")
_CYRILLIC = re.compile(r"[\u0400-\u04ff]")

#: The English words the graph's folding analyzer drops from names and
#: queries alike. Asking for one asks for nothing.
_ANALYZER_DROPS = frozenset(
    "a an and are as at be but by for if in into is it no not of on or such that the their then"
    " there these they this to was will with".split())


def _greek_spellings(word: str) -> list[str]:
    """A Greek word as its index may hold it. The graph's analyzer folds Latin
    accents only, and a Greek word carries one accent at most, so every
    spelling is the bare word and the word accented on each vowel in turn;
    and its last sigma is ``ς`` in a name written in lower case, ``σ`` in one
    written in capitals."""
    spellings = [word]
    for i, letter in enumerate(word):
        if letter in _GREEK_VOWELS:
            spellings.append(word[:i] + _GREEK_VOWELS[letter] + word[i + 1:])
    if word.endswith("σ"):
        spellings += [s[:-1] + "ς" for s in spellings]
    return spellings


def _index_words(query: str) -> list[str]:
    """The query's words as the graph's indexes spell them.

    Lucene lowercases and folds Latin letters, and leaves the others alone:
    "й" stays "й" there, where ``fold`` makes it "и".
    """
    out = []
    for raw in _WORD.findall((query or "").lower()):
        plain = fold(raw)
        out.append(plain if plain.isascii() or _GREEK.search(plain) else raw)
    return _telling(out)[:MAX_WORDS]


@dataclass(frozen=True)
class Term:
    """One query word, in every form to ask a full-text index for."""
    forms: tuple[str, ...]
    #: Reads like a country, region or year code ("prt", "pt17", "2024"). The
    #: graph's indexes hold those too, for the filters, so such a word is
    #: asked of the names and titles only.
    code: bool
    #: The language of a word in a script one of the site's languages has to
    #: itself: "el", "bg", or None.
    script: str | None = None


def lucene_terms(query: str, *, typing: bool = False) -> list[Term]:
    """``query`` for the graph's indexes; empty when no word of it is indexed.

    ``typing``: the last word is still being typed, so it matches as a
    beginning however short.
    """
    tokens = _index_words(query)
    unfinished = tokens.pop() if typing and tokens else None
    terms = [_term(token) for token in tokens if token not in _ANALYZER_DROPS]
    return terms + [_term(unfinished, unfinished=True)] if unfinished else terms


def _term(token: str, *, unfinished: bool = False) -> Term:
    """``token`` itself, at four times the weight, or what starts with its stem."""
    script = _script(token)
    begin = token if unfinished else stem(token)
    starts = [begin] if unfinished or len(begin) >= _MIN_PREFIX else []
    whole = [token]
    if script == "el":
        whole = _greek_spellings(token)
        starts = [s for start in starts for s in _greek_spellings(start)]
    return Term(forms=(*(f"{s}^4" for s in whole), *(f"{s}*" for s in starts)),
                code=len(token) <= 3 or any(c.isdigit() for c in token), script=script)


def _script(token: str) -> str | None:
    """The one language of the site that writes in ``token``'s script."""
    if _GREEK.search(token):
        return "el"
    return "bg" if _CYRILLIC.search(token) else None


# ── How well a text answers a query ────────────────────────────────────

#: What a query word is worth when the text has it, another form of it, or
#: only a word that starts like it.
SAME_WORD, SAME_STEM, SAME_START = 1.0, 0.85, 0.5


def _word_match(asked: str, asked_stem: str, found: str, inflects: bool = True) -> float:
    if found == asked:
        return SAME_WORD
    if len(asked_stem) < _MIN_PREFIX or not found.startswith(asked_stem):
        return 0.0
    return SAME_STEM if inflects and _forms_of_one_word(asked, found) else SAME_START


def _forms_of_one_word(one: str, other: str) -> bool:
    """Whether the two differ in their endings only: "hospit-ais" and
    "hospit-al" do, "hospital" and "hospital-ity" do not."""
    shared = 0
    for a, b in zip(one, other):
        if a != b:
            break
        shared += 1
    return any(one[k:] in _ENDING_SET and other[k:] in _ENDING_SET
               for k in range(shared, _MIN_STEM - 1, -1))


@functools.lru_cache(maxsize=512)
def _asked(query: str) -> tuple[tuple[str, str], ...]:
    """The query's words, each with its stem."""
    return tuple((word, stem(word)) for word in _telling(words(query))[:MAX_WORDS])


def quality(query: str, text: str, inflects: bool = True) -> float:
    """How well ``text`` answers ``query``: 0 (not at all) to 1 (it is it).

    The share of the query's words the text has, squared, so half the words
    are worth a quarter; then how much of the text they make up, and whether
    they stand together in the order asked. ``inflects``: False for people's
    names, where "Abramovs" is no form of "Abramovich".
    """
    asked = _asked(query)
    folded = fold(text)
    # Most of an entity's twenty-five languages do not match: a look for the
    # stems anywhere settles those without taking the text apart.
    if not any(begin in folded for _, begin in asked):
        return 0.0
    found = _telling(_WORD.findall(folded))
    matches = [_best_match(word, begin, found, inflects) for word, begin in asked]
    got = sum(value for value, _ in matches)
    if not got:
        return 0.0
    density = len({where for value, where in matches if value}) / len(found)
    together = all(value for value, _ in matches) and _stand_together(asked, found, inflects)
    coverage = (got / len(asked)) ** 2
    return round(coverage * (0.55 + 0.25 * density + (0.2 if together else 0.0)), 4)


def _stand_together(asked: tuple[tuple[str, str], ...], found: list[str], inflects: bool) -> bool:
    """Whether the words asked for follow each other somewhere in ``found``:
    anywhere, because a law's common name closes its title, "… (General Data
    Protection Regulation)", after each of its words has been used before."""
    return any(all(_word_match(word, begin, other, inflects)
                   for (word, begin), other in zip(asked, found[start:]))
               for start in range(len(found) - len(asked) + 1))


def _best_match(word: str, begin: str, found: list[str], inflects: bool) -> tuple[float, int]:
    """What ``word`` is worth in ``found``, and where its best match stands."""
    best, where = 0.0, -1
    for i, other in enumerate(found):
        value = _word_match(word, begin, other, inflects)
        if value > best:
            best, where = value, i
            if value == SAME_WORD:
                break
    return best, where


def has_every_word(query: str, text: str) -> bool:
    """Whether ``text`` has each word of ``query``, in some form."""
    asked, found = _asked(query), words(text)
    return bool(asked) and all(
        any(_word_match(word, begin, other) for other in found) for word, begin in asked)


@dataclass(frozen=True)
class Text:
    """One text an entity can be found by, and what a match on it is worth."""
    value: str
    weight: float = 1.0
    inflects: bool = True


def best_text(query: str, texts: Iterable[Text]) -> tuple[float, str | None]:
    """The best-matching text of an entity: its weighted quality, and it."""
    top, which = 0.0, None
    for text in texts:
        # Nothing this text can score beats what another already did.
        if not text.value or text.weight <= top:
            continue
        value = quality(query, text.value, text.inflects) * text.weight
        if value > top:
            top, which = value, text.value
    return round(top, 4), which
