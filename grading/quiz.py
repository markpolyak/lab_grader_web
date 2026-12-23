"""
Lecture quiz files: parsing, parameters, scoring (docs/QUIZ_PLAN.md §3-§4).

A quiz is one markdown file in the course config store
(`quizzes/{course_id}/{quiz_id}.md`): a question bank in the format of
`course-maker`'s `quiz_questions.md`, with the quiz parameters in a YAML
front matter written by the server.

Parsing is structural, not by words - the labels ("Вопрос", "Вариант", the
variant letters) are in the course's language:

- `###` heading - a question; a number with `%` at its end is the weight;
- an italic line right after the heading - a subtitle for the teacher only;
- `**Label:**` at the start of a line opens a variant of the question; its text
  is the rest of that line and everything up to the first list item;
- `- ` list items - the answer options; the correct one ends with ` ✓`.

The kind of a question follows from its list (docs/QUIZ_QUESTION_TYPES_PLAN.md
§2): 2-8 items with one ✓ - single choice, with several but not all - multiple
choice; every item marked - an entered answer (one numeric item - a number, otherwise
text, each item an accepted answer). A `, 60 с` part of the heading sets the
time for that question; `, ×2` turns the question into a pool: its variants are
questions on one topic, and the quiz asks 2 different ones of them.

Lines inside fenced code blocks are never structure.
"""
from __future__ import annotations

import math
import math
import random
import re
import unicodedata
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation

import yaml

CORRECT_MARK = "✓"
OPTIONS_MIN, OPTIONS_MAX = 2, 8
SECONDS_MIN, SECONDS_MAX, SECONDS_DEFAULT = 5, 300, 20
# How long the correct answer stays on screen before the next question starts
# by itself; 0 - only by the teacher's button.
REVEAL_MIN, REVEAL_MAX, REVEAL_DEFAULT = 0, 120, 10

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_WEIGHT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*%\s*$")
_WEIGHT_PART_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")
_SECONDS_PART_RE = re.compile(r"(\d+)\s*(?:с|сек|s|sec)\.?", re.IGNORECASE)
_PICK_PART_RE = re.compile(r"[×xх*]\s*(\d+)", re.IGNORECASE)
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_TOLERANCE_RE = re.compile(r"^\s*(?:±|\+-|\+/-)\s*(\S+)")
_NUMBER_RE = re.compile(r"^([+-]?)(\d*)(?:[.,](\d+))?$")
_NUMBER_SPACES_RE = re.compile(r"[\s\u00a0\u2009\u202f']")
# A minus as keyboards and autocorrection type it: minus sign, en dash, em dash
_MINUS_TRANSLATION = str.maketrans({"−": "-", "–": "-", "—": "-"})
_INVISIBLE_RE = re.compile("[\u00ad\u200b\u200c\u200d\u2060\ufeff]")
_TEXT_EDGES = " \t\"'«»„“”`.,;:!?"
MAX_TEXT_ANSWER = 100

SINGLE, MULTIPLE, NUMBER, TEXT = "single", "multiple", "number", "text"
CHOICE_KINDS = (SINGLE, MULTIPLE)
KIND_NAMES = {SINGLE: "одиночный выбор", MULTIPLE: "множественный выбор", NUMBER: "число", TEXT: "текст"}
_VARIANT_RE = re.compile(r"^\*\*([^*\n]+?)\s*:\s*\*\*\s*(.*)$")
_OPTION_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_ITALIC_RE = re.compile(r"^\*(?!\*)\S")
_QUIZ_ID_RE = re.compile(r"[^a-z0-9]+")
# An answer pool (§9.1): `**Правильные (2):**` / `**Неправильные:**` - checked
# before `**Вариант А:**`, which the same line would also match.
_POOL_LABEL_RE = re.compile(
    r"^\*\*\s*(правильные|неправильные|correct|wrong)\s*(?:\(\s*(\d+)\s*\))?\s*:?\s*\*\*\s*:?\s*$",
    re.IGNORECASE,
)
_POOL_SECTIONS = {"правильные": "correct", "correct": "correct", "неправильные": "wrong", "wrong": "wrong"}
_POOL_TITLES = {"correct": "Правильные", "wrong": "Неправильные"}
POOL_SHOW_DEFAULT = (1, 3)
# A table of values (§9.2): `**Значения:**`, then a markdown table
_TABLE_LABEL_RE = re.compile(r"^\*\*\s*(значения|values)\s*:?\s*\*\*\s*:?\s*$", re.IGNORECASE)
_TABLE_ROW_RE = re.compile(r"^\s*\|")
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_PLACEHOLDER_RE = re.compile(r"\{([^\W\d][\w-]*)\}")
_TABLE_ANSWER_NAMES = ("ответ", "answer")
TABLE_ROWS_MIN = 2
TABLE_ROWS_RECOMMENDED = 10


class QuizFormatError(ValueError):
    """The file is not a valid quiz. `errors` lists every problem found."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


@dataclass(frozen=True)
class Variant:
    label: str | None
    text: str
    # Choice: the 2-8 options; number/text: () - the student types the answer
    options: tuple[str, ...]
    # Single choice: the correct option; -1 for the other kinds
    correct: int
    kind: str = SINGLE
    # Choice: every correct option (one for single choice)
    correct_options: tuple[int, ...] = ()
    # Number/text: the accepted answers as written in the file
    answers: tuple[str, ...] = ()
    # Number: the value and the allowed deviation
    number: Decimal | None = None
    tolerance: Decimal | None = None
    # An answer pool (§9.1): (correct, wrong) shown to each student. `options`
    # are the correct items then the wrong ones; `correct_options` - the
    # correct ones; `correct` is -1 (which one a student sees depends on them).
    show: tuple[int, int] | None = None
    # A table of values (§9.2): the substitution names (column order) and one
    # Variant per row - its text with the values in, its own answer. The
    # variant itself keeps the text with `{name}` and no answer of its own.
    names: tuple[str, ...] = ()
    rows: tuple["Variant", ...] = ()
    # A row: the values of `names`, in that order
    values: tuple[str, ...] = ()

    def pick_shown(self, seed: str) -> list[int]:
        """The option ids one student sees (unordered): `show` correct and wrong ones from the pool."""
        if self.show is None:
            return list(range(len(self.options)))
        rng = random.Random(seed)
        right = list(self.correct_options)
        wrong = [o for o in range(len(self.options)) if o not in self.correct_options]
        return rng.sample(right, self.show[0]) + rng.sample(wrong, self.show[1])

    @property
    def decimals(self) -> int:
        """Digits after the separator in the written numeric answer."""
        return _decimals(self.answers[0]) if self.kind == NUMBER and self.answers else 0

    def precision(self) -> dict | None:
        """What the phone may say about the expected number - never the number itself."""
        if self.kind != NUMBER or self.rows:
            return None
        if self.tolerance is not None and self.tolerance != _default_tolerance(self.decimals):
            return {"tolerance": format(self.tolerance.normalize(), "f")}
        return {"decimals": self.decimals}

    def projector_text(self) -> str:
        """A table variant on the projector: `[name]` instead of each value."""
        if not self.rows:
            return self.text
        return _PLACEHOLDER_RE.sub(lambda m: f"[{m.group(1)}]" if m.group(1) in self.names else m.group(0), self.text)

    def correct_answer(self, shown=None):
        """
        The correct answer as the snapshots show it after the reveal; for an
        answer pool - among the options this student saw (`shown`).
        """
        if self.show is not None and shown is not None:
            right = sorted(o for o in shown if o in self.correct_options)
            return right[0] if self.kind == SINGLE else right
        if self.kind == SINGLE:
            return self.correct if self.show is None else list(self.correct_options)
        if self.kind == MULTIPLE:
            return list(self.correct_options)
        return self.answers[0] if self.answers else None

    def credit(self, answer) -> float:
        """
        Share of the question's points for an answer (§4 of the plan): 0 or 1,
        partial for multiple choice. `answer` - an option id, a list of option
        ids, or the typed text; validated by `check_answer` first.
        """
        if self.kind == SINGLE:
            if self.show is not None:
                return 1.0 if answer in self.correct_options else 0.0
            return 1.0 if answer == self.correct else 0.0
        if self.kind == MULTIPLE:
            chosen, right = set(answer), set(self.correct_options)
            # An answer pool: out of the correct options the student was shown
            total = self.show[0] if self.show is not None else len(right)
            return max(0.0, (len(chosen & right) - len(chosen - right)) / total)
        if self.kind == NUMBER:
            value = parse_number(answer)
            return 1.0 if value is not None and abs(value - self.number) <= self.tolerance else 0.0
        accepted = {normalize_text_answer(a) for a in self.answers}
        return 1.0 if normalize_text_answer(answer) in accepted else 0.0

    def to_dict(self, with_answer: bool = True) -> dict:
        data = {"label": self.label, "text": self.text, "options": list(self.options), "kind": self.kind}
        if self.show is not None:
            data["show"] = list(self.show)
        if self.rows:
            data["names"] = list(self.names)
            if with_answer:
                data["rows"] = [{"values": list(r.values), "answers": list(r.answers),
                                 **({"tolerance": format(r.tolerance.normalize(), "f")} if r.kind == NUMBER else {})}
                                for r in self.rows]
            return data
        if with_answer:
            data["correct"] = self.correct
            if self.kind == MULTIPLE or self.show is not None:
                data["correct_options"] = list(self.correct_options)
            if self.kind in (NUMBER, TEXT):
                data["answers"] = list(self.answers)
            if self.kind == NUMBER:
                data["tolerance"] = format(self.tolerance.normalize(), "f")
        return data


@dataclass(frozen=True)
class Question:
    label: str
    subtitle: str | None
    weight: float | None
    variants: tuple[Variant, ...]
    # Seconds for this question from its heading; None - the quiz's setting
    seconds: int | None = None
    # A pool (`, ×K` in the heading): K different variants are asked as K
    # questions; this one is number `slot` of them, the first is at index
    # `group` of Quiz.questions.
    pick: int = 1
    slot: int = 0
    group: int = 0

    @property
    def display_label(self) -> str:
        return self.label if self.pick == 1 else f"{self.label} ({self.slot + 1}/{self.pick})"

    @property
    def kind(self) -> str:
        return self.variants[0].kind if self.variants else SINGLE

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "subtitle": self.subtitle,
            "weight": self.weight,
            "seconds": self.seconds,
            "kind": self.kind,
            "pick": self.pick,
            "variants": [v.to_dict() for v in self.variants],
        }


@dataclass(frozen=True)
class QuizSettings:
    title: str
    short_name: str
    max_points: float
    seconds_per_question: int = SECONDS_DEFAULT
    reveal_seconds: int = REVEAL_DEFAULT
    # A test: each student gets their own variant (А/Б/...) of every question,
    # so a neighbour's screen does not give the answer away. Off - one variant
    # for everybody, picked when the run is opened.
    variants_per_student: bool = False
    # A calculator on the phone under number questions (§10.2 of the question
    # types plan): with it, leaving the page closes number questions too.
    calculator: bool = False

    def to_front_matter(self) -> dict:
        data = {
            "title": self.title,
            "short-name": self.short_name,
            "max-points": self.max_points,
            "seconds-per-question": self.seconds_per_question,
        }
        if self.reveal_seconds != REVEAL_DEFAULT:
            data["reveal-seconds"] = self.reveal_seconds
        if self.variants_per_student:
            data["variants-per-student"] = True
        if self.calculator:
            data["calculator"] = True
        return data


@dataclass(frozen=True)
class Quiz:
    settings: QuizSettings
    questions: tuple[Question, ...]
    body: str = field(repr=False)
    # Problems that do not block the upload (§9.4 of the question types plan)
    warnings: tuple[str, ...] = ()

    def question_points(self) -> list[float]:
        return question_points(self.questions, self.settings.max_points)

    def seconds_for(self, i: int) -> int:
        """Time for question i: its own (`, 60 с` in the heading) or the quiz's."""
        return self.questions[i].seconds or self.settings.seconds_per_question


# ---------------------------------------------------------------------------
# Front matter
# ---------------------------------------------------------------------------


def split_front_matter(text: str) -> tuple[dict, str]:
    """
    Split `---\\n<yaml>\\n---\\n<body>`. A file without front matter gives `{}`.

    Raises:
        QuizFormatError: the front matter is not a YAML mapping
    """
    text = text.lstrip("﻿")
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text
    for end in range(1, len(lines)):
        if lines[end].strip() == "---":
            try:
                meta = yaml.safe_load("\n".join(lines[1:end])) or {}
            except yaml.YAMLError as e:
                raise QuizFormatError([f"Заголовок файла (front matter) не разбирается: {e}"])
            if not isinstance(meta, dict):
                raise QuizFormatError(["Заголовок файла (front matter) должен быть набором полей"])
            return meta, "\n".join(lines[end + 1:])
    return {}, text


def build_quiz_file(settings: QuizSettings, body: str) -> str:
    """The stored file: front matter written by the server + the question bank."""
    meta = yaml.safe_dump(settings.to_front_matter(), allow_unicode=True, sort_keys=False)
    return f"---\n{meta}---\n{body.lstrip(chr(10))}"


def settings_from(values: dict, default_title: str | None = None) -> QuizSettings:
    """
    Validate quiz parameters (from the admin form or a front matter).

    Raises:
        QuizFormatError: listing every invalid parameter
    """
    errors = []
    title = str(values.get("title") or default_title or "").strip()
    if not title:
        errors.append("Не задано название квиза")

    short_name = str(values.get("short-name") or "").strip()
    if not short_name:
        errors.append("Не задано короткое имя (short-name) - заголовок столбца в таблице")

    max_points = None
    try:
        max_points = float(str(values.get("max-points")).replace(",", "."))
        if not math.isfinite(max_points) or max_points <= 0:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("Максимальный балл (max-points) должен быть числом больше 0")

    seconds = values.get("seconds-per-question")
    if seconds in (None, ""):
        seconds = SECONDS_DEFAULT
    try:
        seconds = int(seconds)
        if not SECONDS_MIN <= seconds <= SECONDS_MAX:
            raise ValueError
    except (TypeError, ValueError):
        errors.append(f"Время на вопрос должно быть целым числом от {SECONDS_MIN} до {SECONDS_MAX} секунд")

    reveal = values.get("reveal-seconds")
    if reveal in (None, ""):
        reveal = REVEAL_DEFAULT
    try:
        reveal = int(reveal)
        if not REVEAL_MIN <= reveal <= REVEAL_MAX:
            raise ValueError
    except (TypeError, ValueError):
        errors.append(
            f"Время показа ответа должно быть целым числом от {REVEAL_MIN} до {REVEAL_MAX} секунд "
            "(0 - следующий вопрос только по кнопке)"
        )

    if errors:
        raise QuizFormatError(errors)
    if max_points == int(max_points):
        max_points = int(max_points)
    return QuizSettings(
        title=title, short_name=short_name, max_points=max_points, seconds_per_question=seconds,
        reveal_seconds=reveal, variants_per_student=_as_bool(values.get("variants-per-student")),
        calculator=_as_bool(values.get("calculator")),
    )


def _as_bool(value) -> bool:
    """YAML true/false, or a form field: "true", "on", "1"."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("true", "on", "1", "yes", "да")


def quiz_id_from_filename(filename: str) -> str:
    """`Лекция 5 - Quiz_05.md` -> `quiz-05`: the file name without extension, reduced to [a-z0-9-]."""
    stem = filename.rsplit("/", 1)[-1]
    if "." in stem:
        stem = stem.rsplit(".", 1)[0]
    quiz_id = _QUIZ_ID_RE.sub("-", stem.lower()).strip("-")
    if not quiz_id:
        raise QuizFormatError(["Имя файла должно содержать латинские буквы или цифры"])
    return quiz_id[:64]


# ---------------------------------------------------------------------------
# Question bank
# ---------------------------------------------------------------------------


def _structural_lines(body: str):
    """Yield (line, in_code) - `in_code` for lines of fenced code blocks, fences included."""
    in_code = False
    fence = None
    for line in body.split("\n"):
        match = _FENCE_RE.match(line)
        if match:
            if not in_code:
                in_code, fence = True, match.group(1)
                yield line, True
                continue
            if match.group(1) == fence:
                yield line, True
                in_code, fence = False, None
                continue
        yield line, in_code


def _heading_params(heading: str) -> tuple[str, float | None, int | None, int | None]:
    """
    `Тема 2 — Тип 3 (вычисление), 15%, 60 с, ×2` -> (`Тема 2 — Тип 3 (вычисление)`, 15.0, 60, 2).
    The weight, the seconds and the pool size are trailing comma-separated
    parts, in any order; a weight at the very end without a comma is also accepted.
    """
    parts = heading.split(",")
    weight = seconds = pick = None
    while len(parts) > 1:
        part = parts[-1].strip()
        match = _WEIGHT_PART_RE.fullmatch(part)
        if match and weight is None:
            weight = float(match.group(1).replace(",", "."))
            parts.pop()
            continue
        match = _SECONDS_PART_RE.fullmatch(part)
        if match and seconds is None:
            seconds = int(match.group(1))
            parts.pop()
            continue
        match = _PICK_PART_RE.fullmatch(part)
        if match and pick is None:
            pick = int(match.group(1))
            parts.pop()
            continue
        break
    rest = ",".join(parts)
    if weight is None:
        match = _WEIGHT_RE.search(rest)
        if match:
            weight = float(match.group(1).replace(",", "."))
            rest = rest[: match.start()]
    return rest.strip().rstrip(",").strip(), weight, seconds, pick


def _question_label(heading: str) -> str:
    """`Вопрос 1.1 — Тип 1 (одиночный выбор), 25%` -> `Вопрос 1.1` (for error messages)."""
    label = _heading_params(heading)[0]
    for separator in (" — ", " – ", " - "):
        if separator in label:
            label = label.split(separator, 1)[0]
    return label.strip() or heading


def _parse_weight(heading: str) -> float | None:
    return _heading_params(heading)[1]


# ---------------------------------------------------------------------------
# Typed answers (docs/QUIZ_QUESTION_TYPES_PLAN.md §3)
# ---------------------------------------------------------------------------


def parse_number(text) -> Decimal | None:
    """
    A typed number: optional sign, digits, `.` or `,` as the separator; spaces
    between digit groups are ignored. Anything else (`3/4`, `1e3`) - None.

    >>> parse_number("1 024,5")
    Decimal('1024.5')
    >>> parse_number("−0.25")
    Decimal('-0.25')
    >>> parse_number("–5")
    Decimal('-5.0')
    >>> parse_number("1e3") is None
    True
    """
    if not isinstance(text, str):
        return None
    cleaned = _NUMBER_SPACES_RE.sub("", text.strip()).translate(_MINUS_TRANSLATION)
    match = _NUMBER_RE.match(cleaned)
    if not match or not (match.group(2) or match.group(3)):
        return None
    try:
        return Decimal(f"{match.group(1)}{match.group(2) or '0'}.{match.group(3) or '0'}")
    except InvalidOperation:
        return None


def _decimals(text: str) -> int:
    cleaned = _NUMBER_SPACES_RE.sub("", text.strip())
    match = _NUMBER_RE.match(cleaned.translate(_MINUS_TRANSLATION))
    return len(match.group(3) or "") if match else 0


def _default_tolerance(decimals: int) -> Decimal:
    """Half a unit of the last written digit; an integer answer must match exactly."""
    return Decimal(5).scaleb(-(decimals + 1)) if decimals > 0 else Decimal(0)


def normalize_text_answer(text) -> str:
    """
    Case, ё/е, spacing, quotes, backticks and trailing punctuation do not matter.

    >>> normalize_text_answer("  «Зомби-процесс».") == normalize_text_answer("зомби-процесс")
    True
    >>> normalize_text_answer("`fork()`")
    'fork()'
    """
    if not isinstance(text, str):
        return ""
    text = _INVISIBLE_RE.sub("", unicodedata.normalize("NFC", text)).casefold().replace("ё", "е")
    return " ".join(text.strip(_TEXT_EDGES).split())


def _item_answer(item: str) -> tuple[str, str]:
    """
    The answer of a list item and what follows it: the last `**bold**` part
    if there is one (the rest is the working), otherwise the whole item.
    """
    bold = list(_BOLD_RE.finditer(item))
    if bold:
        last = bold[-1]
        return last.group(1).strip(), item[last.end():]
    return item.strip(), ""


class AnswerError(ValueError):
    """An answer that does not fit the question: `code` - WRONG_OPTION, BAD_NUMBER or TOO_LONG."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def check_answer(variant: Variant, option=None, options=None, value=None, shown=None):
    """
    Validate an answer for the variant's kind and return it in the stored
    form: an option id, a sorted list of option ids, or the typed text.
    `shown` - the option ids this student saw (an answer pool); others are wrong.

    Raises:
        AnswerError
    """
    allowed = set(shown) if shown is not None else set(range(len(variant.options)))

    def fits(o) -> bool:
        return not isinstance(o, bool) and isinstance(o, int) and o in allowed

    if variant.kind == SINGLE:
        if options is not None or value is not None or not fits(option):
            raise AnswerError("WRONG_OPTION")
        return option
    if variant.kind == MULTIPLE:
        if option is not None or value is not None or not isinstance(options, list) or not options:
            raise AnswerError("WRONG_OPTION")
        if not all(fits(o) for o in options):
            raise AnswerError("WRONG_OPTION")
        if len(set(options)) != len(options):
            raise AnswerError("WRONG_OPTION")
        return sorted(options)
    if option is not None or options is not None or not isinstance(value, str) or not value.strip():
        raise AnswerError("WRONG_OPTION")
    value = value.strip()
    if len(value) > MAX_TEXT_ANSWER:
        raise AnswerError("TOO_LONG")
    if variant.kind == NUMBER and parse_number(value) is None:
        raise AnswerError("BAD_NUMBER")
    return value


def _clean(lines: list[str]) -> str:
    while lines and not lines[0].strip():
        lines = lines[1:]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    return "\n".join(lines)


def _parse_question(heading: str, lines: list[tuple[str, bool]], errors: list[str],
                    warnings: list[str] | None = None) -> Question:
    warnings = warnings if warnings is not None else []
    label = _question_label(heading)

    # Optional italic subtitle right after the heading - teacher-only.
    subtitle = None
    rest = list(lines)
    while rest and not rest[0][0].strip() and not rest[0][1]:
        rest.pop(0)
    if rest and not rest[0][1] and _ITALIC_RE.match(rest[0][0].strip()):
        subtitle = rest.pop(0)[0].strip()

    # Split into variants by `**Label:**` lines (outside code).
    chunks: list[tuple[str | None, list[tuple[str, bool]]]] = []
    current: tuple[str | None, list[tuple[str, bool]]] | None = None
    for line, in_code in rest:
        if not in_code and _TABLE_LABEL_RE.match(line.strip()):
            if current is None:
                current = (None, [])
                chunks.append(current)
            current[1].append((None, ("values", None)))
            continue
        pool = None if in_code else _POOL_LABEL_RE.match(line.strip())
        if pool:
            if current is None:
                current = (None, [])
                chunks.append(current)
            # (None, (section, count)) - a marker line inside the variant
            current[1].append((None, (_POOL_SECTIONS[pool.group(1).lower()],
                                      int(pool.group(2)) if pool.group(2) else None)))
            continue
        match = None if in_code else _VARIANT_RE.match(line.strip())
        if match:
            current = (match.group(1).strip(), [(match.group(2), False)] if match.group(2).strip() else [])
            chunks.append(current)
            continue
        if current is None:
            current = (None, [])
            chunks.append(current)
        current[1].append((line, in_code))

    labelled = [c for c in chunks if c[0] is not None]
    if labelled:
        # Text before the first label (if any) is not part of any variant.
        chunks = labelled

    variants = []
    for variant_label, variant_lines in chunks:
        where = f"{label}, {variant_label}" if variant_label else label
        text_lines: list[str] = []
        options: list[str] = []
        sections: dict[str, tuple[int | None, list[str]]] = {}
        section = None
        table: list[str] | None = None
        for line, in_code in variant_lines:
            if line is None and in_code[0] == "values":
                if table is not None:
                    errors.append(f"{where}: таблица «Значения» повторяется")
                table = []
                section = None
                continue
            if table is not None and not in_code and _TABLE_ROW_RE.match(line):
                table.append(line)
                continue
            if line is None:
                section, count = in_code
                if section in sections:
                    errors.append(f"{where}: список «{_POOL_TITLES[section]}» повторяется")
                sections[section] = (count, [])
                continue
            option = None if in_code else _OPTION_RE.match(line)
            if option:
                (sections[section][1] if section else options).append(option.group(1).strip())
                continue
            if options or sections or table is not None:
                # After the list: blank lines and stray notes are not part of the question.
                continue
            text_lines.append(line)

        text = _clean(text_lines)
        marked = [i for i, option in enumerate(options) if option.endswith(CORRECT_MARK)]
        options = [o[: -len(CORRECT_MARK)].rstrip() if o.endswith(CORRECT_MARK) else o for o in options]

        if not text.strip():
            errors.append(f"{where}: пустой текст вопроса")
        if table is not None:
            variant = _build_table_variant(where, variant_label, text, options, sections, table, errors, warnings)
        elif sections:
            variant = _build_pool_variant(where, variant_label, text, options, sections, errors, warnings)
        else:
            variant = _build_variant(where, variant_label, text, options, marked, errors)
        if variant is not None:
            if variants and variant.kind != variants[0].kind:
                first = variants[0]
                errors.append(
                    f"{where}: тип ответа - {KIND_NAMES[variant.kind]}, у "
                    f"{first.label or 'первого варианта'} - {KIND_NAMES[first.kind]} "
                    "(у всех вариантов вопроса должен быть один тип)"
                )
            variants.append(variant)

    if not chunks:
        errors.append(f"{label}: нет ни текста вопроса, ни вариантов ответа")

    _, weight, seconds, pick = _heading_params(heading)
    if seconds is not None and not SECONDS_MIN <= seconds <= SECONDS_MAX:
        errors.append(f"{label}: время {seconds} с (допустимо от {SECONDS_MIN} до {SECONDS_MAX})")
    if pick is not None and not 1 <= pick <= len(chunks):
        errors.append(f"{label}: ×{pick}, а вопросов в пуле {len(chunks)} (нужно от 1 до {len(chunks)})")
        pick = None
    return Question(label=label, subtitle=subtitle, weight=weight, variants=tuple(variants), seconds=seconds,
                    pick=pick or 1)


def _build_pool_variant(where, label, text, options, sections, errors, warnings) -> Variant | None:
    """An answer pool (§9.1): two labelled lists, each student sees some of each."""
    before = len(errors)
    if options:
        errors.append(f"{where}: список с {CORRECT_MARK} и списки «Правильные»/«Неправильные» в одном варианте")
    for name in ("correct", "wrong"):
        if name not in sections:
            errors.append(f"{where}: нет списка «{_POOL_TITLES[name]}»")
    if len(errors) > before:
        return None
    k = sections["correct"][0] if sections["correct"][0] is not None else POOL_SHOW_DEFAULT[0]
    m = sections["wrong"][0] if sections["wrong"][0] is not None else POOL_SHOW_DEFAULT[1]
    right, wrong = sections["correct"][1], sections["wrong"][1]
    seen = set()
    for item in right + wrong:
        if item.endswith(CORRECT_MARK):
            errors.append(f"{where}: {CORRECT_MARK} в списках «Правильные»/«Неправильные» не ставится")
            break
    for item in right + wrong:
        if not item:
            errors.append(f"{where}: пустой пункт")
        elif item in seen:
            errors.append(f"{where}: пункт «{item}» повторяется")
        seen.add(item)
    if k < 1 or m < 1:
        errors.append(f"{where}: в скобках у списка - сколько показывать, от 1")
    else:
        if len(right) <= k:
            errors.append(f"{where}: правильных ответов {len(right)}, показывается {k} "
                          "(пул не нужен - это обычный вопрос)")
        if len(wrong) < m:
            errors.append(f"{where}: неправильных ответов {len(wrong)}, показывается {m}")
        if not OPTIONS_MIN <= k + m <= OPTIONS_MAX:
            errors.append(f"{where}: показывается {k + m} вариантов ответа (нужно от {OPTIONS_MIN} до {OPTIONS_MAX})")
    if len(errors) > before:
        return None
    need = math.ceil(len(right) * m / k)
    if len(wrong) < need:
        warnings.append(f"{where}: неправильных {len(wrong)} на {len(right)} правильных - "
                        f"неправильные попадаются чаще (нужно не меньше {need})")
    return Variant(
        label=label, text=text, options=tuple(right + wrong), correct=-1,
        kind=SINGLE if k == 1 else MULTIPLE, correct_options=tuple(range(len(right))), show=(k, m),
    )


def _table_cells(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)]


def _build_table_variant(where, label, text, options, sections, table, errors, warnings) -> Variant | None:
    """A table of values (§9.2): `{name}` in the text, one row of values and its answer per student."""
    before = len(errors)
    if options or sections:
        errors.append(f"{where}: таблица значений вместе со списком ответов")
    lines = [line for line in table if not _TABLE_SEPARATOR_RE.match(line)]
    if not lines:
        errors.append(f"{where}: в таблице «Значения» нет строк")
        return None
    header = _table_cells(lines[0])
    if not header or header[-1].casefold() not in _TABLE_ANSWER_NAMES:
        errors.append(f"{where}: последний столбец таблицы «Значения» - «ответ»")
        return None
    names = header[:-1]
    for name in names:
        if not name:
            errors.append(f"{where}: пустое имя столбца в таблице «Значения»")
        elif names.count(name) > 1:
            errors.append(f"{where}: столбец «{name}» повторяется")
            break
    used = []
    for m in _PLACEHOLDER_RE.finditer(text):
        if m.group(1) not in used:
            used.append(m.group(1))
    for name in used:
        if name not in names:
            errors.append(f"{where}: подстановка {{{name}}} без столбца в таблице")
    for name in names:
        if name and name not in used:
            errors.append(f"{where}: столбец «{name}» без подстановки {{{name}}} в тексте")
    rows_cells = [_table_cells(line) for line in lines[1:]]
    if len(rows_cells) < TABLE_ROWS_MIN:
        errors.append(f"{where}: строк значений {len(rows_cells)} (нужно от {TABLE_ROWS_MIN})")
    parsed = []
    for n, cells in enumerate(rows_cells, start=1):
        if len(cells) != len(header):
            errors.append(f"{where}: в строке {n} таблицы {len(cells)} ячеек, в заголовке {len(header)}")
            continue
        if any(not c for c in cells):
            errors.append(f"{where}: пустая ячейка в строке {n} таблицы")
            continue
        answer_cell = cells[-1]
        tolerance_text = None
        match = re.match(r"^(.*?)\s*(?:±|\+-|\+/-)\s*(\S+)\s*$", answer_cell)
        if match:
            answer_cell, tolerance_text = match.group(1), match.group(2)
        answers = [_BOLD_RE.sub(lambda m: m.group(1), a).strip() for a in answer_cell.split(" / ")]
        if any(not a for a in answers):
            errors.append(f"{where}: пустой ответ в строке {n} таблицы")
            continue
        parsed.append((cells[:-1], answers, tolerance_text, n))
    if len(errors) > before:
        return None
    numeric = all(len(a) == 1 and parse_number(a[0]) is not None for _, a, _, _ in parsed)
    rows = []
    for values, answers, tolerance_text, n in parsed:
        row_text = text
        for name, value in zip(names, values):
            row_text = row_text.replace("{" + name + "}", value)
        if not numeric:
            if tolerance_text is not None:
                errors.append(f"{where}: допуск ± в строке {n} таблицы, а ответы - текст")
                continue
            rows.append(Variant(label=label, text=row_text, options=(), correct=-1, kind=TEXT,
                                answers=tuple(answers), values=tuple(values)))
            continue
        if tolerance_text is not None:
            tolerance = parse_number(tolerance_text)
            if tolerance is None or tolerance < 0:
                errors.append(f"{where}: допуск «{tolerance_text}» в строке {n} таблицы - не число")
                continue
        else:
            tolerance = _default_tolerance(_decimals(answers[0]))
        rows.append(Variant(label=label, text=row_text, options=(), correct=-1, kind=NUMBER,
                            answers=tuple(answers), number=parse_number(answers[0]), tolerance=tolerance,
                            values=tuple(values)))
    if len(errors) > before:
        return None
    if len(rows) < TABLE_ROWS_RECOMMENDED:
        warnings.append(f"{where}: строк значений {len(rows)} - у соседей значения будут совпадать "
                        f"(рекомендуется от {TABLE_ROWS_RECOMMENDED})")
    return Variant(label=label, text=text, options=(), correct=-1, kind=NUMBER if numeric else TEXT,
                   names=tuple(names), rows=tuple(rows))


def _build_variant(where, label, text, options, marked, errors) -> Variant | None:
    """The kind follows from the list (§2 of the plan); None - the variant is invalid (errors added)."""
    count = len(options)
    if count and len(marked) == count:
        answers, tolerance_text = [], None
        for item in options:
            answer, after = _item_answer(item)
            if not answer:
                errors.append(f"{where}: пустой ответ")
                return None
            match = _TOLERANCE_RE.match(after)
            if match:
                tolerance_text = match.group(1)
            answers.append(answer)
        number = parse_number(answers[0]) if count == 1 else None
        if number is None:
            if tolerance_text is not None:
                errors.append(f"{where}: допуск ± бывает только у числового ответа")
                return None
            return Variant(label=label, text=text, options=(), correct=-1, kind=TEXT, answers=tuple(answers))
        if tolerance_text is not None:
            tolerance = parse_number(tolerance_text)
            if tolerance is None or tolerance < 0:
                errors.append(f"{where}: допуск «{tolerance_text}» - не число")
                return None
        else:
            tolerance = _default_tolerance(_decimals(answers[0]))
        return Variant(
            label=label, text=text, options=(), correct=-1, kind=NUMBER,
            answers=tuple(answers), number=number, tolerance=tolerance,
        )

    valid = True
    if not OPTIONS_MIN <= count <= OPTIONS_MAX:
        errors.append(f"{where}: {count} вариантов ответа (нужно от {OPTIONS_MIN} до {OPTIONS_MAX})")
        valid = False
    if not marked:
        errors.append(f"{where}: отмечено правильных ответов - 0 (нужен хотя бы один {CORRECT_MARK})")
        valid = False
    if not valid:
        return None
    kind = SINGLE if len(marked) == 1 else MULTIPLE
    return Variant(
        label=label, text=text, options=tuple(options), correct=marked[0] if kind == SINGLE else -1,
        kind=kind, correct_options=tuple(marked),
    )


def parse_question_bank(body: str, warnings: list[str] | None = None) -> tuple[str | None, tuple[Question, ...]]:
    """
    Parse the markdown question bank.

    Returns:
        (title from the first `#` heading or None, questions)

    Raises:
        QuizFormatError: listing every invalid question/variant
    """
    title = None
    questions = []
    errors: list[str] = []
    heading = None
    collected: list[tuple[str, bool]] = []

    def flush():
        if heading is not None:
            questions.append(_parse_question(heading, collected, errors, warnings))

    for line, in_code in _structural_lines(body):
        match = None if in_code else _HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            if level == 1 and title is None:
                title = match.group(2).strip()
            if level <= 3:
                flush()
                heading = match.group(2).strip() if level == 3 else None
                collected = []
                continue
        if heading is not None:
            collected.append((line, in_code))
    flush()

    if not questions:
        errors.insert(0, "В файле нет вопросов (заголовков ###)")
    if errors:
        raise QuizFormatError(errors)
    return title, _expand_pools(questions)


def _expand_pools(questions) -> tuple[Question, ...]:
    """A pool `×K` becomes K questions in a row (slots), each with the pool's weight and time."""
    expanded: list[Question] = []
    for question in questions:
        start = len(expanded)
        for slot in range(question.pick):
            expanded.append(replace(question, slot=slot, group=start))
    return tuple(expanded)


def parse_quiz(text: str, overrides: dict | None = None) -> Quiz:
    """
    Parse a stored quiz file (front matter + bank). `overrides` - parameters from
    the admin form, taking precedence over the front matter.

    Raises:
        QuizFormatError
    """
    meta, body = split_front_matter(text)
    warnings: list[str] = []
    bank_title, questions = parse_question_bank(body, warnings)
    settings = settings_from({**meta, **(overrides or {})}, default_title=bank_title)
    return Quiz(settings=settings, questions=questions, body=body, warnings=tuple(warnings))


# ---------------------------------------------------------------------------
# Scoring (§4)
# ---------------------------------------------------------------------------


def question_points(questions, max_points: float) -> list[float]:
    """
    Points for each question: `max_points * weight / sum of weights`; all
    questions weigh the same unless every one of them has a weight.
    """
    weights = [q.weight for q in questions]
    if not weights:
        return []
    if any(w is None for w in weights) or sum(weights) <= 0:
        weights = [1.0] * len(questions)
    total = sum(weights)
    return [max_points * w / total for w in weights]


def format_points(value: float) -> str:
    """Rounded to 2 places, no trailing zeros: 1.5, not 1.50; 2, not 2.00."""
    text = f"{round(value + 1e-12, 2):.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def student_score(points: list[float], credit) -> float:
    """
    Sum of the question points times the student's share for each (§4 of the
    types plan); unanswered and unasked questions give 0. `credit` - a mapping
    question -> share, or an iterable of fully correct questions.
    """
    if not isinstance(credit, dict):
        credit = {i: 1.0 for i in set(credit)}
    return sum(points[i] * share for i, share in credit.items() if 0 <= i < len(points))
