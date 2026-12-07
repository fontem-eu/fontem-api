"""Read an AMF threshold-crossing notice (BDIF type SPDE) from its text.

The AMF writes these notices to one template since 2006: a header (the
notice number, ``<ISIN>-<suffix>``, the date, the title, the issuer and its
market), a body ("Par courrier reçu le …, la société … a déclaré avoir
franchi en hausse, le …, le seuil de 5% du capital … et détenir N actions …
soit a% du capital et b% des droits de vote de cette société"), tables that
break a concert's holding down holder by holder, and numbered footnotes
(the base capital, who controls whom). Under the same type the AMF also
publishes declarations of intent, exemptions from a mandatory bid,
shareholder pacts and corrections.

Deterministic: regular expressions over the layout text
(``src.amf.text.pdf_text``), no model. What a notice says that this does
not read stays in its text, which is kept whole. ``PARSER_VERSION`` moves
when the output changes, so a load re-reads the cached notices.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

PARSER_VERSION = 1

_MONTHS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
           "septembre", "octobre", "novembre", "décembre")
MONTH = {m: i for i, m in enumerate(_MONTHS, 1)}
DATE = r"(?:1er|\d{1,2})\s+(?:" + "|".join(_MONTHS) + r")\s+\d{4}"
# 1 234 567 / 1.234.567 / 12,34 (thin and no-break spaces too)
NUM = r"\d{1,3}(?:[   .]\d{3})+(?:,\d+)?|\d+(?:,\d+)?"
_SPACES = re.compile(r"[   ]")


@dataclass
class Crossing:  # pylint: disable=too-many-instance-attributes
    """One threshold crossing a notice declares, and the holding after it."""
    seq: int
    holder: str | None
    direction: str                      # up | down
    date: str | None
    thresholds: list[float]
    applies_to: str                     # capital | votes | both
    mode: str | None                    # direct, indirect, de concert ...
    shares: float | None
    votes: float | None
    pct_capital: float | None
    pct_votes: float | None
    text: str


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


@dataclass
class Position:  # pylint: disable=too-many-instance-attributes
    """One line of a table that breaks a holding down by holder."""
    table: int
    row: int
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
    declarant_footnotes: list[int] = field(default_factory=list)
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
    """'1 234 567' / '5,088' -> a float; None if it is not one."""
    if text is None:
        return None
    raw = _SPACES.sub("", text).strip()
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", raw):
        raw = raw.replace(".", "")
    try:
        return float(raw.replace(",", "."))
    except ValueError:
        return None


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# ── header ───────────────────────────────────────────────────────────

_TITLE = re.compile(r"^(déclarations?|information|dérogation|pacte|complément|"
                    r"franchissements?|rectificatif|avis|publicité)", re.I)
_SKIP = ("IL EST RAPPELÉ", "PUBLICATION DE", "(article", "(articles", "Complément",
         "Rectificatif", "Par ", "Dans sa séance")


def _kind(title: str, suffix: str | None, body: str) -> str:  # pylint: disable=too-many-return-statements
    low = title.lower()
    if "franchissement" in low:
        return "crossing"
    if "intention" in low:
        return "intent"
    if "dérogation" in low or (suffix or "").startswith("DER"):
        return "exemption"
    if "pacte" in low or "clause" in low or "convention" in low:
        return "pact"
    if "participation" in low:
        return "participation"
    if "rectific" in low or "rectifi" in body[:400].lower():
        return "correction"
    return "other"


def _header(lines: list[str], notice: Notice) -> int:  # pylint: disable=too-many-branches
    """Fill the header fields; returns the index of the first body line."""
    head = [(i, line.strip()) for i, line in enumerate(lines[:20]) if line.strip()]
    title_at = None
    for i, line in head[:6]:
        if notice.numero is None and re.fullmatch(r"\d{3}C\d{3,5}", line):
            notice.numero = line
        m = re.match(r"([A-Z]{2}[A-Z0-9]{9}\d)-([A-Z]+\d+)", line)
        if m and notice.isin is None:
            notice.isin, notice.isin_suffix = m.group(1), m.group(2)
        if notice.date is None and re.fullmatch(DATE, line, re.I):
            notice.date = fr_date(line)
    for i, line in head:
        if title_at is None and _TITLE.match(line) and not line.startswith(_SKIP[:2]):
            title_at = i
            notice.title = line
            continue
        if title_at is None:
            continue
        if _TITLE.match(line) and notice.issuer is None:
            notice.title = f"{notice.title} / {line}"     # a second heading
            continue
        if line.startswith("Par ") or line.startswith("Dans sa séance") or \
                re.match(r"^(L[’']Autorité|Le concert|La société|Le groupe)", line):
            return i
        cm = re.findall(r"(\d{3}C\d{3,5})", line) if line.startswith("Complément") else []
        notice.complement_of.extend(cm)
        if line.startswith(_SKIP):
            if line.startswith(("(article", "(articles")) and notice.title:
                notice.title = f"{notice.title} {line}"
            continue
        if line.startswith("(") and notice.issuer and notice.market is None:
            notice.market = line.strip("()")
        elif notice.issuer is None and not line.startswith("("):
            notice.issuer = line
        elif line.startswith("(") and notice.issuer is None and notice.market is None:
            notice.market = line.strip("()")
    return (title_at or 0) + 1


# ── footnotes ────────────────────────────────────────────────────────

_SEPARATOR = re.compile(r"^\s*_{4,}\s*$")


def _split_footnotes(lines: list[str]) -> tuple[list[str], dict[int, str]]:
    """The body lines and the numbered footnotes under the rule."""
    cut = next((i for i, line in enumerate(lines) if _SEPARATOR.match(line)), None)
    if cut is None:
        return lines, {}
    notes: dict[int, str] = {}
    current = None
    for line in lines[cut + 1:]:
        text = line.strip()
        if not text or re.fullmatch(r"\d{3}C\d{3,5}-[A-Z0-9-]+", text):
            continue
        m = re.match(r"^\(?(\d{1,2})\)?\s+(\S.*)$", text)
        if m and int(m.group(1)) == (current or 0) + 1:
            current = int(m.group(1))
            notes[current] = m.group(2)
        elif re.fullmatch(r"\(?\d{1,2}\)?", text) and int(text.strip("()")) == (current or 0) + 1:
            current = int(text.strip("()"))       # the number alone on its line
            notes[current] = ""
        elif current is not None:
            notes[current] = _clean(f"{notes[current]} {text}")
    return lines[:cut], notes


# ── tables ───────────────────────────────────────────────────────────

_COLUMN_WORDS = (("pct_votes", r"%\s*(?:des\s*)?droits\s*de\s*vote|%\s*ddv|%\s*droits"),
                 ("votes", r"droits\s*de\s*vote|ddv"),
                 ("pct_capital", r"%\s*(?:du\s*)?capital"),
                 ("shares", r"actions"))


def _columns(header: str) -> list[str]:
    """The table's numeric columns, left to right, from its header text."""
    found: list[tuple[int, str]] = []
    taken: list[tuple[int, int]] = []
    for name, pattern in _COLUMN_WORDS:
        for m in re.finditer(pattern, header, re.I):
            if any(a <= m.start() < b for a, b in taken):
                continue
            taken.append((m.start(), m.end()))
            found.append((m.start(), name))
            break
    return [name for _, name in sorted(found)]


# One flat class for the figures: a nested repeat with spaces on both
# levels backtracks exponentially on a line that almost matches.
_ROW = re.compile(r"^\s*(?P<name>\S.*?\S|\S)\s{2,}(?P<nums>\d[\d\s.,%-]*)$")


def _cells(nums: str) -> list[str]:
    return [c for c in re.split(r"\s{2,}", nums.strip()) if c]


def _footnote_marks(name: str, notes: dict[int, str]) -> tuple[str, list[int]]:
    """'Agache1' -> ('Agache', [1]) when footnote 1 exists; '(1)' marks too."""
    refs: list[int] = []
    name = name.strip()
    while True:
        m = re.search(r"\s*\((\d{1,2})\)$", name) or re.search(r"(?<=[^\d\s])(\d{1,2})$", name)
        if not m or int(m.group(1)) not in notes:
            break
        refs.insert(0, int(m.group(1)))
        name = name[:m.start()].rstrip(" *")
    return name.rstrip(" *"), refs


def _tables(lines: list[str], notes: dict[int, str]) -> list[Position]:  # pylint: disable=too-many-locals
    positions: list[Position] = []
    table = 0
    i = 0
    while i < len(lines):
        header = lines[i]
        if not (re.search(r"actions", header, re.I) and re.search(r"%", header)
                and not re.search(r"\b(soit|détenir|détient)\b", header)):
            i += 1
            continue
        # a wrapped header ("% droits de" / "vote") reads with its next line
        joined = header
        if i + 1 < len(lines) and not _ROW.match(lines[i + 1]):
            joined = f"{header} {lines[i + 1]}"
        cols = _columns(joined)
        if len(cols) < 2:
            i += 1
            continue
        table += 1
        row = 0
        j = i + 1
        while j < len(lines):
            m = _ROW.match(lines[j])
            if not m:
                if lines[j].strip() and row:
                    break
                j += 1
                if j - i > 3 and not row:
                    break
                continue
            cells = _cells(m.group("nums"))
            name, refs = _footnote_marks(m.group("name"), notes)
            values: dict[str, float | None] = dict.fromkeys(
                ("shares", "pct_capital", "votes", "pct_votes"))
            if len(cells) == len(cols):
                for col, cell in zip(cols, cells):
                    values[col] = number(cell.rstrip("%"))
            row += 1
            positions.append(Position(
                table=table, row=row, holder=name, footnotes=refs,
                is_total=name.lower().startswith(("total", "sous-total")),
                text=lines[j].strip(), **values))
            j += 1
        i = j
    return positions


# ── body ─────────────────────────────────────────────────────────────

_CROSSING = re.compile(
    r"(?P<mode>(?:individuellement|directement(?: et indirectement)?|indirectement|"
    r"de concert(?: avec [^,;]{1,120})?|par l[’']intermédiaire [^,;]{1,120})\s+)?"
    r"(?:à la |en )(?P<dir>hausse|baisse)"
    r"(?:[^.;]{0,200}?,?\s*le (?P<date>" + DATE + r"))?[^;]{0,300}?"
    r"les? seuils? (?:de |des )?(?P<thr>[^;]{0,120}?)"
    r"(?P<what>du capital(?: et des droits de vote)?|des droits de vote(?: et du capital)?)"
    r"(?:(?P<rest>[^;]{0,500}?)(?:soit|représentant) (?P<pc>" + NUM + r") ?%\s*du capital"
    r"(?: et (?:(?P<pv>" + NUM + r") ?%\s*)?des droits de vote)?)?",
    re.S | re.I)
_TO_ZERO = re.compile(r"ne plus détenir[^.;]{0,120}?aucun(?:e)? (?:action|titre|droit)", re.I)
_HOLDING = re.compile(
    r"(?:détenir|détient|détenait|détenaient|détiennent)[^;]{0,300}?(?P<sh>" + NUM + r") actions"
    r"(?P<rest>[^;]{0,300}?)(?:soit|représentant) (?P<pc>" + NUM + r") ?%\s*du capital"
    r"(?: et (?:(?P<pv>" + NUM + r") ?%\s*)?des droits de vote)?", re.S | re.I)
_DECLARANT = re.compile(
    r"Par (?:un |deux |des )?(?:courriers?|lettres?|courriel)[^,]*?(?:" + DATE + r")?[^,]*?,\s*"
    r"(?:complété[^,]*,\s*)?(?:reçu[^,]*,\s*)?(?P<who>.{3,700}?)\s+"
    r"(?:a|ont) (?:déclaré|précisé|effectué)",
    re.S)
_FORMS = ("la société en commandite par actions",
          "la société par actions simplifiée unipersonnelle",
          "la société par actions simplifiée", "la société anonyme", "la société européenne",
          "la société à responsabilité limitée", "la société civile", "la société de droit [^ ]+",
          "la société", "le fonds commun de placement", "le fonds", "la fondation",
          "l[’']établissement public", "la caisse", "le groupe")


def _votes(rest: str) -> float | None:
    m = re.search(r"représentant (" + NUM + r") droits de vote", rest)
    if m:
        return number(m.group(1))
    return None


def _shares(rest: str) -> float | None:
    m = re.search(r"(" + NUM + r") actions", rest)
    return number(m.group(1)) if m else None


_FRACTIONS = (("2/3", 66.67), ("deux tiers", 66.67), ("1/3", 33.33), ("tiers", 33.33),
              ("moitié", 50.0))


def _thresholds(text: str) -> list[float]:
    """'5%, 10% et 15%' -> [5, 10, 15]; '1/3', 'des deux tiers', 'la moitié' too."""
    found: list[tuple[int, float]] = []
    rest = text
    for word, value in _FRACTIONS:
        for m in re.finditer(re.escape(word), rest):
            found.append((m.start(), value))
        rest = rest.replace(word, " " * len(word))
    for m in re.finditer(r"(" + NUM + r")\s*%", rest):
        v = number(m.group(1))
        if v is not None:
            found.append((m.start(), v))
    return [v for _, v in sorted(found)]


def _strip_form(name: str) -> tuple[str | None, str]:
    for form in _FORMS:
        m = re.match(rf"^{form}\s+", name, re.I)
        if m:
            return name[:m.end()].strip(), name[m.end():]
    return None, name


def _holder(before: str, notes: dict[int, str]) -> str | None:
    """Who a crossing is declared by: the subject of "a (déclaré avoir)
    franchi" just before it in its clause, without its legal form."""
    m = re.search(r"(?P<who>[^;:]{2,300}?)\s+(?:a|ont)(?: déclaré)?(?: avoir)?(?: franchi)?\s*"
                  r"(?:(?:individuellement|directement|indirectement|de concert|et|,)\s*)*$",
                  before.strip())
    if not m:
        return None
    who = re.sub(r"\s*\([^)]*\)", "", m.group("who"))
    who = re.split(r"(?:^|\s)[-–]\s+|:\s*", who)[-1]               # a bullet's subject
    # "Par courrier …, la société X" -> "la société X"
    who = re.sub(r"^.*?,\s+(?=(?:la|le|les|l[’']|M\.|Mme|MM\.)\s?\S)", "", who)
    _, who = _strip_form(_clean(who).strip(" ,"))
    who, _ = _footnote_marks(who, notes)
    return who[:300] or None


def _split_declarant(who: str, notice: Notice) -> None:
    address = re.search(r"\(([^()]*\d{4,5}[^()]*)\)", who)
    if address:
        notice.declarant_address = _clean(address.group(1))
    name = re.sub(r"\s*\([^)]*\)", "", who)
    if "destinataire" in name and ":" in name:
        name = re.sub(r"^\s*[-–]\s*", "", name.rsplit(":", 1)[1])
    for form in _FORMS:
        m = re.match(rf"^{form}\s+", name, re.I)
        if m:
            notice.declarant_form = form.replace("la société de droit [^ ]+", "la société de droit")
            if form.startswith("la société de droit"):
                notice.declarant_form = name[:m.end()].strip()
            name = name[m.end():]
            break
    name, notice.declarant_footnotes = _footnote_marks(_clean(name).strip(" ,"), notice.footnotes)
    notice.declarant = name[:300] or None


_ABBREVIATION = re.compile(r"(?:\b[A-Z]|M|Mme|Mmes|MM|Me|Dr|St|n°|art|cf|ex|al|etc|S\.A|N\.V)$")


def _clauses(body: str) -> list[str]:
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


def _body(lines: list[str], notice: Notice) -> None:  # pylint: disable=too-many-locals
    body = _clean(" ".join(lines))
    notice.body = body
    m = re.search(r"Par (?:un |des )?(?:courriers?|lettres?|courriel)s? (?:reçus? le|du) "
                  r"(" + DATE + r")", body, re.I)
    notice.received = fr_date(m.group(1)) if m else None
    d = _DECLARANT.search(body) \
        or re.search(r"(?:a|ont) été informée? par (?P<who>.{3,300}?) "
                     r"(?:que|de la|du|qu[’'])", body) \
        or re.search(r"(?P<who>(?:Le|La) concert composé de .{3,400}?) "
                     r"(?:détenait|détient|a déclaré|ont déclaré)", body)
    if d:
        _split_declarant(d.group("who"), notice)
    clauses = _clauses(body)
    crossings = [(c, clause) for clause in clauses for c in _CROSSING.finditer(clause)]
    preamble = re.search(r"intervenus? le (" + DATE + r")", body)
    for seq, (c, clause) in enumerate(crossings, 1):
        both = " et " in c.group("what")
        zero = c.group("pc") is None and bool(_TO_ZERO.search(clause))
        notice.crossings.append(Crossing(
            seq=seq, holder=_holder(clause[:c.start()], notice.footnotes),
            direction="up" if c.group("dir").lower() == "hausse" else "down",
            date=fr_date(c.group("date")) or (fr_date(preamble.group(1)) if preamble else None),
            thresholds=_thresholds(c.group("thr")),
            applies_to="both" if both else ("capital" if "capital" in c.group("what") else "votes"),
            mode=_clean(c.group("mode")) if c.group("mode") else None,
            shares=0.0 if zero else _shares(c.group("rest") or ""),
            votes=0.0 if zero else _votes(c.group("rest") or ""),
            pct_capital=0.0 if zero else number(c.group("pc")),
            pct_votes=0.0 if zero else (number(c.group("pv")) if c.group("pv") else (
                number(c.group("pc")) if c.group("pc") and
                "du capital et des droits de vote" in c.group(0) else None)),
            text=clause if zero else c.group(0)))
    seq = 0
    holdings = [h for clause in clauses if not _CROSSING.search(clause)
                for h in _HOLDING.finditer(clause)]
    for h in holdings:
        seq += 1
        notice.holdings.append(Holding(
            seq=seq, shares=number(h.group("sh")), votes=_votes(h.group("rest")),
            pct_capital=number(h.group("pc")),
            pct_votes=number(h.group("pv")) if h.group("pv") else (
                number(h.group("pc")) if "du capital et des droits de vote" in h.group(0)
                else None),
            text=h.group(0)))
    if _TO_ZERO.search(body) and not any(c.pct_capital == 0.0 for c in notice.crossings):
        notice.holdings.append(Holding(seq=seq + 1, shares=0.0, votes=0.0, pct_capital=0.0,
                                       pct_votes=0.0, text="ne plus détenir aucune action"))
    cause = re.search(r"(Ce(?:s)? franchissements? de seuils? résult\w+ [^.]*\.)", body)
    notice.cause = cause.group(1) if cause else None
    # "la déclaration d'intention suivante a été effectuée : « … »", or
    # "… a effectué la déclaration d'intention suivante : « … »"
    intent = re.search(r"déclaration d[’']intention suivante[^:«]{0,80}[:«]\s*(.{20,8000})",
                       body, re.S)
    notice.intent = intent.group(1).strip()[:8000] if intent else None


def _base(notice: Notice) -> None:
    for text in notice.footnotes.values():
        m = re.search(r"capital (?:social )?composé de (" + NUM + r") actions représentant "
                      r"(" + NUM + r"|autant de) droits de vote", text)
        if m:
            notice.base_shares = number(m.group(1))
            votes = m.group(2)
            notice.base_votes = notice.base_shares if votes == "autant de" else number(votes)
            return


def parse(text: str) -> Notice:
    """Everything the template reads from a notice's layout text."""
    lines = text.splitlines()
    notice = Notice()
    start = _header(lines, notice)
    body_lines, notice.footnotes = _split_footnotes(lines[start:])
    notice.positions = _tables(body_lines, notice.footnotes)
    prose = [line for line in body_lines if not _ROW.match(line)
             and not (re.search(r"actions", line, re.I) and "%" in line and
                      not re.search(r"\b(soit|détenir|détient)\b", line))]
    _body(prose, notice)
    notice.kind = _kind(notice.title or "", notice.isin_suffix, notice.body)
    if notice.issuer is None:
        m = re.search(r"de la société ([A-Z0-9][A-Z0-9 &'’.,()-]{1,80}?) et (?:détenir|détient)",
                      notice.body)
        notice.issuer = m.group(1).strip() if m else None
    _base(notice)
    return notice
