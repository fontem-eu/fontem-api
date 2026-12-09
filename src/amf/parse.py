"""Read an AMF threshold-crossing notice (BDIF type SPDE) from its text.

The AMF writes these notices to one template since 2006: a header (the
notice number, ``<ISIN>-<suffix>``, the date, the title, the issuer and its
market), a body ("Par courrier reçu le …, la société … a déclaré avoir
franchi en hausse, le …, le seuil de 5% du capital … et détenir N actions …
soit a% du capital et b% des droits de vote de cette société"), tables that
break a holding down holder by holder (at times in dated sections: before
and after an operation), and footnotes under a rule at the foot of each page
(the base capital, who controls whom). Under the same type the AMF also
publishes declarations of intent, exemptions from a mandatory bid,
shareholder pacts and corrections.

Deterministic: regular expressions over the layout text
(``src.amf.text.pdf_text``, pages apart by a form feed), no model. What a
notice says that this does not read stays in its text, which is kept whole.
``PARSER_VERSION`` moves when the output changes, so a load re-reads the
kept notices.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from src.amf.text import PAGE_BREAK

PARSER_VERSION = 5

_MONTHS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
           "septembre", "octobre", "novembre", "décembre")
MONTH = {m: i for i, m in enumerate(_MONTHS, 1)}
DATE = r"(?:1er|\d{1,2})\s+(?:" + "|".join(_MONTHS) + r")\s+\d{4}"
# 1 234 567 / 1.234.567 / 12,34; the groups' space may be a no-break one.
NUM = r"\d{1,3}(?:[ .\u00a0\u202f]\d{3})+(?:,\d+)?|\d+(?:,\d+)?"
_SPACES = re.compile(r"[ \u00a0\u202f]")
#: The four figures a holding carries, in this order everywhere.
FIGURES = ("shares", "pct_capital", "votes", "pct_votes")
SHARES, PCT_CAPITAL, VOTES, PCT_VOTES = FIGURES
_ACTIONS = "actions"
_CAPITAL = "capital"


@dataclass
class Crossing:  # pylint: disable=too-many-instance-attributes
    """One threshold crossing a notice declares, and the holding after it."""
    seq: int
    holder: str | None
    direction: str                      # up | down
    date: str | None
    thresholds: list[float]
    applies_to: str                     # capital | votes | both | mixed
    mode: str | None                    # directement, de concert ...
    shares: float | None
    votes: float | None
    pct_capital: float | None
    pct_votes: float | None
    text: str
    thresholds_capital: list[float] = field(default_factory=list)
    thresholds_votes: list[float] = field(default_factory=list)


@dataclass
class Holding:
    """A holding the notice states without a crossing of its own (a
    concert's total, a holder that crossed nothing, a zero after a sale)."""
    seq: int
    shares: float | None
    votes: float | None
    pct_capital: float | None
    pct_votes: float | None
    text: str
    date: str | None = None             # "détenir au 4 juin 2009"


@dataclass
class Position:  # pylint: disable=too-many-instance-attributes
    """One line of a table that breaks a holding down by holder."""
    table: int
    row: int
    section: str | None                 # "Situation au 14 novembre 2013", "Avant …"
    section_date: str | None
    holder: str
    footnotes: list[int]
    shares: float | None
    pct_capital: float | None
    votes: float | None
    pct_votes: float | None
    is_total: bool
    text: str


@dataclass
class Notice:  # pylint: disable=too-many-instance-attributes
    """What a notice says, as far as the template reads."""
    numero: str | None = None
    isin: str | None = None
    isin_suffix: str | None = None
    date: str | None = None
    title: str | None = None
    kind: str = "other"
    issuer: str | None = None
    market: str | None = None
    complement_of: list[str] = field(default_factory=list)
    received: str | None = None
    declarant: str | None = None
    declarant_form: str | None = None
    declarant_address: str | None = None
    declarant_capacity: str | None = None
    declarant_controlled_by: str | None = None
    declarant_footnotes: list[int] = field(default_factory=list)
    correction: bool = False
    cause: str | None = None
    intent: str | None = None
    base_shares: float | None = None
    base_votes: float | None = None
    crossings: list[Crossing] = field(default_factory=list)
    holdings: list[Holding] = field(default_factory=list)
    positions: list[Position] = field(default_factory=list)
    footnotes: dict[int, str] = field(default_factory=dict)
    body: str = ""

    @property
    def status(self) -> str:
        """full: the parties and a figure read; partial: some; none."""
        figures = bool(self.crossings or self.holdings or self.positions)
        if figures and self.declarant and (self.issuer or self.isin):
            return "full"
        return "partial" if figures or self.declarant else "none"


def fr_date(text: str | None) -> str | None:
    """'1er décembre 2026' -> '2026-12-01'."""
    if not text:
        return None
    m = re.match(r"(1er|\d{1,2})\s+(\S+)\s+(\d{4})", text.strip())
    if not m or m.group(2).lower() not in MONTH:
        return None
    day = 1 if m.group(1) == "1er" else int(m.group(1))
    return f"{m.group(3)}-{MONTH[m.group(2).lower()]:02d}-{day:02d}"


def number(text: str | None) -> float | None:
    """'1 234 567' / '5,088' / '1.234.567' -> a float; None if not one."""
    if text is None:
        return None
    raw = _SPACES.sub("", text).strip().rstrip("%")
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", raw):
        raw = raw.replace(".", "")
    try:
        return float(raw.replace(",", "."))
    except ValueError:
        return None


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# ── pages and footnotes ──────────────────────────────────────────────

_RULE = re.compile(r"^\s*_{4,}\s*$")
# The page number, the notice's id, or both on one line.
_PAGE_FOOTER = re.compile(r"^\s*(?:(?:\d{1,3}\s+)?\d{3}C\d{3,5}-[A-Z0-9-]+|\d{1,3})\s*$")


def _pages(text: str) -> list[list[str]]:
    return [page.splitlines() for page in text.split(PAGE_BREAK)]


def _footnote_lines(lines: list[str], notes: dict[int, str]) -> None:
    """Fold a page's footnote lines into ``notes``. The page's first note
    sets the numbering (a page whose notes were missed must not lose the
    next); after it, each note is the one before plus one."""
    current = None
    for line in lines:
        text = line.strip()
        if not text or (_PAGE_FOOTER.match(text) and " " in text):
            continue
        m = re.match(r"^\(?(\d{1,2})\)?(?:\s+(\S.*))?$", text)
        if m and (current is None or int(m.group(1)) == current + 1) and \
                int(m.group(1)) not in notes:
            current = int(m.group(1))
            notes[current] = m.group(2) or ""
        elif _PAGE_FOOTER.match(text):
            continue
        elif current is not None:
            notes[current] = _clean(f"{notes[current]} {text}")


# matched against a line with its trailing space removed
_NOTE_START = re.compile(r"^\s*\(?(\d{1,2})\)?(?:\s+\S.*)?$")
# Where no rule marks the notes, a note starts with its number and a capital
# ("1 Sur la base…", "(2) Contrôlée…"); "1 013 430 droits de vote" is body.
# A lone number is a page number there, never a note.
_NOTE_HEAD = re.compile(r"^\s*\(?(\d{1,2})\)?\s+(?![\d])(?=[A-ZÉÈÀÂÎÔ«(\"“])\S.*$")


def _sequential(lines: list[str], first: int) -> bool:  # pylint: disable=too-many-return-statements
    """True when the numbered lines of ``lines`` run first, first+1, …
    (lines that are not numbered continue a note; page furniture is skipped)."""
    expected = first
    for line in lines:
        text = line.strip()
        m = _NOTE_HEAD.match(line.rstrip())
        if not text or (_PAGE_FOOTER.match(text) and (not text.isdigit() or int(text) != expected)):
            continue
        if m:
            if int(m.group(1)) != expected:
                return False
            expected += 1
    return expected > first


def _notes_start(lines: list[str], notes: dict[int, str]) -> int | None:
    """Where a page's footnotes begin when no rule marks them: the earliest
    line numbered one past the notes already read, from which the numbering
    runs on to the page end. Exactly one past: a body line that starts
    with a figure ("20 dernières séances") must stay body."""
    first = max(notes, default=0) + 1
    for i, line in enumerate(lines):
        m = _NOTE_HEAD.match(line.rstrip())
        if m and int(m.group(1)) == first and _sequential(lines[i:], first):
            return i
    return None


def split_pages(text: str) -> tuple[list[str], dict[int, str]]:
    """The body lines of every page, and the footnotes at each page's foot:
    under its rule, or, without one, the numbered block that ends the page."""
    body: list[str] = []
    notes: dict[int, str] = {}
    for lines in _pages(text):
        cut = next((i for i, line in enumerate(lines) if _RULE.match(line)), None)
        start = cut + 1 if cut is not None else _notes_start(lines, notes)
        if start is None:
            body.extend(lines)
            continue
        body.extend(lines[:cut if cut is not None else start])
        _footnote_lines(lines[start:], notes)
    return body, notes


def _footnote_marks(name: str, notes: dict[int, str]) -> tuple[str, list[int]]:
    """'Agache1' -> ('Agache', [1]) when footnote 1 exists; '(1)' marks too."""
    refs: list[int] = []
    name = name.strip()
    while True:
        m = re.search(r"\((\d{1,2})\)$", name) or re.search(r"(?<=[^\d\s])(\d{1,2})$", name)
        if not m or int(m.group(1)) not in notes:
            break
        refs.insert(0, int(m.group(1)))
        name = name[:m.start()].rstrip().rstrip(" *")
    return name.rstrip(" *"), refs


# ── header ───────────────────────────────────────────────────────────

_TITLE = re.compile(r"^(déclarations?|information|dérogation|pacte|complément|"
                    r"franchissements?|rectificatif|avis|publicité)", re.I)
_DISCLAIMER = ("IL EST RAPPELE", "PUBLICATION DE")


def _disclaimer(line: str) -> bool:
    """The AMF's reminder, accented or not ("IL EST RAPPELÉ/RAPPELE QUE …")."""
    bare = unicodedata.normalize("NFKD", line).encode("ascii", "ignore").decode().upper()
    return bare.startswith(_DISCLAIMER)
_BODY_START = re.compile(r"^(?:\d\s*[-.)]\s*)?(?:Par |Dans sa séance|L[’']Autorité|Le concert|"
                         r"La société|Le groupe)")


def _identity(head: list[str], notice: Notice) -> None:
    """The notice number, the ISIN and its suffix, the date."""
    for line in head[:6]:
        if notice.numero is None and re.fullmatch(r"\d{3}C\d{3,5}", line):
            notice.numero = line
        m = re.match(r"([A-Z]{2}[A-Z0-9]{9}\d)-([A-Z]+\d+)", line)
        if m and notice.isin is None:
            notice.isin, notice.isin_suffix = m.group(1), m.group(2)
        if notice.date is None and re.fullmatch(DATE, line, re.I):
            notice.date = fr_date(line)


def _heading(line: str) -> bool:
    """A sentence, not a company name: four words or more, mostly lower case
    ("Examen des conséquences d'une mise en concert …")."""
    words = line.split()
    lower = sum(1 for w in words if w[:1].islower())
    return len(words) >= 4 and lower * 2 > len(words)


def _header_line(line: str, notice: Notice) -> None:
    """One header line after the title: a second heading, a reference, the
    issuer or its market."""
    if _disclaimer(line):
        return
    if line.startswith("Rectificatif"):
        notice.correction = True
    if line.startswith(("Complément", "Rectificatif")):
        notice.complement_of.extend(re.findall(r"(\d{3}C\d{3,5})", line))
    elif line.startswith("(article"):
        notice.title = f"{notice.title} {line}"
    elif _TITLE.match(line) and notice.issuer is None:
        notice.title = f"{notice.title} / {line}"        # a second heading
    elif line.startswith("("):
        notice.market = notice.market or line.strip("()")
    elif notice.issuer is None and _heading(line):
        notice.title = f"{notice.title} / {line}"        # a heading in other words
    elif notice.issuer is None:
        notice.issuer = line


def header(lines: list[str], notice: Notice) -> int:
    """Fill the header fields; returns the index of the first body line."""
    head = [(i, line.strip()) for i, line in enumerate(lines[:24]) if line.strip()]
    _identity([line for _, line in head], notice)
    title_at = next((i for i, line in head if _TITLE.match(line)), None)
    if title_at is None:
        # a title in other words ("Examen de la mise en œuvre éventuelle d'une
        # offre publique de retrait"): the first line after the date
        dated = next((n for n, (_, line) in enumerate(head) if re.fullmatch(DATE, line, re.I)),
                     None)
        after = head[dated + 1:] if dated is not None else []
        title_at = next((i for i, line in after if not _disclaimer(line)), None)
    if title_at is None:
        return 0
    notice.title = lines[title_at].strip()
    for i, line in head:
        if i <= title_at:
            continue
        if _BODY_START.match(line):
            return i
        _header_line(line, notice)
    return title_at + 1


def _kind(title: str, suffix: str | None, body: str) -> str:
    """crossing, intent, exemption, pact, participation, correction, other."""
    low = title.lower()
    rules = (("franchissement" in low, "crossing"), ("intention" in low, "intent"),
             ("dérogation" in low or (suffix or "").startswith("DER"), "exemption"),
             (any(w in low for w in ("pacte", "clause", "convention")), "pact"),
             ("participation" in low, "participation"),
             ("rectific" in low or "rectifi" in body[:400].lower(), "correction"))
    return next((kind for hit, kind in rules if hit), "other")


# ── tables ───────────────────────────────────────────────────────────

_COLUMN_WORDS = (("pct_both", r"%\s*(?:du\s*)?capital\s*et\s*(?:des\s*)?droits\s*de\s*vote"),
                 ("both", r"actions\s*et\s*droits\s*de\s*vote"),
                 (PCT_VOTES, r"%\s*(?:des\s*)?droits\s*de\s*vote|%\s*ddv|%\s*droits"),
                 (VOTES, r"droits\s*de\s*vote|ddv"),
                 (PCT_CAPITAL, r"%\s*(?:du\s*)?capital"),
                 (SHARES, _ACTIONS))
#: What a column fills: a combined column fills two fields.
_COLUMN_FIELDS = {**{f: (f,) for f in FIGURES}, "both": (SHARES, VOTES),
                  "pct_both": (PCT_CAPITAL, PCT_VOTES)}
_FIGURE = re.compile(r"^-?[\d ,.\u00a0\u202f%]+$|^-$|^(?:ns|n\.s\.|nd|n\.d\.|n/a)$", re.I)
_TOTALS = ("total", "sous-total", "sous total")
_SECTION = re.compile(r"^(situation|avant|après|au \d|à l[’']issue|post|pré)", re.I)


def _columns(header_text: str) -> list[str]:
    """The table's numeric columns, left to right, from its header text."""
    found: list[tuple[int, str]] = []
    taken: list[tuple[int, int]] = []
    for name, pattern in _COLUMN_WORDS:
        m = next((m for m in re.finditer(pattern, header_text, re.I)
                  if not any(a <= m.start() < b for a, b in taken)), None)
        if m:
            taken.append((m.start(), m.end()))
            found.append((m.start(), name))
    return [name for _, name in sorted(found)]


def _cells(line: str) -> tuple[str, list[str]] | None:
    """A table line as (label, figures): columns are two spaces apart."""
    parts = [p for p in re.split(r"\s{2,}", line.strip()) if p]
    if len(parts) < 2 or not all(_FIGURE.match(p) for p in parts[1:]):
        return None
    if not any(ch.isdigit() for ch in "".join(parts[1:])):
        return None
    return parts[0], parts[1:]


def _is_table_header(line: str) -> bool:
    """Column titles: "Actions" and a "%", wide gaps between them, no
    figure, and the line starts with a column word (prose does not)."""
    text = line.strip()
    if not (re.search(_ACTIONS, text, re.I) and "%" in text):
        return False
    if re.search(r"\d,\d+\s*%|\b(soit|détenir|détient)\b", text):
        return False
    gaps = len(re.findall(r"\S\s{3,}(?=\S)", text))
    return gaps >= 2 or (gaps == 1 and bool(re.match(r"(actions|nombre|%|droits)", text, re.I)))


@dataclass
class _Table:
    """The table being read: its number, columns and current section."""
    number: int
    columns: list[str]
    section: str | None = None
    section_date: str | None = None
    rows: int = 0


def _row(table: _Table, label: str, figures: list[str], line: str,
         notes: dict[int, str]) -> Position:
    name, refs = _footnote_marks(label, notes)
    values: dict[str, float | None] = dict.fromkeys(FIGURES)
    if len(figures) == len(table.columns):
        for col, cell in zip(table.columns, figures):
            for key in _COLUMN_FIELDS[col]:
                values[key] = number(cell)
    table.rows += 1
    return Position(table=table.number, row=table.rows, section=table.section,
                    section_date=table.section_date, holder=name, footnotes=refs,
                    is_total=name.lower().startswith(_TOTALS),
                    text=line.strip(), **values)


def _section(table: _Table, label: str, notes: dict[int, str]) -> None:
    # "Situation au 20 décembre 20124": the year, then footnote 4
    m = re.search(r"(\d{4})(\d{1,2})$", label)
    if m and int(m.group(2)) in notes:
        label = label[:m.start(2)]
    table.section = _footnote_marks(label, notes)[0]
    table.section_date = fr_date(next(iter(re.findall(DATE, label)), None))


def _table_lines(lines: list[str], start: int, table: _Table, notes: dict[int, str],
                 out: list[Position]) -> int:
    """Read rows after a header; returns the index after the table."""
    j = start
    while j < len(lines):
        line = lines[j]
        cells = _cells(line)
        label = cells[0] if cells else line.strip()
        if label and _SECTION.match(label) and len(label) < 120:
            _section(table, label, notes)
            if cells:      # "Situation au 9 mai 2013   143 833 705   36,83": the subject's
                out.append(_row(table, "", cells[1], line, notes))
        elif cells:
            out.append(_row(table, cells[0], cells[1], line, notes))
        elif label and table.rows and not _name_goes_on(out[-1], label, lines[j + 1:j + 4]):
            return j
        j += 1
    return j


def _name_goes_on(last: Position, label: str, following: list[str]) -> bool:
    """A short line inside a table, before another row, ends the last row's
    name ("Sous total Colony" / "Capital"); True when it did."""
    if not _wrapped(label, following):
        return False
    last.holder = f"{last.holder} {label}"
    last.is_total = last.holder.lower().startswith(_TOTALS)
    return True


def _wrapped(label: str, following: list[str]) -> bool:
    """A short line inside a table, before another row: the end of the last
    row's name ("Capital", "(en qualité de société de")."""
    return len(label) < 60 and len(label.split()) <= 6 and any(_cells(f) for f in following)


def tables(lines: list[str], notes: dict[int, str]) -> list[Position]:
    """Every holder-by-holder table of the body."""
    out: list[Position] = []
    count = 0
    i = 0
    while i < len(lines):
        if not _is_table_header(lines[i]):
            i += 1
            continue
        joined = lines[i]
        if i + 1 < len(lines) and not _cells(lines[i + 1]):
            joined = f"{joined} {lines[i + 1]}"       # a wrapped header
        columns = _columns(joined)
        if len(columns) < 2:
            i += 1
            continue
        count += 1
        i = _table_lines(lines, i + 1, _Table(count, columns), notes, out)
    return out


# ── body ─────────────────────────────────────────────────────────────

_CROSSING = re.compile(
    r"(?P<mode>(?:individuellement|directement(?: et indirectement)?|indirectement|"
    r"de concert(?: avec [^,;]{1,120})?|par l[’']intermédiaire [^,;]{1,120})\s+)?"
    r"(?:à la |en )(?P<dir>hausse|baisse)"
    r"(?:[^.;]{0,200}?,?\s*le (?P<date>" + DATE + r"))?[^;]{0,300}?"
    r"les? seuils? (?:de |des )?(?P<thr>[^;]{0,120}?)"
    r"(?P<what>du capital(?: et des droits de vote)?|des droits de vote(?: et du capital)?)"
    r"(?:(?P<rest>[^;]{0,500}?)(?:soit|représentant) (?P<pc>" + NUM + r") ?%\s*du capital"
    r"(?: et (?:(?P<pv>" + NUM + r") ?%\s*(?:\(\d{1,2}\)\s*)?)?des droits de vote)?)?",
    re.S | re.I)
_TO_ZERO = re.compile(r"ne plus détenir[^.;]{0,120}?aucun(?:e)? (?:action|titre|droit)", re.I)
_HOLDING = re.compile(
    r"(?:détenir|détient|détenait|détenaient|détiennent)[^;]{0,300}?(?P<sh>" + NUM + r") actions"
    r"(?P<rest>[^;]{0,300}?)(?:soit|représentant) (?P<pc>" + NUM + r") ?%\s*du capital"
    r"(?: et (?:(?P<pv>" + NUM + r") ?%\s*(?:\(\d{1,2}\)\s*)?)?des droits de vote)?",
    re.S | re.I)
_DECLARANT = re.compile(
    r"Par (?:un |deux |des )?(?:courriers?|lettres?|courriel)[^,]*?(?:" + DATE + r")?[^,]*?,\s*"
    r"(?:(?:complétés?|reçus?)[^,]*,\s*){0,3}(?P<who>.{3,700}?)\s+"
    r"(?:a|ont) (?:déclaré|précisé|effectué)",
    re.S)
_FORMS = ("la société en commandite par actions",
          "la société par actions simplifiée unipersonnelle",
          "la société par actions simplifiée", "la société anonyme", "la société européenne",
          "la société à responsabilité limitée", "la société civile",
          "la société", "le fonds commun de placement", "le fonds", "la fondation",
          "l[’']établissement public", "la caisse", "le groupe")
# "de droit suisse", "de droit des Iles Caïmans", "de droit de l'état du
# Delaware": after a form, the law it is under (a place of one word, or one
# of a few of two)
_PLACES2 = r"(?:Iles|Îles) (?:Caïmans|Vierges|Marshall|Cook)|Hong Kong|(?:Ile|Île) de Man"
_DE_DROIT = re.compile(
    r"de droit\s+(?:(?:des|du|de la|de)\s+|d[’']|"
    r"de l[’'](?:[ée]tat|Etat)\s+(?:(?:du|de la|de)\s+|d[’'])?)?"
    r"(?:" + _PLACES2 + r"|(?-i:[a-zéèêëïîôûç][\w-]*)|(?-i:[A-ZÉÎ])[\w’'-]*)\s+", re.I)
_CAPACITY = re.compile(r"\bagissant (?:pour le compte|en qualité|de concert)", re.I)
_FRACTIONS = (("2/3", 66.67), ("deux tiers", 66.67), ("1/3", 33.33), ("tiers", 33.33),
              ("moitié", 50.0))
_ABBREVIATION = re.compile(r"(?:\b[A-Z]|M|Mme|Mmes|MM|Me|Dr|St|n°|art|cf|ex|al|etc|S\.A|N\.V|"
                           r"r\.l|Inc|Ltd|Corp|Co|Cie|B\.V|S\.p\.A|L\.P|Pte)$")


def clauses(body: str) -> list[str]:
    """The body cut at semicolons and at full stops that end a sentence
    (not "M.", "S.A.", "1.234"): figure patterns run inside one clause, so
    their gaps stay short however long the notice."""
    out: list[str] = []
    for part in body.split(";"):
        start = 0
        for m in re.finditer(r"\.\s+(?=[A-ZÉÈÀÂÎÔÛÇ«(])", part):
            if _ABBREVIATION.search(part[start:m.start()]):
                continue
            out.append(part[start:m.start() + 1])
            start = m.end()
        out.append(part[start:])
    return [c.strip() for c in out if c.strip()]


def strip_form(name: str) -> tuple[str | None, str]:
    """('la société anonyme de droit espagnol', 'X') from 'la société
    anonyme de droit espagnol X'."""
    for form in _FORMS:
        m = re.match(rf"^{form}\s+", name, re.I)
        # "la Société Générale": a capital after the article makes the form
        # part of the name
        if m and (name[:m.end()].split() + ["x", "x"])[1][:1].islower():
            law = _DE_DROIT.match(name, m.end())
            end = law.end() if law else m.end()
            return name[:end].strip(), name[end:]
    return None, name


def _thresholds(text: str) -> list[float]:
    """'5%, 10% et 15%' -> [5, 10, 15]; '1/3', 'des deux tiers', 'la moitié' too."""
    found: list[tuple[int, float]] = []
    rest = text
    for word, value in _FRACTIONS:
        found.extend((m.start(), value) for m in re.finditer(re.escape(word), rest))
        rest = rest.replace(word, " " * len(word))
    for m in re.finditer(r"(" + NUM + r")\s*%", rest):
        value = number(m.group(1))
        if value is not None:
            found.append((m.start(), value))
    return [v for _, v in sorted(found)]


def _figure(m: re.Match, name: str) -> float | None:
    return number(m.group(name)) if m.group(name) else None


def _votes_pct(m: re.Match) -> float | None:
    """% of votes: given, or the same as capital when the notice says
    "x% du capital et des droits de vote"."""
    if m.group("pv"):
        return number(m.group("pv"))
    if m.group("pc") and "du capital et des droits de vote" in m.group(0):
        return number(m.group("pc"))
    return None


def _count(rest: str | None, pattern: str) -> float | None:
    found = re.search(r"(" + NUM + r") " + pattern, rest or "")
    return number(found.group(1)) if found else None


def _votes(rest: str | None, shares: float | None) -> float | None:
    """The votes: "représentant N droits de vote", or as many as the shares
    ("représentant autant de droits de vote")."""
    if re.search(r"représentant autant de droits de vote", rest or ""):
        return shares
    return _count(rest, "droits de vote")


@dataclass
class _Party:
    """A declarant or holder as written."""
    name: str | None
    form: str | None = None
    capacity: str | None = None
    controlled_by: str | None = None
    footnotes: list[int] = field(default_factory=list)


def party(raw: str, notes: dict[int, str]) -> _Party:
    """Name, legal form, capacity ("agissant pour le compte de …"), who
    controls it ("contrôlée par …") and footnote marks of a declarant or
    holder."""
    name = re.sub(r"\([^)]*\)", " ", raw)
    if re.search(r":\s*[-–•]|\s•\s|destinataire.*:", name):
        name = re.split(r":\s*|\s•\s*", name)[-1]      # the last bullet's subject
    name = re.sub(r"^\s*(?:\d\.|[-–•])\s*", "", _clean(name))
    out = _Party(None)
    m = _CAPACITY.search(name)
    if m:
        out.capacity, name = name[m.start():].strip(" ,"), name[:m.start()].rstrip(" ,")
    m = re.search(r",?\s+contrôlée?\s+(?:par|à \d+\s?% par)\s+", name)
    if m:
        out.controlled_by, name = name[m.end():].strip(" ,"), name[:m.start()].rstrip(" ,")
    out.form, name = strip_form(name.strip(" ,"))
    name = re.sub(r"^(?:la|le|les|l[’'])\s*(?=[A-ZÉÈÀ])", "", name.strip(" ,"))
    name, out.footnotes = _footnote_marks(name, notes)
    out.name = name[:300] or None
    return out


def _declarant(body: str, notice: Notice) -> None:
    d = _DECLARANT.search(body) \
        or re.search(r"(?:a|ont) été informée? par (?P<who>.{3,300}?) "
                     r"(?:que|de la|du|qu[’'])", body) \
        or re.search(r"(?P<who>(?:Le|La) concert composé de .{3,400}?) "
                     r"(?:détenait|détient|a déclaré|ont déclaré)", body)
    if not d:
        return
    # the address: the parenthesis that holds a postcode
    address = next((g for g in re.findall(r"\(([^()]*)\)", d.group("who"))
                    if re.search(r"\d{4,5}", g)), None)
    notice.declarant_address = _clean(address) if address else None
    who = party(d.group("who"), notice.footnotes)
    (notice.declarant, notice.declarant_form, notice.declarant_capacity,
     notice.declarant_controlled_by, notice.declarant_footnotes) = (
        who.name, who.form, who.capacity, who.controlled_by, who.footnotes)


def _bullet_subject(before: str, notes: dict[int, str]) -> str | None:
    """The subject of a crossing listed as a bullet ("- M. X a déclaré
    avoir franchi …"), or None when the crossing is the declarant's own."""
    parts = re.split(r"(?:^|\s)[-–•]\s+", re.sub(r"\([^)]*\)", "", before))
    if len(parts) < 2 or re.match(r"Par (?:un |des )?(?:courrier|lettre)", parts[-1].strip()):
        return None      # "1 - Par courrier …": a numbered paragraph, the declarant's own
    who = parts[-1].strip()
    verb = re.search(r"\s(?:a|ont)\s+(?:déclaré|franchi|précisé|informé)", who)
    if verb:
        who = who[:verb.start()]
    return party(who, notes).name


def _applies_to(what: str) -> str:
    if " et " in what:
        return "both"
    return _CAPITAL if _CAPITAL in what else "votes"


_MORE_THRESHOLDS = re.compile(
    r",?\s+et\s+(?:de\s+|des\s+)?(?P<thr>(?:\d|1/3|2/3|deux|tiers|moitié)[^;]{0,80}?)"
    r"(?P<what>du capital(?: et des droits de vote)?|des droits de vote(?: et du capital)?)")


def _threshold_groups(m: re.Match, clause: str) -> tuple[list[float], list[float]]:
    """(of the capital, of the votes): the first group and any that follow
    it ("… et de 15% du capital", "… et 20%, 25% … du capital et des droits")."""
    groups = [(m.group("thr"), m.group("what"))]
    at = m.end("what")
    while (more := _MORE_THRESHOLDS.match(clause, at)) is not None:
        groups.append((more.group("thr"), more.group("what")))
        at = more.end()
    capital: list[float] = []
    votes: list[float] = []
    for thr, what in groups:
        values = _thresholds(thr)
        if _CAPITAL in what:
            capital.extend(values)
        if "droits de vote" in what:
            votes.extend(values)
    return capital, votes


def _crossing_figures(m: re.Match, clause: str) -> tuple[dict[str, float | None], str]:
    """The holding after a crossing, and the text it was read from: zero
    when the clause says "ne plus détenir … aucun titre"."""
    if m.group("pc") is None and _TO_ZERO.search(clause):
        return dict.fromkeys(FIGURES, 0.0), clause
    rest = m.group("rest")
    shares = _count(rest, _ACTIONS)
    return {SHARES: shares, VOTES: _votes(rest, shares),
            PCT_CAPITAL: _figure(m, "pc"), PCT_VOTES: _votes_pct(m)}, m.group(0)


def _crossing(seq: int, m: re.Match, clause: str, notice: Notice,
              fallback: str | None) -> Crossing:
    figures, text = _crossing_figures(m, clause)
    mode = m.group("mode")
    capital, votes = _threshold_groups(m, clause)
    both = sorted(set(capital) | set(votes), key=(capital + votes).index)
    applies = _applies_to(m.group("what"))
    first = len(_thresholds(m.group("thr"))) * (2 if applies == "both" else 1)
    if len(capital) + len(votes) > first:      # more groups followed the first
        applies = "both" if capital == votes else "mixed"
    before = clause[:m.start()]
    return Crossing(
        seq=seq,
        holder=(_bullet_subject(before, notice.footnotes)
                or _clause_subject(before, notice.footnotes) or notice.declarant),
        direction="up" if m.group("dir").lower() == "hausse" else "down",
        date=fr_date(m.group("date")) or fallback,
        thresholds=both, applies_to=applies, thresholds_capital=capital, thresholds_votes=votes,
        mode=_clean(mode) if mode else None, text=text, **figures)


_SUBJECT_LEAD = re.compile(r"^(?:Par ailleurs|En outre|De plus|De même|Par le même courrier)"
                           r"\s*,\s*", re.I)


def _clause_subject(before: str, notes: dict[int, str]) -> str | None:
    """The subject of "<X> a/ont déclaré avoir franchi" in the crossing's own
    sentence, when it is not the letter's ("Par courrier …, X a déclaré" is
    the declarant's): "Par ailleurs, M. A, M. B et la société C ont déclaré
    avoir franchi de concert …"."""
    verb = None
    for verb in re.finditer(r"\s(?:a|ont)\s+(?:déclaré|précisé)", before):
        pass
    if verb is None:
        return None
    who = _SUBJECT_LEAD.sub("", before[:verb.start()].strip())
    if not who or who[0].islower() or re.search(
            r"Par (?:un |deux |des )?(?:courriers?|lettres?|courriel)", who):
        return None      # the letter's own declarant, or a sentence cut short
    return party(who, notes).name


def _crossings(parts: list[str], notice: Notice) -> None:
    preamble = re.search(r"(?:intervenus? le|en date du) (" + DATE + r")", notice.body)
    fallback = fr_date(preamble.group(1)) if preamble else None
    found = [(m, clause) for clause in parts for m in _CROSSING.finditer(clause)]
    notice.crossings = [_crossing(seq, m, clause, notice, fallback)
                        for seq, (m, clause) in enumerate(found, 1)]


def _holdings(parts: list[str], notice: Notice) -> None:
    seq = 0
    for clause in parts:
        if _CROSSING.search(clause):
            continue
        for m in _HOLDING.finditer(clause):
            seq += 1
            shares = number(m.group("sh"))
            dated = re.search(r"\b(?:au|à la date du) (" + DATE + r")", m.group(0))
            notice.holdings.append(Holding(
                seq=seq, shares=shares, votes=_votes(m.group("rest"), shares),
                pct_capital=number(m.group("pc")), pct_votes=_votes_pct(m), text=m.group(0),
                date=fr_date(dated.group(1)) if dated else None))
    zero_crossing = any(_TO_ZERO.search(c.text) for c in notice.crossings)
    if _TO_ZERO.search(notice.body) and not zero_crossing:
        notice.holdings.append(Holding(seq=seq + 1, shares=0.0, votes=0.0, pct_capital=0.0,
                                       pct_votes=0.0, text="ne plus détenir aucune action"))


def _extras(notice: Notice) -> None:
    """When the AMF received it, the cause, the declaration of intent."""
    body = notice.body
    m = re.search(r"Par (?:un |des )?(?:courriers?|lettres?|courriel)s? (?:reçus? le|du) "
                  r"(" + DATE + r")", body, re.I)
    notice.received = fr_date(m.group(1)) if m else None
    cause = re.search(r"(Ce(?:s)? franchissements? de seuils? résult\w+ [^.]*\.)", body)
    notice.cause = cause.group(1) if cause else None
    # "la déclaration d'intention suivante a été effectuée : « … »", or
    # "… a effectué la déclaration d'intention suivante : « … »"
    intent = re.search(r"déclaration d[’']intention suivante[^:«]{0,80}[:«]\s*(.{20,8000})",
                       body, re.S)
    notice.intent = intent.group(1).strip()[:8000] if intent else None


def _base(notice: Notice) -> None:
    for text in notice.footnotes.values():
        m = re.search(r"capital (?:social )?(?:composé|estimé)[^0-9;]{0,40}? de (" + NUM +
                      r") actions représentant (" + NUM + r"|autant)(?: de)? droits de vote", text)
        if m:
            notice.base_shares = number(m.group(1))
            votes = m.group(2)
            notice.base_votes = notice.base_shares if votes == "autant" else number(votes)
            return


def parse(text: str) -> Notice:
    """Everything the template reads from a notice's layout text."""
    notice = Notice()
    body_lines, notice.footnotes = split_pages(text)
    start = header(body_lines, notice)
    lines = body_lines[start:]
    notice.positions = tables(lines, notice.footnotes)
    prose = [line for line in lines if not _cells(line) and not _is_table_header(line)
             and not _PAGE_FOOTER.match(line.strip() or "x")]
    notice.body = _clean(" ".join(prose))
    _declarant(notice.body, notice)
    for position in notice.positions:
        if not position.holder:
            position.holder = notice.declarant or ""
    parts = clauses(notice.body)
    _crossings(parts, notice)
    _holdings(parts, notice)
    _extras(notice)
    notice.kind = "correction" if notice.correction else _kind(
        notice.title or "", notice.isin_suffix, notice.body)
    if notice.issuer is None:
        m = re.search(r"de la société ([A-Z0-9][A-Z0-9 &'’.,()-]{1,80}?) et (?:détenir|détient)",
                      notice.body)
        notice.issuer = m.group(1).strip() if m else None
    _base(notice)
    return notice
