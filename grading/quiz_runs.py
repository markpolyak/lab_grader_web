"""
Running a lecture quiz (docs/QUIZ_PLAN.md §5-§8).

All run state lives in memory of the single backend process and is changed
only on the event loop, under one asyncio.Lock. Blocking work - reading the
roster from Google Sheets, writing scores - runs in threads
(asyncio.to_thread) and never on a student's request path, except the one
roster read when a run is opened (and a re-read for a just-registered student).

Every snapshot sent over SSE is complete (not a delta) and carries a version
number; a reconnecting client simply gets the current one.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

from gspread.utils import ValueInputOption, rowcol_to_a1

from grading.quiz import (
    CHOICE_KINDS,
    MULTIPLE,
    NUMBER,
    SINGLE,
    AnswerError,
    Quiz,
    QuizFormatError,
    build_quiz_file,
    check_answer,
    format_points,
    parse_number,
    parse_quiz,
    student_score,
)
from grading.score import format_score
from grading.sheets_client import cell_from_grid

logger = logging.getLogger(__name__)

CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
CODE_LENGTH = 6
ANSWER_GRACE_SECONDS = 1.0
# "Close the answer on leaving the page" (chosen at opening): once a student's
# time away from the page during one question adds up to this, their answer
# to that question is no longer accepted. Number questions are exempt: a
# calculation needs the phone's calculator, so leaving is only recorded there -
# unless the quiz has its own calculator on the page (`calculator: true`).
AWAY_CLOSE_SECONDS = 3.0
ROSTER_REREAD_SECONDS = 60
FINISHED_CODE_TTL_SECONDS = 3600
FIRST_STUDENT_ROW = 3
HEADER_ROW = 2
OPTION_LETTERS = "ABCDEFGH"
# Which field of the answer request each question kind takes
_ANSWER_FIELD = {SINGLE: "option", MULTIPLE: "options", NUMBER: "value", "text": "value"}
ANSWER_ERRORS = {
    "WRONG_OPTION": "Нет такого варианта ответа",
    "BAD_NUMBER": "Введите число: цифры, точка или запятая",
    "TOO_LONG": "Слишком длинный ответ",
}
LEADERBOARD_AFTER_QUESTION = 5
LEADERBOARD_FINAL = 10
LOBBY_NAMES = 30
# "In the room only": the QR code on the projector changes every slot; a code
# is accepted during its slot and the next one, so a link lives 15-30 s.

LOBBY, QUESTION, REVEAL, FINISHED, CANCELLED = "lobby", "question", "reveal", "finished", "cancelled"
ENDED = (FINISHED, CANCELLED)


class QuizRunError(Exception):
    """A refused action. `code` is stable (the frontend translates it), `status` is the HTTP status."""

    def __init__(self, code: str, status: int, detail: str | None = None, **extra):
        self.code = code
        self.status = status
        self.detail = detail or code
        self.extra = extra
        super().__init__(self.detail)


_DATE_RE = re.compile(r"^(\d{1,2})[./-](\d{1,2})(?:[./-](\d{4}|\d{2}))?$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")


def parse_date_label(text: str) -> tuple[int, int, int | None] | None:
    """`03.11.2026`, `3.11`, `03/11/26`, `2026-11-03` -> (day, month, year or None)."""
    text = (text or "").strip()
    match = _ISO_DATE_RE.match(text)
    if match:
        year, month, day = (int(g) for g in match.groups())
        return (day, month, year) if 1 <= day <= 31 and 1 <= month <= 12 else None
    match = _DATE_RE.match(text)
    if not match:
        return None
    day, month = int(match.group(1)), int(match.group(2))
    year = match.group(3)
    year = None if year is None else (int(year) + 2000 if len(year) == 2 else int(year))
    return (day, month, year) if 1 <= day <= 31 and 1 <= month <= 12 else None


def _same_date(a, b) -> bool:
    return a[:2] == b[:2] and (a[2] is None or b[2] is None or a[2] == b[2])


def quiz_column(values: list[list[str]], short_name: str) -> int | None:
    """
    1-based column whose header in the SECOND row is `short_name` (§2 of the
    plan); failing that, the FIRST row - exact text only, and never for a
    date-like name: the first row holds lab deadlines (dates), and a quiz
    used for attendance is named by the lecture's date, so it could land in
    a lab's column. No other rows: student rows are not headers.

    The header is compared as displayed, and for dates by value: the API gives
    the cell as formatted (`03.11` when the format hides the year), while the
    teacher sees `03.11.2026` in the formula bar. An exact match wins.
    """
    if not short_name or len(values) < HEADER_ROW:
        return None
    wanted = short_name.strip()
    header = [(value or "").strip() for value in values[HEADER_ROW - 1]]
    for idx, value in enumerate(header):
        if value == wanted:
            return idx + 1
    wanted_date = parse_date_label(wanted)
    if wanted_date is None:
        for idx, value in enumerate(values[0]):
            if (value or "").strip() == wanted:
                return idx + 1
        return None
    for idx, value in enumerate(header):
        cell_date = parse_date_label(value)
        if cell_date is not None and _same_date(wanted_date, cell_date):
            return idx + 1
    return None


# ---------------------------------------------------------------------------
# Roster: who is in the course (§6.2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RosterEntry:
    login: str
    group: str
    row: int
    name: str


@dataclass
class Roster:
    entries: dict[str, RosterEntry]           # casefolded login -> entry
    sheets_without_column: list[str]
    read_at: float

    def find(self, login: str) -> RosterEntry | None:
        return self.entries.get(login.casefold())


def read_roster(spreadsheet, info_sheet: str | None, name_column: int, short_name: str, now: float) -> Roster:
    """
    Read every group sheet once (`get_all_values`): GitHub login -> group, row, name.

    Args:
        name_column: `google.student-name-column` (0-based, as in the course config)
    """
    entries: dict[str, RosterEntry] = {}
    without_column = []
    for worksheet in spreadsheet.worksheets():
        if worksheet.title == info_sheet:
            continue
        values = worksheet.get_all_values()
        header = values[0] if values else []
        if "GitHub" not in header:
            logger.warning(f"Quiz roster: sheet '{worksheet.title}' has no GitHub column, skipped")
            continue
        github_col = header.index("GitHub") + 1
        if quiz_column(values, short_name) is None:
            without_column.append(worksheet.title)
        for row in range(FIRST_STUDENT_ROW, len(values) + 1):
            login = cell_from_grid(values, row, github_col).strip()
            if not login:
                continue
            key = login.casefold()
            if key in entries:
                logger.warning(
                    f"Quiz roster: login '{login}' is in sheets '{entries[key].group}' and "
                    f"'{worksheet.title}' - the first one is used"
                )
                continue
            entries[key] = RosterEntry(
                login=login, group=worksheet.title, row=row,
                name=cell_from_grid(values, row, name_column + 1).strip(),
            )
    return Roster(entries=entries, sheets_without_column=without_column, read_at=now)


# ---------------------------------------------------------------------------
# Writing scores (§7)
# ---------------------------------------------------------------------------


def write_scores(spreadsheet, short_name: str, scores: dict[str, list[tuple[RosterEntry, str]]],
                 separator: str, comments: dict[str, str] | None = None) -> dict[str, dict]:
    """
    Write scores, one `batch_update` per sheet; only empty cells are written.

    Args:
        scores: group -> [(entry, score as "1.5")]
        comments: login -> text of a comment (a Sheets comment thread, not a
            note: editors see it, viewers do not) on that student's written
            cell. A failed comment never fails the score.

    Returns:
        group -> {"written": [logins], "skipped": [{"login", "name", "value"}],
                  "missing_column": bool, "error": str | None,
                  "comments": int, "comment_error": str | None}
    """
    comments = comments or {}
    report = {}
    for group, items in scores.items():
        result = {"written": [], "skipped": [], "missing_column": False, "error": None,
                  "comments": 0, "comment_error": None}
        report[group] = result
        try:
            worksheet = spreadsheet.worksheet(group)
            values = worksheet.get_all_values()
            col = quiz_column(values, short_name)
            if col is None:
                result["missing_column"] = True
                continue
            updates = []
            for entry, score in items:
                current = cell_from_grid(values, entry.row, col).strip()
                if current:
                    result["skipped"].append({"login": entry.login, "name": entry.name, "value": current})
                    continue
                updates.append((entry, format_score(score, separator)))
            if updates:
                worksheet.batch_update(
                    [{"range": rowcol_to_a1(e.row, col), "values": [[v]]} for e, v in updates],
                    raw=False, value_input_option=ValueInputOption.user_entered,
                )
            result["written"] = [e.login for e, _ in updates]
        except Exception as e:  # one broken sheet must not lose the others
            logger.exception(f"Quiz: writing scores to sheet '{group}' failed")
            result["error"] = str(e)
            continue
        notes = [(e, comments[e.login]) for e, _ in updates if comments.get(e.login)]
        if notes:
            try:
                _insert_comments(spreadsheet, worksheet.id, col, notes)
                result["comments"] = len(notes)
            except Exception as e:
                logger.warning(f"Quiz: comments on sheet '{group}' not saved: {e}")
                result["comment_error"] = str(e)
    return report


def _insert_comments(spreadsheet, sheet_id: int, col: int, notes: list[tuple[RosterEntry, str]]) -> None:
    """Comment threads (Sheets API `insertComment`) on the score cells, one batch."""
    response = spreadsheet.batch_update({"requests": [
        {"insertComment": {
            "content": text[:2000],
            "coordinate": {"sheetId": sheet_id, "rowIndex": entry.row - 1, "columnIndex": col - 1},
        }}
        for entry, text in notes
    ]})
    state = (response or {}).get("commentUpdateState")
    if state not in (None, "ALL_SAVED", "NO_UPDATES_REQUESTED"):
        raise RuntimeError(f"commentUpdateState={state}")


def away_comment(run: "QuizRun", participant: "Participant") -> str | None:
    """Text of the teacher-only cell comment, or None if the student never left the page."""
    if not participant.away_count:
        return None
    parts = [
        f"В{i + 1}: {participant.away_count[i]}× {participant.away_seconds.get(i, 0.0):.0f} с"
        for i in sorted(participant.away_count)
    ]
    total = sum(participant.away_count.values())
    seconds = sum(participant.away_seconds.values())
    return (
        f"Квиз «{run.quiz.settings.title}»: во время вопросов уходил со страницы "
        f"(другое приложение, вкладка или погасший экран) - {'; '.join(parts)}. "
        f"Всего {total}×, {seconds:.0f} с."
    )


# ---------------------------------------------------------------------------
# Answer log (§8)
# ---------------------------------------------------------------------------


class RunLog:
    """`{LOG_DIR}/quiz/{course_id}/{run_id}.jsonl` - one line per event, for disputes."""

    def __init__(self, log_dir: str | None, course_id: str, run_id: str, clock: Callable[[], float]):
        self.path = os.path.join(log_dir, "quiz", course_id, f"{run_id}.jsonl") if log_dir else None
        self.clock = clock

    def write(self, event: str, **data) -> None:
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": self.clock(), "event": event, **data}, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.error(f"Quiz log {self.path}: {e}")


# ---------------------------------------------------------------------------
# A run
# ---------------------------------------------------------------------------


def choose_variants(quiz: Quiz, rng: random.Random) -> list[int]:
    """The variant everyone gets for each question; a pool `×K` gets K different ones."""
    choice: list[int] = []
    for question in quiz.questions:
        if question.slot == 0:
            drawn = rng.sample(range(len(question.variants)), question.pick)
        choice.append(drawn[question.slot])
    return choice


@dataclass
class Participant:
    entry: RosterEntry
    joined_at: float
    # question index -> the answer: an option id (its position in the file),
    # a sorted list of option ids (multiple choice) or the typed text
    answers: dict[int, object] = field(default_factory=dict)
    # question index -> share of its points (0..1; partial for multiple choice)
    credit: dict[int, float] = field(default_factory=dict)
    # question index -> seconds from the question's start to the answer (server time)
    answer_seconds: dict[int, float] = field(default_factory=dict)
    # The student asked not to be named on the projector (their place stays)
    hidden: bool = False
    # Left the quiz page while a question was open and not yet answered:
    # question index -> how many times / seconds away (teacher-only, results.csv)
    away_count: dict[int, int] = field(default_factory=dict)
    away_seconds: dict[int, float] = field(default_factory=dict)
    # An absence still going on: (question, since); closed by focus(away=False),
    # the answer or the end of the question
    away_open: tuple[int, float] | None = None
    # Joining order (0, 1, ...): picks the row of a table of values (§9.2)
    order: int = 0

    @property
    def correct(self) -> set[int]:
        """Questions answered fully correctly."""
        return {q for q, share in self.credit.items() if share >= 1}

    @property
    def display_name(self) -> str | None:
        """What the projector shows: the GitHub login the student chose, never the name from the sheet."""
        return None if self.hidden else self.entry.login


@dataclass
class QuizRun:
    run_id: str
    code: str
    course_id: str
    course_name: str
    quiz_id: str
    quiz: Quiz
    # question index -> index of the variant (А/Б/...) everyone gets
    variant_choice: list[int]
    roster: Roster
    log: RunLog
    created_at: float
    state: str = LOBBY
    question_index: int = -1
    deadline: float | None = None
    ended_at: float | None = None
    participants: dict[str, Participant] = field(default_factory=dict)  # casefolded login
    asked: int = 0
    write_report: dict | None = None
    writing: bool = False
    version: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    reveal_task: asyncio.Task | None = None
    # Auto-advance from reveal to the next question (reveal-seconds); None -
    # by the teacher's button only (setting 0, or "Пауза" pressed).
    next_at: float | None = None
    advance_task: asyncio.Task | None = None
    # "In the room only" (chosen when the run is opened): the question text is
    # shown on the projector only, joining closes when the first question ends.
    in_room: bool = False
    # Leaderboard on the projector and places on the phones (chosen at opening)
    leaderboard: bool = True
    # Close a question's answer once the time away from the page during it
    # reaches AWAY_CLOSE_SECONDS (chosen at opening)
    away_close: bool = False
    _ranking_cache: tuple | None = field(default=None, repr=False)

    # -- leaderboard -------------------------------------------------------

    def ranking(self) -> list[tuple[int, "Participant", float, float]]:
        """
        Standings: points first (the same as in the spreadsheet), then less total
        time on the correctly answered questions. The same rule after every
        question and at the end, so the final board is simply the last one.

        Returns:
            [(place, participant, points, seconds)], equal points and time share a place
        """
        if self._ranking_cache is not None and self._ranking_cache[0] == self.version:
            return self._ranking_cache[1]
        points = self.points()
        rows = []
        for p in self.participants.values():
            score = round(student_score(points, p.credit), 6)
            seconds = round(sum(p.answer_seconds.get(q, 0.0) for q in p.correct), 3)
            rows.append((score, seconds, p))
        rows.sort(key=lambda r: (-r[0], r[1], r[2].joined_at))
        ranking, place = [], 0
        for n, (score, seconds, p) in enumerate(rows):
            if n == 0 or (score, seconds) != (rows[n - 1][0], rows[n - 1][1]):
                place = n + 1
            ranking.append((place, p, score, seconds))
        self._ranking_cache = (self.version, ranking)
        return ranking

    def leaderboard_rows(self, limit: int) -> list[dict]:
        """The top of the standings - only those with points: no medal for zero."""
        return [
            {"place": place, "name": p.display_name, "points": format_points(score), "seconds": round(seconds, 1)}
            for place, p, score, seconds in self.ranking()[:limit]
            if score > 0
        ]

    def place_of(self, participant: "Participant") -> int | None:
        for place, p, _score, _seconds in self.ranking():
            if p is participant:
                return place
        return None

    def fastest_correct(self, i: int) -> dict | None:
        """Who answered question i correctly first - a chance to shine outside the top."""
        best = None
        for p in self.participants.values():
            if i in p.correct and i in p.answer_seconds:
                if best is None or p.answer_seconds[i] < best.answer_seconds[i]:
                    best = p
        if best is None:
            return None
        return {"name": best.display_name, "seconds": round(best.answer_seconds[i], 1)}

    def join_open(self) -> bool:
        """New participants: always, or - in the room only - until the first question ends."""
        if not self.in_room:
            return self.state not in ENDED
        return self.state == LOBBY or (self.state == QUESTION and self.question_index == 0)

    # -- helpers -----------------------------------------------------------

    @property
    def total(self) -> int:
        return len(self.quiz.questions)

    @property
    def per_student(self) -> bool:
        return self.quiz.settings.variants_per_student

    def variant_index(self, i: int, login: str | None = None) -> int:
        """
        Which variant of question i this student gets: the run's common choice,
        or - for a test (`variants-per-student`) - the student's own, stable
        across reconnects.
        """
        question = self.quiz.questions[i]
        count = len(question.variants)
        if not self.per_student or count == 1:
            return self.variant_choice[i]
        if not login:
            raise ValueError("variants differ per student - a login is required")
        if question.pick > 1:
            # A pool: the student's own K different questions of the topic
            rng = random.Random(f"{self.run_id}:{login.casefold()}:{question.group}:pick")
            return rng.sample(range(count), question.pick)[question.slot]
        return random.Random(f"{self.run_id}:{login.casefold()}:{i}:variant").randrange(count)

    def variant(self, i: int, login: str | None = None):
        return self.quiz.questions[i].variants[self.variant_index(i, login)]

    def student_variant(self, i: int, login: str | None):
        """
        What this student is asked: their variant, and for a table of values
        (§9.2) its row - rows are shuffled per run, the k-th to join gets row
        k mod n, so nobody shares a row while rows last. None for a table
        variant and someone who has not joined (no row yet).
        """
        variant = self.variant(i, login or "-")
        if not variant.rows:
            return variant
        participant = self.participants.get(login.casefold()) if login else None
        if participant is None:
            return None
        rows = list(range(len(variant.rows)))
        random.Random(f"{self.run_id}:{i}:rows").shuffle(rows)
        return variant.rows[rows[participant.order % len(rows)]]

    def away_closes(self, i: int) -> bool:
        """
        Leaving the page can close question i: the rule is on, and it is not a
        number question - or the page has a calculator for it.
        """
        if not self.away_close or not 0 <= i < len(self.quiz.questions):
            return False
        return self.quiz.questions[i].kind != NUMBER or self.quiz.settings.calculator

    def answer_closed(self, participant: "Participant", i: int) -> bool:
        """Question i is closed for this student: they were away from the page too long during it."""
        return self.away_closes(i) and participant.away_seconds.get(i, 0.0) >= AWAY_CLOSE_SECONDS

    def option_order(self, login: str, i: int) -> list[int]:
        """
        Per-student shuffle, stable across reconnects (§5.3); for an answer
        pool - of the student's own set from the pool.
        """
        key = login.casefold()
        order = self.variant(i, login or "-").pick_shown(f"{self.run_id}:{key}:{i}:set")
        random.Random(f"{self.run_id}:{key}:{i}").shuffle(order)
        return order

    def points(self) -> list[float]:
        return self.quiz.question_points()

    def score_of(self, participant: Participant) -> float:
        return student_score(self.points(), participant.credit)

    def seconds_for(self, i: int) -> int:
        return self.quiz.seconds_for(i) if 0 <= i < len(self.quiz.questions) else self.quiz.settings.seconds_per_question

    def bump(self) -> None:
        self.version += 1
        event, self.changed = self.changed, asyncio.Event()
        event.set()

    def remaining_ms(self, now: float) -> int:
        if self.state != QUESTION or self.deadline is None:
            return 0
        return max(0, int((self.deadline - now) * 1000))

    # -- snapshots (§9.3) --------------------------------------------------

    def _base(self, now: float) -> dict:
        return {
            "version": self.version,
            "state": self.state,
            "course": self.course_name,
            "course_id": self.course_id,
            "title": self.quiz.settings.title,
            "question": self.question_index,
            "total": self.total,
            "seconds": self.seconds_for(self.question_index),
            "remaining_ms": self.remaining_ms(now),
            "next_in_ms": (
                max(0, int((self.next_at - now) * 1000))
                if self.state == REVEAL and self.next_at is not None else None
            ),
        }

    def student_snapshot(self, login: str | None, now: float) -> dict:
        data = self._base(now)
        data["in_room"] = self.in_room
        # The phone warns about the rule (the name avoids "away": no away data on phones)
        data["focus_rule"] = self.away_close
        if self.away_close and not self.quiz.settings.calculator and any(
            q.kind == NUMBER for q in self.quiz.questions
        ):
            # Number questions stay open under the rule (§10.1 of the types plan)
            data["number_open"] = True
        participant = self.participants.get(login.casefold()) if login else None
        data["joined"] = participant is not None
        if self.state in (QUESTION, REVEAL):
            i = self.question_index
            base = self.variant(i, login or "-")
            variant = self.student_variant(i, login) or base
            order = self.option_order(login or "", i)
            if not self.in_room:
                # In the room only, the question is on the projector, not on the phone.
                data["text"] = variant.text if variant is not base or not base.rows else base.projector_text()
            if variant.values:
                data["values"] = [{"name": n, "value": v} for n, v in zip(base.names, variant.values)]
            data["kind"] = variant.kind
            if variant.kind == NUMBER and self.quiz.settings.calculator:
                data["calculator"] = True
            if variant.kind in CHOICE_KINDS:
                data["options"] = [{"id": o, "text": variant.options[o]} for o in order]
            precision = variant.precision()
            if precision is not None:
                data["precision"] = precision
            answer = participant.answers.get(i) if participant else None
            data["answer"] = answer
            if participant is not None and answer is None and self.answer_closed(participant, i):
                data["closed"] = True
            if self.state == REVEAL and not (base.rows and variant is base):
                # The correct answer leaves the server only after the deadline.
                data["correct"] = variant.correct_answer(order)
                share = participant.credit.get(i, 0.0) if participant and answer is not None else 0.0
                data["answered_correctly"] = answer is not None and share >= 1
                data["credit"] = round(share, 4)
        if self.state == FINISHED and participant:
            data["score"] = format_points(self.score_of(participant))
            data["max_points"] = format_points(self.quiz.settings.max_points)
        if participant is not None:
            data["hidden"] = participant.hidden
            if self.leaderboard and self.state in (REVEAL, FINISHED):
                data["place"] = self.place_of(participant)
                data["of"] = len(self.participants)
        return data

    def projector_snapshot(self, now: float) -> dict:
        data = self._base(now)
        data.update({
            "run_id": self.run_id,
            "code": self.code,
            "quiz_id": self.quiz_id,
            "short_name": self.quiz.settings.short_name,
            "joined": len(self.participants),
            "warnings": self.warnings(),
        })
        data["variants_per_student"] = self.per_student
        data["in_room"] = self.in_room
        data["leaderboard_on"] = self.leaderboard
        if self.state == LOBBY:
            # Participants are kept in joining order (also when replayed from the log)
            newest = list(reversed(self.participants.values()))[:LOBBY_NAMES]
            data["joined_names"] = [p.display_name for p in newest]
        if self.leaderboard and self.state == REVEAL:
            data["leaderboard"] = self.leaderboard_rows(LEADERBOARD_AFTER_QUESTION)
            data["fastest"] = self.fastest_correct(self.question_index)
        if self.leaderboard and self.state == FINISHED:
            data["leaderboard"] = self.leaderboard_rows(LEADERBOARD_FINAL)
        if self.state in (QUESTION, REVEAL) and self.per_student and len(self.quiz.questions[self.question_index].variants) > 1:
            # No common text to show: everyone has their own variant. The
            # projector shows progress, then how each variant went.
            i = self.question_index
            data["label"] = self.quiz.questions[i].display_label
            data["answered"] = sum(1 for p in self.participants.values() if i in p.answers)
            if self.state == REVEAL:
                stats = {}
                for p in self.participants.values():
                    v = self.variant_index(i, p.entry.login)
                    row = stats.setdefault(v, {"answered": 0, "correct": 0})
                    if i in p.answers:
                        row["answered"] += 1
                        row["correct"] += int(i in p.correct)
                data["by_variant"] = [
                    {"label": variant.label or str(v + 1), **stats.get(v, {"answered": 0, "correct": 0})}
                    for v, variant in enumerate(self.quiz.questions[i].variants)
                ]
        elif self.state in (QUESTION, REVEAL):
            i = self.question_index
            variant = self.variant(i, "-")
            data["text"] = variant.projector_text()
            data["kind"] = variant.kind
            if variant.rows:
                # A table of values: everyone has their own values and answer
                data["table"] = True
            if variant.show is not None:
                # An answer pool: everyone has their own options - none on the projector
                data["pool"] = True
            elif variant.kind in CHOICE_KINDS and (not self.in_room or self.state == REVEAL):
                # In the room only the answers are on the phones (each in its own
                # order); the projector shows them with the correct one at reveal.
                data["options"] = [
                    {"id": o, "letter": OPTION_LETTERS[o], "text": text} for o, text in enumerate(variant.options)
                ]
            data["answered"] = sum(1 for p in self.participants.values() if i in p.answers)
            if self.state == REVEAL:
                answered = [p for p in self.participants.values() if i in p.answers]
                if not variant.rows:
                    data["correct"] = variant.correct_answer()
                if variant.rows:
                    data["right"] = sum(1 for p in answered if p.credit.get(i, 0.0) >= 1)
                elif variant.show is not None:
                    data["correct_texts"] = [variant.options[o] for o in variant.correct_options]
                    data["right"] = sum(1 for p in answered if p.credit.get(i, 0.0) >= 1)
                elif variant.kind in CHOICE_KINDS:
                    # Multiple choice: how many students ticked each option
                    counts = [0] * len(variant.options)
                    for p in answered:
                        chosen = p.answers[i]
                        for o in (chosen if isinstance(chosen, list) else [chosen]):
                            counts[o] += 1
                    data["distribution"] = counts
                else:
                    data["right"] = sum(1 for p in answered if p.credit.get(i, 0.0) >= 1)
                    if variant.kind == NUMBER:
                        data["wrong_numbers"] = self.frequent_wrong_numbers(i, answered)
        if self.state == FINISHED:
            scores = [self.score_of(p) for p in self.participants.values()]
            data["summary"] = {
                "participants": len(scores),
                "average": format_points(sum(scores) / len(scores)) if scores else None,
                "max_points": format_points(self.quiz.settings.max_points),
                "asked": self.asked,
            }
            data["writing"] = self.writing
            data["write_report"] = self.write_report
        return data

    def frequent_wrong_numbers(self, i: int, answered: list["Participant"], limit: int = 3) -> list[dict]:
        """
        The most frequent wrong numbers for question i - a reason to go over the
        mistake. Numbers only: typed text is never put on the projector.
        """
        counts: dict = {}
        for p in answered:
            if p.credit.get(i, 0.0) >= 1:
                continue
            value = parse_number(p.answers[i])
            if value is None:
                continue
            key = value.normalize()
            counts[key] = counts.get(key, 0) + 1
        top = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:limit]
        return [{"value": format(v, "f"), "count": n} for v, n in top]

    def warnings(self) -> list[str]:
        missing = self.roster.sheets_without_column
        if not missing:
            return []
        return [
            f"В листах {', '.join(missing)} нет столбца «{self.quiz.settings.short_name}»: "
            "результаты этих групп не будут записаны"
        ]

    def summary(self) -> dict:
        return {
            "run_id": self.run_id, "code": self.code, "course_id": self.course_id, "quiz_id": self.quiz_id,
            "state": self.state, "warnings": self.warnings(),
        }


# ---------------------------------------------------------------------------
# All runs of the process
# ---------------------------------------------------------------------------


def replay_events(events: list[dict], log: RunLog) -> QuizRun:
    """
    Rebuild a run from its log events (the first one is `open`): after a
    restart (`QuizRunManager.recover`) and for the results of a past run.
    Writes nothing; timers are not started.
    """
    opened = events[0]
    quiz = parse_quiz(opened["quiz_text"])
    run = QuizRun(
        run_id=opened["run_id"],
        code=opened["code"],
        course_id=opened["course_id"],
        course_name=opened.get("course_name", opened["course_id"]),
        quiz_id=opened.get("quiz_id", ""),
        quiz=quiz,
        variant_choice=list(opened["variant_choice"]),
        # Only the participants are known; anyone else re-reads the
        # sheets on joining (read_at=0 makes the 60 s rule pass).
        roster=Roster(entries={}, sheets_without_column=list(opened.get("sheets_without_column", [])),
                      read_at=0.0),
        log=log,
        created_at=opened.get("created_at", opened["ts"]),
        in_room=bool(opened.get("in_room")),
        leaderboard=bool(opened.get("leaderboard", True)),
        away_close=bool(opened.get("away_close")),
    )
    report = None
    for e in events[1:]:
        kind = e.get("event")
        if kind == "join":
            entry = RosterEntry(login=e["login"], group=e["group"], row=e.get("row", 0), name=e.get("name", ""))
            run.roster.entries[entry.login.casefold()] = entry
            run.participants.setdefault(
                entry.login.casefold(),
                Participant(entry=entry, joined_at=e["ts"], hidden=bool(e.get("hidden")),
                            order=len(run.participants)),
            )
        elif kind == "visibility":
            participant = run.participants.get(e["login"].casefold())
            if participant is not None:
                participant.hidden = bool(e.get("hidden"))
        elif kind == "question":
            run.state, run.question_index = QUESTION, e["question"]
            run.asked = e["question"] + 1
            run.deadline = e["deadline"]
        elif kind == "reveal":
            run.state = REVEAL
            run.next_at = e.get("next_at")
        elif kind == "hold":
            run.next_at = None
        elif kind == "answer" and e.get("accepted"):
            participant = run.participants.get(e["login"].casefold())
            if participant is not None:
                q = e["question"]
                participant.answers[q] = next(
                    e[k] for k in ("option", "options", "value") if e.get(k) is not None
                )
                started = run.deadline - run.seconds_for(q)
                participant.answer_seconds[q] = max(0.0, e["received"] - started)
                # Logs before the question kinds have only `correct`
                participant.credit[q] = float(e["credit"]) if "credit" in e else (1.0 if e.get("correct") else 0.0)
        elif kind == "away":
            participant = run.participants.get(e["login"].casefold())
            if participant is not None:
                q = e["question"]
                participant.away_count[q] = participant.away_count.get(q, 0) + 1
                participant.away_seconds[q] = participant.away_seconds.get(q, 0.0) + float(e.get("seconds", 0))
        elif kind == "finish":
            run.state, run.ended_at = FINISHED, e["ts"]
        elif kind == "cancel":
            run.state, run.ended_at = CANCELLED, e["ts"]
        elif kind == "write":
            report = _merge_reports(report, e.get("report") or {})
    run.write_report = report
    return run


class QuizRunManager:
    """
    Registry and state machine of quiz runs.

    `roster_reader(course_info, short_name) -> Roster` and
    `score_writer(course_info, short_name, scores) -> report` are blocking and
    called in threads; tests replace them.
    """

    def __init__(
        self,
        roster_reader: Callable,
        score_writer: Callable,
        log_dir: str | None = None,
        clock: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ):
        self.roster_reader = roster_reader
        self.score_writer = score_writer
        self.log_dir = log_dir
        self.clock = clock
        self.rng = rng or random.SystemRandom()
        self.runs: dict[str, QuizRun] = {}
        self.by_code: dict[str, str] = {}
        self._lock: asyncio.Lock | None = None
        self._course_info: dict[str, dict] = {}

    @property
    def lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    # -- lookup ------------------------------------------------------------

    def get(self, run_id: str) -> QuizRun | None:
        return self.runs.get(run_id)

    def by_student_code(self, code: str) -> QuizRun | None:
        run = self.runs.get(self.by_code.get(code.lower(), ""))
        if run is None:
            return None
        if run.state in ENDED and run.ended_at is not None and self.clock() - run.ended_at > FINISHED_CODE_TTL_SECONDS:
            return None
        return run

    def active_for_course(self, course_id: str) -> QuizRun | None:
        for run in self.runs.values():
            if run.course_id == course_id and run.state not in ENDED:
                return run
        return None

    def _new_code(self) -> str:
        while True:
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
            if code not in self.by_code:
                return code

    def _forget_old(self) -> None:
        now = self.clock()
        for run_id, run in list(self.runs.items()):
            if run.state in ENDED and run.ended_at and now - run.ended_at > 2 * FINISHED_CODE_TTL_SECONDS:
                self.by_code.pop(run.code, None)
                self.runs.pop(run_id, None)

    # -- opening -----------------------------------------------------------

    async def open(self, course_id: str, course_info: dict, quiz_id: str, quiz: Quiz, in_room: bool = False,
                   leaderboard: bool = True, away_close: bool = False) -> QuizRun:
        """lobby: read the roster, pick the variants, issue the code. 409 if the course has a run going."""
        if in_room and quiz.settings.variants_per_student:
            raise QuizRunError(
                "IN_ROOM_WITH_VARIANTS", 400,
                "Режим «только в аудитории» несовместим с разными вариантами: на экране один общий вопрос",
            )
        existing = self.active_for_course(course_id)
        if existing:
            raise QuizRunError("RUN_IN_PROGRESS", 409, "У курса уже идёт квиз", run_id=existing.run_id)

        roster = await asyncio.to_thread(self.roster_reader, course_info, quiz.settings.short_name)

        async with self.lock:
            existing = self.active_for_course(course_id)
            if existing:
                raise QuizRunError("RUN_IN_PROGRESS", 409, "У курса уже идёт квиз", run_id=existing.run_id)
            self._forget_old()
            run_id = uuid.uuid4().hex
            run = QuizRun(
                run_id=run_id,
                code=self._new_code(),
                course_id=course_id,
                course_name=str(course_info.get("name", course_id)),
                quiz_id=quiz_id,
                quiz=quiz,
                variant_choice=choose_variants(quiz, self.rng),
                roster=roster,
                log=RunLog(self.log_dir, course_id, run_id, self.clock),
                created_at=self.clock(),
                in_room=in_room,
                leaderboard=leaderboard,
                away_close=away_close,
            )
            self.runs[run_id] = run
            self.by_code[run.code] = run_id
            self._course_info[run_id] = course_info
            run.log.write(
                # Everything needed to rebuild the run after a backend restart
                # (recover): the quiz as it was at opening, the variants drawn.
                "open", run_id=run_id, code=run.code, course_id=course_id, course_name=run.course_name,
                created_at=run.created_at, quiz_text=build_quiz_file(quiz.settings, quiz.body),
                variant_choice=run.variant_choice,
                in_room=in_room, leaderboard=leaderboard, away_close=away_close,
                quiz_id=quiz_id, settings=quiz.settings.to_front_matter(),
                variants="per-student" if quiz.settings.variants_per_student
                else [q.variants[v].label for q, v in zip(quiz.questions, run.variant_choice)],
                roster_size=len(roster.entries), sheets_without_column=roster.sheets_without_column,
            )
            return run

    # -- teacher actions ---------------------------------------------------

    async def start(self, run: QuizRun) -> None:
        async with self.lock:
            if run.state != LOBBY:
                raise QuizRunError("BAD_STATE", 409, "Квиз уже начат или завершён")
            self._ask(run, 0)

    async def next(self, run: QuizRun) -> None:
        async with self.lock:
            self._expire_locked(run)
            if run.state != REVEAL:
                raise QuizRunError("BAD_STATE", 409, "Следующий вопрос доступен после показа ответа")
            self._next_locked(run)

    def _next_locked(self, run: QuizRun) -> None:
        if run.question_index + 1 < run.total:
            self._ask(run, run.question_index + 1)
        else:
            self._finish_locked(run)

    async def end_question(self, run: QuizRun) -> None:
        """The teacher ends the question early: the answer is shown now, later answers are too late."""
        async with self.lock:
            if run.state != QUESTION:
                raise QuizRunError("BAD_STATE", 409, "Сейчас не идёт вопрос")
            self._cancel_timer(run)
            self._expire_locked(run, force=True, early=True)

    async def hold(self, run: QuizRun) -> None:
        """Stay on the answer (e.g. to discuss it): no auto-advance, "Дальше" moves on."""
        async with self.lock:
            if run.state != REVEAL:
                raise QuizRunError("BAD_STATE", 409, "Пауза возможна только при показе ответа")
            self._cancel_advance(run)
            run.next_at = None
            run.log.write("hold", question=run.question_index)
            run.bump()

    async def finish(self, run: QuizRun) -> None:
        async with self.lock:
            if run.state == LOBBY or run.state in ENDED:
                raise QuizRunError("BAD_STATE", 409, "Завершить можно только начатый квиз")
            self._finish_locked(run)

    async def cancel(self, run: QuizRun) -> None:
        async with self.lock:
            if run.state in ENDED:
                raise QuizRunError("BAD_STATE", 409, "Квиз уже завершён")
            self._cancel_timer(run)
            self._close_all_away(run)
            run.state = CANCELLED
            run.ended_at = self.clock()
            run.log.write("cancel")
            run.bump()

    async def retry_write(self, run: QuizRun) -> None:
        async with self.lock:
            if run.state != FINISHED or run.writing:
                raise QuizRunError("BAD_STATE", 409, "Запись сейчас невозможна")
            self._start_write(run)

    def _ask(self, run: QuizRun, i: int) -> None:
        now = self.clock()
        run.state = QUESTION
        run.question_index = i
        run.asked = i + 1
        run.deadline = now + run.seconds_for(i)
        run.next_at = None
        self._cancel_advance(run)
        run.log.write("question", question=i, deadline=run.deadline)
        run.bump()
        self._cancel_timer(run)
        try:
            run.reveal_task = asyncio.get_running_loop().create_task(
                self._reveal_later(run, i, run.deadline + ANSWER_GRACE_SECONDS - now)
            )
        except RuntimeError:
            run.reveal_task = None

    def _cancel_timer(self, run: QuizRun) -> None:
        if run.reveal_task and not run.reveal_task.done():
            run.reveal_task.cancel()
        run.reveal_task = None
        self._cancel_advance(run)

    def _cancel_advance(self, run: QuizRun) -> None:
        if run.advance_task and not run.advance_task.done() and run.advance_task is not asyncio.current_task():
            run.advance_task.cancel()
        run.advance_task = None

    def _schedule_advance(self, run: QuizRun) -> None:
        if run.next_at is None:
            return
        try:
            run.advance_task = asyncio.get_running_loop().create_task(
                self._advance_later(run, run.question_index, max(0.0, run.next_at - self.clock()))
            )
        except RuntimeError:
            run.advance_task = None

    async def _advance_later(self, run: QuizRun, i: int, delay: float) -> None:
        await asyncio.sleep(delay)
        async with self.lock:
            if run.state == REVEAL and run.question_index == i and run.next_at is not None:
                run.log.write("auto_next", question=i)
                self._next_locked(run)

    async def _reveal_later(self, run: QuizRun, i: int, delay: float) -> None:
        await asyncio.sleep(max(0.0, delay))
        await self.reveal_if_due(run, i, force=True)

    async def reveal_if_due(self, run: QuizRun, i: int | None = None, force: bool = False) -> None:
        """question(i) -> reveal(i) once the deadline (plus the grace) has passed."""
        async with self.lock:
            if i is not None and run.question_index != i:
                return
            self._expire_locked(run, force=force)

    def _expire_locked(self, run: QuizRun, force: bool = False, early: bool = False) -> None:
        if run.state != QUESTION or run.deadline is None:
            return
        if force or self.clock() > run.deadline + ANSWER_GRACE_SECONDS:
            self._close_all_away(run)
            run.state = REVEAL
            reveal_seconds = run.quiz.settings.reveal_seconds
            run.next_at = self.clock() + reveal_seconds if reveal_seconds > 0 else None
            run.log.write("reveal", question=run.question_index, next_at=run.next_at, early=early)
            self._schedule_advance(run)
            run.bump()

    def _finish_locked(self, run: QuizRun) -> None:
        self._cancel_timer(run)
        self._close_all_away(run)
        run.state = FINISHED
        run.ended_at = self.clock()
        run.log.write(
            "finish", asked=run.asked,
            scores={p.entry.login: format_points(run.score_of(p)) for p in run.participants.values()},
        )
        run.bump()
        self._start_write(run)

    # -- writing -----------------------------------------------------------

    def _start_write(self, run: QuizRun) -> None:
        run.writing = True
        run.bump()
        try:
            asyncio.get_running_loop().create_task(self._write(run))
        except RuntimeError:
            run.writing = False

    def _pending_scores(self, run: QuizRun) -> dict[str, list[tuple[RosterEntry, str]]]:
        """Scores not yet written (a retry writes only those - §7)."""
        done = set()
        for group in (run.write_report or {}).values():
            done.update(group.get("written", []))
            done.update(s["login"] for s in group.get("skipped", []))
        scores: dict[str, list] = {}
        for p in run.participants.values():
            if p.entry.login in done:
                continue
            scores.setdefault(p.entry.group, []).append((p.entry, format_points(run.score_of(p))))
        return scores

    async def _write(self, run: QuizRun) -> None:
        pending = self._pending_scores(run)
        comments = {}
        for p in run.participants.values():
            text = away_comment(run, p)
            if text:
                comments[p.entry.login] = text
        try:
            report = await asyncio.to_thread(
                self.score_writer, self._course_info.get(run.run_id, {}), run.quiz.settings.short_name, pending,
                comments,
            ) if pending else {}
        except Exception as e:
            logger.exception(f"Quiz run {run.run_id}: writing scores failed")
            report = {group: {"written": [], "skipped": [], "missing_column": False, "error": str(e)}
                      for group in pending}
        async with self.lock:
            run.write_report = _merge_reports(run.write_report, report)
            run.writing = False
            run.log.write("write", report=report)
            run.bump()

    # -- students ----------------------------------------------------------

    async def join(self, run: QuizRun, login: str, hidden: bool = False) -> Participant:
        """A new participant; in the room only - until the first question ends."""
        if run.state in ENDED:
            raise QuizRunError("QUIZ_FINISHED", 410, "Квиз уже завершён")
        existing = run.participants.get(login.casefold())
        if existing is not None:
            if existing.hidden != hidden:
                await self.set_hidden(run, login, hidden)
            return existing
        self._check_join_allowed(run)
        entry = run.roster.find(login)
        if entry is None and self.clock() - run.roster.read_at > ROSTER_REREAD_SECONDS:
            # Maybe registered a minute ago - read the sheets again (in a thread).
            course_info = self._course_info.get(run.run_id, {})
            roster = await asyncio.to_thread(self.roster_reader, course_info, run.quiz.settings.short_name)
            async with self.lock:
                run.roster = roster
            entry = roster.find(login)
        if entry is None:
            raise QuizRunError("NOT_IN_COURSE", 403, "Вас нет в таблице курса: зарегистрируйтесь в своей группе")

        async with self.lock:
            if run.state in ENDED:
                raise QuizRunError("QUIZ_FINISHED", 410, "Квиз уже завершён")
            key = login.casefold()
            participant = run.participants.get(key)
            if participant is None:
                self._check_join_allowed(run)
                participant = Participant(entry=entry, joined_at=self.clock(), hidden=hidden,
                                          order=len(run.participants))
                run.participants[key] = participant
                run.log.write("join", login=entry.login, group=entry.group, row=entry.row, name=entry.name,
                              hidden=hidden)
                run.bump()
            return participant

    async def set_hidden(self, run: QuizRun, login: str, hidden: bool) -> None:
        """"Не показывать меня в рейтинге" - the place stays, the login is not shown."""
        async with self.lock:
            participant = run.participants.get(login.casefold())
            if participant is None:
                raise QuizRunError("NOT_JOINED", 409, "Сначала подключитесь к квизу")
            if participant.hidden != hidden:
                participant.hidden = hidden
                run.log.write("visibility", login=participant.entry.login, hidden=hidden)
                run.bump()

    @staticmethod
    def _check_join_allowed(run: QuizRun) -> None:
        if run.in_room and not run.join_open():
            raise QuizRunError("JOIN_CLOSED", 403, "Подключение закрыто: квиз уже идёт")

    async def answer(self, run: QuizRun, login: str, question: int, option=None, *,
                     options: list | None = None, value: str | None = None) -> bool:
        """
        Record an answer: `option` (single choice), `options` (multiple choice)
        or `value` (number, text). Returns whether it is fully correct (not
        shown before reveal).
        """
        received = self.clock()
        async with self.lock:
            participant = run.participants.get(login.casefold())
            if participant is None:
                raise QuizRunError("NOT_JOINED", 409, "Сначала подключитесь к квизу")
            if run.state == QUESTION and run.deadline is not None and received > run.deadline + ANSWER_GRACE_SECONDS:
                self._expire_locked(run)
            given = {"option": option, "options": options, "value": value}
            # Every refused answer is logged with its reason - for disputes and
            # regrading (a number the server did not take, a tap after the deadline).
            if run.state == REVEAL and question == run.question_index:
                self._log_answer(run, participant, question, given, received, accepted=False, reason="TOO_LATE")
                raise QuizRunError("TOO_LATE", 410, "Время на ответ вышло")
            if run.state != QUESTION or question != run.question_index:
                self._log_answer(run, participant, question, given, received, accepted=False, reason="WRONG_QUESTION")
                raise QuizRunError("WRONG_QUESTION", 400, "Этот вопрос сейчас не задан")
            variant = run.student_variant(question, participant.entry.login)
            shown = run.option_order(participant.entry.login, question) if variant.show is not None else None
            try:
                stored = check_answer(variant, option=option, options=options, value=value, shown=shown)
            except AnswerError as e:
                self._log_answer(run, participant, question, given, received, accepted=False, reason=e.code)
                raise QuizRunError(e.code, 400, ANSWER_ERRORS[e.code]) from None
            if question in participant.answers:
                self._log_answer(run, participant, question, given, received, accepted=False,
                                 reason="ALREADY_ANSWERED")
                raise QuizRunError("ALREADY_ANSWERED", 409, "Ответ на этот вопрос уже принят")
            self._close_away(run, participant, received)
            if run.answer_closed(participant, question):
                self._log_answer(run, participant, question, given, received, accepted=False, reason="AWAY_CLOSED")
                run.bump()
                raise QuizRunError("AWAY_CLOSED", 403,
                                   "Ответ закрыт: во время вопроса вы уходили со страницы")
            participant.answers[question] = stored
            started = run.deadline - run.seconds_for(question)
            participant.answer_seconds[question] = max(0.0, received - started)
            share = variant.credit(stored)
            participant.credit[question] = share
            self._log_answer(run, participant, question, {_ANSWER_FIELD[variant.kind]: stored}, received,
                             accepted=True, correct=share >= 1, credit=share)
            run.bump()
            return share >= 1

    async def focus(self, run: QuizRun, login: str, away: bool) -> None:
        """
        The quiz page went to the background (`away`) or came back. Only an
        absence during an open, not yet answered question counts; it is closed
        by the return, the answer or the end of the question.
        """
        now = self.clock()
        async with self.lock:
            participant = run.participants.get(login.casefold())
            if participant is None:
                raise QuizRunError("NOT_JOINED", 409, "Сначала подключитесь к квизу")
            if not away:
                was_closed = run.answer_closed(participant, run.question_index)
                self._close_away(run, participant, now)
                if not was_closed and run.answer_closed(participant, run.question_index):
                    run.bump()
                return
            i = run.question_index
            if (run.state == QUESTION and participant.away_open is None and i not in participant.answers
                    and run.deadline is not None and now <= run.deadline + ANSWER_GRACE_SECONDS):
                participant.away_open = (i, now)

    def _close_away(self, run: QuizRun, participant: Participant, now: float) -> None:
        if participant.away_open is None:
            return
        i, since = participant.away_open
        participant.away_open = None
        end = now
        if run.question_index == i and run.deadline is not None:
            end = min(now, run.deadline + ANSWER_GRACE_SECONDS)
        seconds = round(max(0.0, end - since), 1)
        participant.away_count[i] = participant.away_count.get(i, 0) + 1
        participant.away_seconds[i] = participant.away_seconds.get(i, 0.0) + seconds
        run.log.write("away", login=participant.entry.login, question=i, seconds=seconds)

    def _close_all_away(self, run: QuizRun) -> None:
        now = self.clock()
        for participant in run.participants.values():
            self._close_away(run, participant, now)

    def _log_answer(self, run, participant, question, given, received, accepted, correct=None, credit=None,
                    reason=None):
        """
        One `answer` line. Refused ones (`accepted: false`, `reason` - the error
        code) are for people only: replay skips them. `question` comes from the
        request and may be any number for a refused answer; `current` is the
        question being asked then (-1 before the first, the last one after).
        """
        fields = {k: v for k, v in given.items() if v is not None}
        if credit is not None:
            fields["credit"] = credit
        if reason is not None:
            fields["reason"] = reason
            fields["state"] = run.state
            fields["current"] = run.question_index
        if isinstance(question, int) and 0 <= question < len(run.quiz.questions):
            fields["variant"] = run.variant(question, participant.entry.login).label
        run.log.write(
            "answer", login=participant.entry.login, question=question, **fields,
            received=received, accepted=accepted, correct=correct,
        )

    # -- recovery after a restart ---------------------------------------------

    async def recover(self, course_loader: Callable[[str], dict], max_age_seconds: float = 24 * 3600) -> list[QuizRun]:
        """
        Rebuild runs from their answer logs after a backend restart.

        Runs that had not ended continue where they were (a question whose
        deadline passed during the restart is revealed); a finished run whose
        scores were not written yet is written now; a run ended less than an
        hour ago comes back read-only, so students still see their score.
        Phones and the projector reconnect by themselves (EventSource).

        Args:
            course_loader: course_id -> course_info (blocking, run in a thread)
        """
        if not self.log_dir:
            return []
        root = os.path.join(self.log_dir, "quiz")
        if not os.path.isdir(root):
            return []
        now = self.clock()
        recovered = []
        for course_dir in sorted(os.listdir(root)):
            directory = os.path.join(root, course_dir)
            if not os.path.isdir(directory):
                continue
            for filename in sorted(os.listdir(directory)):
                path = os.path.join(directory, filename)
                if not filename.endswith(".jsonl") or now - os.path.getmtime(path) > max_age_seconds:
                    continue
                try:
                    run = await self._recover_one(path, course_loader, now)
                except Exception:
                    logger.exception(f"Quiz recovery: {path} could not be replayed")
                    continue
                if run is not None:
                    recovered.append(run)
        return recovered

    async def _recover_one(self, path: str, course_loader, now: float) -> QuizRun | None:
        events = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    events.append(json.loads(line))
                except ValueError:
                    logger.warning(f"Quiz recovery: unreadable line in {path} skipped")
        if not events or events[0].get("event") != "open" or "quiz_text" not in events[0]:
            return None
        opened = events[0]
        if opened["run_id"] in self.runs:
            return None

        ended_at = next((e["ts"] for e in events if e["event"] in ("finish", "cancel")), None)
        written = any(e["event"] == "write" for e in events)
        if ended_at is not None and written and now - ended_at > FINISHED_CODE_TTL_SECONDS:
            return None  # long over and nothing left to do

        try:
            parse_quiz(opened["quiz_text"])
        except QuizFormatError as e:
            logger.error(f"Quiz recovery: {path}: the quiz no longer parses: {e}")
            return None

        course_info = {}
        try:
            course_info = await asyncio.to_thread(course_loader, opened["course_id"])
        except Exception as e:
            logger.warning(f"Quiz recovery: course {opened['course_id']} not loaded ({e}); scores cannot be written")

        async with self.lock:
            if self.active_for_course(opened["course_id"]) and ended_at is None:
                logger.warning(f"Quiz recovery: course {opened['course_id']} already has a run, {path} skipped")
                return None
            run = replay_events(events, RunLog(self.log_dir, opened["course_id"], opened["run_id"], self.clock))

            self.runs[run.run_id] = run
            self.by_code[run.code] = run.run_id
            self._course_info[run.run_id] = course_info
            run.log.write("recover", state=run.state, question=run.question_index,
                          participants=len(run.participants))
            logger.warning(
                f"Quiz run {run.run_id} ({run.course_id}/{run.quiz_id}) recovered after restart: "
                f"{run.state}, question {run.question_index + 1}, {len(run.participants)} participants"
            )

            if run.state == QUESTION:
                if self.clock() > run.deadline + ANSWER_GRACE_SECONDS:
                    self._expire_locked(run)
                else:
                    i = run.question_index
                    run.reveal_task = asyncio.get_running_loop().create_task(
                        self._reveal_later(run, i, run.deadline + ANSWER_GRACE_SECONDS - self.clock())
                    )
            if run.state == REVEAL:
                self._schedule_advance(run)   # overdue - advances right away
            if run.state == FINISHED and not written and course_info:
                self._start_write(run)
            run.bump()
            return run

    # -- SSE -----------------------------------------------------------------

    async def snapshots(self, run: QuizRun, make: Callable[[float], dict], ping_seconds: float = 15.0):
        """
        Yield the current snapshot at once, then one per change; `None` as a
        keep-alive when nothing was sent to this viewer for `ping_seconds`.
        Ends after the run has ended (for the projector: after the write report is in).

        The keep-alive counts from the last thing sent, not from the last change:
        while others answer, the run changes all the time but this viewer's
        snapshot does not, and a phone that hears nothing cannot tell a quiet
        stream from a dead connection (it reconnects after a silence).
        """
        last = None
        last_content = None
        sent_at = time.monotonic()
        while True:
            # A deadline nobody acted on yet still flips the state for the viewer.
            if run.state == QUESTION and run.deadline is not None and self.clock() > run.deadline + ANSWER_GRACE_SECONDS:
                await self.reveal_if_due(run)
            waiter = run.changed
            if run.version != last:
                last = run.version
                snapshot = make(self.clock())
                # Another student's answer changes the version but not this
                # student's view: 200 phones x 200 answers would otherwise be
                # 40 000 identical events. `remaining_ms` alone does not count.
                content = {k: v for k, v in snapshot.items() if k not in ("version", "remaining_ms", "next_in_ms")}
                if content != last_content:
                    last_content = content
                    sent_at = time.monotonic()
                    yield snapshot
                if run.state == CANCELLED or (run.state == FINISHED and not run.writing):
                    return
            wait = ping_seconds - (time.monotonic() - sent_at)
            if wait > 0:
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=wait)
                    continue
                except asyncio.TimeoutError:
                    pass
            sent_at = time.monotonic()
            yield None


def _merge_reports(old: dict | None, new: dict) -> dict:
    merged = {group: dict(data) for group, data in (old or {}).items()}
    for group, data in new.items():
        before = merged.get(group, {"written": [], "skipped": [], "missing_column": False, "error": None})
        merged[group] = {
            "written": list(before.get("written", [])) + list(data.get("written", [])),
            "skipped": list(before.get("skipped", [])) + list(data.get("skipped", [])),
            "missing_column": data.get("missing_column", False),
            "error": data.get("error"),
            "comments": before.get("comments", 0) + data.get("comments", 0),
            "comment_error": data.get("comment_error"),
        }
    return merged
