"""UK number plate ideas: platespeak spellings of seed words, age filtered.

Pure module: no network, no state. Each candidate is a legal plate pattern in
its format's fixed layout (the space sits where the format puts it), so the
generator never suggests misspaced characters. "?" marks one free character,
"#" a free number group (any issued length).

Formats and the letters DVLA issues in each position:

- current  AB12 CDE  2001 onwards. Area letter from AREA, second letter not
  I, Q or Z, age identifier 02, 03 ... (March) or 51, 52 ... (September),
  random letters not I or Q.
- prefix   A123 BCD  Aug 1983 to Aug 2001. Year letter A to Y without I, O,
  Q, U, Z. Number 1 to 999. Letters not I, Q or Z.
- suffix   ABC 123D  1963 to 1983. Same letter rules, year letter last.
- dateless ABC 1234 or 1234 ABC, before 1963. 1 to 3 letters, 1 to 4 digits.
- ni       ABZ 1234  Northern Ireland: the last two letters are an NI code
  (always holding I or Z). No age identifier.

A current plate can also hold a word split around its age digits: LE70 XUS reads
LEXUS, with the word's first one or two letters before the digits and the rest
after them. Those candidates show the free digits as "??" and list the age
identifiers that fit (reads_around_age).

Age rule: a vehicle may carry an identifier whose period started on or
before its first registration. Dateless and NI plates fit any vehicle.
Q plates are never assignable and are never generated.
"""

import itertools
import re
from dataclasses import dataclass
from datetime import date

LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
GB = LETTERS.translate(str.maketrans("", "", "IQZ"))
RANDOM = LETTERS.translate(str.maketrans("", "", "IQ"))
AREA = "ABCDEFGHKLMNOPRSVWY"
YEAR_LETTERS = "ABCDEFGHJKLMNPRSTVWXY"
DIGITS = "0123456789"
NONZERO = "123456789"
NI_CODES = frozenset(
    "AZ BZ CZ DZ EZ FZ GZ HZ IA IB IG IJ IL IW JI JZ KZ LZ MZ NZ OI OZ PZ RZ "
    "SZ TZ UI UZ VI VZ WZ XI XZ YZ".split()
)
FORMATS = ("current", "prefix", "suffix", "dateless", "ni")

# Platespeak, as (digits, letter, cost). Cost 1 reads at a glance, cost 2
# needs a squint. The table works both ways: a letter in a digit position and
# a digit in a letter position.
SWAPS: tuple[tuple[str, str, int], ...] = (
    ("0", "O", 1),
    ("1", "I", 1),
    ("5", "S", 1),
    ("3", "E", 1),
    ("4", "A", 1),
    ("7", "T", 1),
    ("8", "B", 1),
    ("1", "L", 2),
    ("2", "Z", 2),
    ("6", "G", 2),
    ("9", "G", 2),
    ("9", "P", 2),
    ("13", "B", 2),
)
TIERS = ("exact", "near", "squint")


def _prefix_starts() -> dict[str, date]:
    starts = {c: date(1983 + i, 8, 1) for i, c in enumerate(YEAR_LETTERS[:16])}  # A to S
    starts |= dict(
        T=date(1999, 3, 1),
        V=date(1999, 9, 1),
        W=date(2000, 3, 1),
        X=date(2000, 9, 1),
        Y=date(2001, 3, 1),
    )
    return starts


def _suffix_starts() -> dict[str, date]:
    starts = {c: date(1963 + i, 1, 1) for i, c in enumerate("ABCDE")}
    starts |= {c: date(1967 + i, 8, 1) for i, c in enumerate(YEAR_LETTERS[5:])}  # F to Y
    return starts


PREFIX_STARTS = _prefix_starts()
SUFFIX_STARTS = _suffix_starts()


def current_start(identifier: str) -> date | None:
    """Start of a current-style age identifier, None if it never exists."""
    if len(identifier) != 2 or not identifier.isdigit():
        return None
    n = int(identifier)
    if 2 <= n <= 49:
        return date(2000 + n, 3, 1)
    if 51 <= n <= 99:
        return date(2000 + n - 50, 9, 1)
    return None


def parse_date(text: str) -> date:
    """Accept YYYY-MM-DD or YYYY-MM (read as the first of that month)."""
    m = re.fullmatch(r"(\d{4})-(\d{2})(?:-(\d{2}))?", text.strip())
    if not m:
        raise ValueError("Expected first_registered as YYYY-MM or YYYY-MM-DD")
    return date(int(m[1]), int(m[2]), int(m[3] or 1))


@dataclass(frozen=True)
class Run:
    slots: tuple[str, ...]
    variable: bool = False  # a number or letter run whose length may change


@dataclass(frozen=True)
class Shape:
    format: str
    groups: tuple[tuple[Run, ...], tuple[Run, ...]]  # the two halves either side of the space


def _number(n: int) -> Run:
    return Run((NONZERO, *[DIGITS] * (n - 1)), variable=True)


def _shapes() -> list[Shape]:
    year = Run((YEAR_LETTERS,))
    three = Run((GB,) * 3)
    shapes = [
        Shape(
            "current",
            ((Run((AREA, GB)), Run((DIGITS, DIGITS))), (Run((RANDOM,) * 3),)),
        )
    ]
    shapes += [Shape("prefix", ((year, _number(n)), (three,))) for n in (1, 2, 3)]
    shapes += [Shape("suffix", ((three,), (_number(n), year))) for n in (1, 2, 3)]
    for letters in (1, 2, 3):
        for n in (1, 2, 3, 4):
            run = Run((GB,) * letters, variable=True)
            shapes.append(Shape("dateless", ((run,), (_number(n),))))
            shapes.append(Shape("dateless", ((_number(n),), (run,))))
    for letters in (2, 3):
        run = Run((GB,) * (letters - 2) + (LETTERS, LETTERS), variable=True)
        shapes += [Shape("ni", ((run,), (_number(n),))) for n in (1, 2, 3, 4)]
    return shapes


SHAPES = _shapes()


@dataclass(frozen=True)
class Spelling:
    """One way to write a word: output characters plus the swaps it used."""

    text: str
    swaps: tuple[str, ...]
    cost: int
    squint: bool


def spellings(word: str) -> list[Spelling]:
    """Every platespeak spelling of word, the plain one first."""
    options: list[
        list[tuple[int, str, str, int]]
    ] = []  # per seed index: (consumed, out, label, cost)
    for i, c in enumerate(word):
        here = [(1, c, "", 0)]
        for digits, letter, cost in SWAPS:
            if c == letter:
                here.append((1, digits, f"{digits}={letter}", cost))
            if word.startswith(digits, i):
                here.append((len(digits), letter, f"{digits}={letter}", cost))
        options.append(here)
    found: dict[str, Spelling] = {}

    def walk(i: int, text: str, swaps: tuple[str, ...], cost: int, squint: bool) -> None:
        if i == len(word):
            old = found.get(text)
            if old is None or cost < old.cost:
                found[text] = Spelling(text, swaps, cost, squint)
            return
        for used, out, label, c in options[i]:
            walk(
                i + used,
                text + out,
                (*swaps, label) if label else swaps,
                cost + c,
                squint or c > 1,
            )

    walk(0, "", (), 0, False)
    return sorted(found.values(), key=lambda s: (s.cost, s.text))


@dataclass(frozen=True)
class Candidate:
    plate: str
    format: str
    seed: str
    tier: str
    penalty: int
    swaps: tuple[str, ...]
    reads_across_gap: bool
    reads_around_age: bool
    age_fit: bool
    age_identifiers: tuple[str, ...] | None
    search_term: str

    def to_json(self) -> dict[str, object]:
        return dict(
            plate=self.plate,
            format=self.format,
            seed=self.seed,
            tier=self.tier,
            penalty=self.penalty,
            swaps=list(self.swaps),
            reads_across_gap=self.reads_across_gap,
            reads_around_age=self.reads_around_age,
            age_fit=self.age_fit,
            age_identifiers=None if self.age_identifiers is None else list(self.age_identifiers),
            search_term=self.search_term,
        )


def _age(
    shape: Shape, chars: list[str | None], registered: date, today: date
) -> tuple[bool, tuple[str, ...] | None] | None:
    """(fits, identifiers that fit) or None if the plate was never issued."""
    if shape.format in ("dateless", "ni"):
        return True, None
    if shape.format == "current":
        pattern = chars[2:4]
        ids = [
            f"{n:02d}"
            for n in range(100)
            if (start := current_start(f"{n:02d}")) and start <= today
        ]
        starts = {i: current_start(i) for i in ids}
    else:
        pattern = [chars[0] if shape.format == "prefix" else chars[-1]]
        table = PREFIX_STARTS if shape.format == "prefix" else SUFFIX_STARTS
        ids = list(table)
        starts = dict(table)
    issued = [i for i in ids if all(p is None or p == c for p, c in zip(pattern, i, strict=True))]
    if not issued:
        return None
    fits = tuple(i for i in issued if (s := starts[i]) is not None and s <= registered)
    return bool(fits), fits


def _place(
    shape: Shape,
    pieces: list[tuple[Spelling, int]],
    seed: str,
    registered: date,
    today: date,
    around_age: bool = False,
) -> Candidate | None:
    """around_age: the pieces are one word split around the current age digits, which
    stay free without blurring it. Any other free letter beside it still blurs it."""
    runs = [r for g in shape.groups for r in g]
    slots = [s for r in runs for s in r.slots]
    gap = sum(len(r.slots) for r in shape.groups[0])
    chars: list[str | None] = [None] * len(slots)
    crosses = False
    for spelling, start in pieces:
        end = start + len(spelling.text)
        if end > len(slots):
            return None
        for k, c in enumerate(spelling.text):
            if chars[start + k] is not None or c not in slots[start + k]:
                return None
            chars[start + k] = c
        crosses |= start < gap < end or around_age
    if shape.format == "ni" and "".join(c or "" for c in chars[gap - 2 : gap]) not in NI_CODES:
        return None
    halves: list[str] = []
    penalty = 0
    i = 0
    for group in shape.groups:
        text = ""
        free_here = 0
        for run in group:
            part = chars[i : i + len(run.slots)]
            i += len(run.slots)
            free = part.count(None)
            if run.variable and free:
                # A variable run is either spelled out in full or, for a
                # number, left free once at its shortest and shown as "#".
                if free < len(part) or run.slots[0] != NONZERO or len(part) != 1:
                    return None
                text += "#"
                continue
            if around_age and i - len(run.slots) == AGE_SLOT:
                free = 0  # the age digits the word reads across
            free_here += free
            text += "".join(c or "?" for c in part)
        if free_here and any(c not in "?#" for c in text):
            penalty += free_here  # free characters beside the word blur it
        halves.append(text)
    age = _age(shape, chars, registered, today)
    if age is None:
        return None
    swaps = tuple(s for sp, _ in pieces for s in sp.swaps)
    cost = sum(sp.cost for sp, _ in pieces)
    penalty += cost + int(crosses)
    squint = any(sp.squint for sp, _ in pieces)
    tier = "exact" if penalty == 0 else "near" if not squint and cost <= 2 else "squint"
    return Candidate(
        plate=" ".join(halves),
        format=shape.format,
        seed=seed,
        tier=tier,
        penalty=penalty,
        swaps=swaps,
        reads_across_gap=crosses,
        reads_around_age=around_age,
        age_fit=age[0],
        age_identifiers=age[1],
        search_term="".join(sp.text for sp, _ in pieces) if around_age else _search_term(chars),
    )


def _search_term(chars: list[str | None]) -> str:
    runs = "".join(c or " " for c in chars).split()
    return max(runs, key=len) if runs else ""


def clean(word: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", word.upper())


def check(
    seeds: list[str], first_registered: str, initials: str | None
) -> tuple[list[str], str, date]:
    """Clean words, initials and the registration date, or raise ValueError."""
    registered = parse_date(first_registered)
    words = [w for w in dict.fromkeys(clean(s) for s in seeds) if w]
    if not words or any(len(w) > 7 for w in words):
        raise ValueError("Expected seeds of 1 to 7 letters or digits")
    lead = clean(initials or "")
    if initials is not None and not 1 <= len(lead) <= 3:
        raise ValueError("Expected initials of 1 to 3 letters or digits")
    return words, lead, registered


def plate_ideas(
    seeds: list[str],
    first_registered: str,
    initials: str | None = None,
    limit: int = 50,
    today: date | None = None,
) -> list[Candidate]:
    """Rank legal plate spellings of each seed for a vehicle's age."""
    words, lead, registered = check(seeds, first_registered, initials)
    today = today or date.today()
    best: dict[str, Candidate] = {}
    jobs: list[tuple[str, list[list[Spelling]]]] = [(w, [spellings(w)]) for w in words]
    if lead:
        jobs.append((lead, [spellings(lead)]))
        jobs += [(f"{lead}+{w}", [spellings(lead), spellings(w)]) for w in words]
    for seed, parts in jobs:
        for shape in SHAPES:
            size = sum(len(r.slots) for g in shape.groups for r in g)
            for combo in itertools.product(*parts):
                if sum(len(s.text) for s in combo) > size:
                    continue
                for placement in _starts(combo, size):
                    cand = _place(shape, placement, seed, registered, today)
                    if cand and _better(cand, best.get(cand.plate)):
                        best[cand.plate] = cand
                if shape.format != "current" or len(combo) != 1:
                    continue
                for placement in _around_age(combo[0]):
                    cand = _place(shape, placement, seed, registered, today, around_age=True)
                    if cand and _better(cand, best.get(cand.plate)):
                        best[cand.plate] = cand
    ranked = sorted(best.values(), key=_rank)
    return ranked[: max(1, limit)]


def _starts(combo: tuple[Spelling, ...], size: int) -> list[list[tuple[Spelling, int]]]:
    """A single word goes anywhere. With initials, they lead the plate."""
    if len(combo) == 1:
        return [[(combo[0], s)] for s in range(size - len(combo[0].text) + 1)]
    first, word = combo
    return [[(first, 0), (word, s)] for s in range(len(first.text), size - len(word.text) + 1)]


AGE_SLOT = 2  # the first age digit of a current plate


def _around_age(spelling: Spelling) -> list[list[tuple[Spelling, int]]]:
    """A word of 4 or 5 characters split around a current plate's age digits (slots 2
    and 3): one or two characters before them, the rest (up to three) after."""
    text = spelling.text
    if not 4 <= len(text) <= 5:
        return []
    found = []
    for k in (1, 2):
        if len(text) - k <= 3:
            head = Spelling(text[:k], spelling.swaps, spelling.cost, spelling.squint)
            tail = Spelling(text[k:], (), 0, False)
            found.append([(head, AGE_SLOT - k), (tail, AGE_SLOT + 2)])
    return found


def _rank(c: Candidate) -> tuple[bool, int, int, int, int, str]:
    return (
        not c.age_fit,
        TIERS.index(c.tier),
        c.penalty,
        c.plate.count("?") + c.plate.count("#"),
        FORMATS.index(c.format),
        c.plate,
    )


def _better(new: Candidate, old: Candidate | None) -> bool:
    return old is None or _rank(new) < _rank(old)
