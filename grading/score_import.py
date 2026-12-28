"""
Scores from a file into the course spreadsheet (docs/SCORE_IMPORT_PLAN.md).

A teacher uploads an xlsx/csv (or pastes text): the first column is a full
name or a GitHub login, the second one a value, an optional third one a
comment added to the written cell. Every row is matched to
exactly one student on the group sheets and written into the chosen column,
only into an empty cell. Preview and writing run the same matching; writing
re-reads the sheets, so a cell filled in between is never overwritten.

Nothing here talks to HTTP: `main.py` passes the spreadsheet in.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from gspread.utils import ValueInputOption, a1_to_rowcol, rowcol_to_a1

from grading.bulk import normalize_full_name
from grading.quiz_runs import parse_date_label, quiz_column
from grading.score import format_score
from grading.sheets_client import MAX_COMMENT_LENGTH, cell_from_grid, insert_comments

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 1_000_000
MAX_ROWS = 2000
MAX_KEY_LENGTH = 200
MAX_TEXT_LENGTH = 100
FIRST_DATA_ROW = 3
DEADLINE_ROW = 1
GITHUB_HEADER = "GitHub"

KEY_NAME = "name"
KEY_GITHUB = "github"
KEYS = (KEY_NAME, KEY_GITHUB)

# Statuses of one file row (§6 of the plan)
OK = "ok"
NOT_FOUND = "not_found"
AMBIGUOUS = "ambiguous"
DUPLICATE = "duplicate"
OCCUPIED = "occupied"
NO_COLUMN = "no_column"
INVALID = "invalid"
WRITE_ERROR = "error"
STATUSES = (OK, NOT_FOUND, AMBIGUOUS, DUPLICATE, OCCUPIED, NO_COLUMN, INVALID, WRITE_ERROR)

_INVISIBLE_RE = re.compile("[​‌‍⁠﻿]")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_NUMBER_RE = re.compile(r"^[+-]?(?:0|[1-9]\d*)(?:[.,]\d+)?$")  # "01.02" is not a number
# USER_ENTERED would turn these into a formula
_FORMULA_PREFIXES = ("=", "+", "@")


class ScoreImportError(Exception):
    """The whole request is refused. `code` is stable - the frontend translates it."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Input (§3)
# ---------------------------------------------------------------------------


def _decimal_text(number: Decimal) -> str:
    """`10.50` -> `10.5`, `100` -> `100` (never `1E+2`)."""
    if number == number.to_integral_value():
        return str(int(number))
    return format(number.normalize(), "f")


def parse_value(raw) -> tuple[str, bool, str | None]:
    """
    One value cell -> (value, is_number, error).

    Empty -> "1" (attendance mark). A number is kept with a dot (`10.5`); it is
    formatted with the spreadsheet's separator only when written.

    Examples:
        >>> parse_value(None)
        ('1', True, None)
        >>> parse_value(" 10,50 ")
        ('10.5', True, None)
        >>> parse_value(3.0)
        ('3', True, None)
        >>> parse_value("зачёт")
        ('зачёт', False, None)
        >>> parse_value("=1+1")[2]
        'formula'
    """
    if raw is None:
        return "1", True, None
    if isinstance(raw, bool):
        raw = str(raw)
    if isinstance(raw, (int, float)):
        try:
            return _decimal_text(Decimal(repr(raw))), True, None
        except InvalidOperation:
            return str(raw), False, "invalid"
    if isinstance(raw, datetime):
        raw = raw.strftime("%d.%m.%Y") if raw.time() == datetime.min.time() else raw.strftime("%d.%m.%Y %H:%M")
    elif isinstance(raw, date):
        raw = raw.strftime("%d.%m.%Y")
    text = _INVISIBLE_RE.sub("", str(raw)).strip()
    if not text:
        return "1", True, None
    if _NUMBER_RE.match(text):
        return _decimal_text(Decimal(text.replace(",", ".").lstrip("+"))), True, None
    if text.startswith(_FORMULA_PREFIXES):
        return text, False, "formula"
    if len(text) > MAX_TEXT_LENGTH:
        return text[:MAX_TEXT_LENGTH], False, "too_long"
    return text, False, None


def parse_comment(raw) -> tuple[str | None, str | None]:
    r"""
    The comment cell -> (text or None, error). Line breaks are kept.

    Examples:
        >>> parse_comment(None)
        (None, None)
        >>> parse_comment("  Исходная оценка: 15\r\nИтог: 3,75 ")
        ('Исходная оценка: 15\nИтог: 3,75', None)
        >>> parse_comment("я" * 2001)[1]
        'comment_too_long'
    """
    if raw is None:
        return None, None
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    text = _INVISIBLE_RE.sub("", str(raw)).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return None, None
    if len(text) > MAX_COMMENT_LENGTH:
        return text[:MAX_COMMENT_LENGTH], "comment_too_long"
    return text, None


def rows_from_pairs(pairs) -> list[dict]:
    """
    (line, key, raw value[, comment]) -> file rows. Rows with an empty key are dropped.

    Used both for a parsed file and for the rows `apply` receives back from the
    frontend - the request body is not trusted, so everything is re-checked.
    """
    rows = []
    for line, key, raw, *rest in pairs:
        key = _INVISIBLE_RE.sub("", "" if key is None else str(key)).strip()
        if not key:
            continue
        value, number, error = parse_value(raw)
        if error is None and len(key) > MAX_KEY_LENGTH:
            key, error = key[:MAX_KEY_LENGTH], "too_long"
        comment, comment_error = parse_comment(rest[0] if rest else None)
        rows.append({"line": int(line), "key": key, "value": value, "number": number,
                     "error": error or comment_error, "comment": comment})
        if len(rows) > MAX_ROWS:
            raise ScoreImportError("TOO_MANY_ROWS", f"В файле больше {MAX_ROWS} строк")
    if not rows:
        raise ScoreImportError("EMPTY_FILE", "В файле нет ни одной строки с ФИО или логином")
    return rows


def _xlsx_pairs(data: bytes):
    from openpyxl import load_workbook

    # Values as last computed, and the cells themselves: a formula the file
    # has no computed value for must not read as an empty cell, i.e. "1".
    try:
        values = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        formulas = load_workbook(io.BytesIO(data), read_only=True)
    except Exception as e:  # not a zip, not a workbook
        raise ScoreImportError("UNSUPPORTED_FILE", "Файл не читается как xlsx") from e
    try:
        rows = zip(
            values.worksheets[0].iter_rows(max_col=3, values_only=True),
            formulas.worksheets[0].iter_rows(max_col=3, values_only=True),
        )
        for line, (row, source) in enumerate(rows, start=1):
            if line > MAX_ROWS * 5:  # a sheet of blank formatted rows
                break
            cells = list(row) + [None] * 3
            source = list(source) + [None] * 3
            for i in (0, 1, 2):
                if cells[i] is None and isinstance(source[i], str) and source[i].startswith("="):
                    cells[i] = source[i]
            yield line, cells[0], cells[1], cells[2]
    finally:
        values.close()
        formulas.close()


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1251")


def _text_pairs(text: str):
    lines = text.splitlines()
    sample = "\n".join(lines[:50])
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=";,\t").delimiter
    except csv.Error:
        first = lines[0] if lines else ""
        delimiter = next((d for d in ("\t", ";", ",") if d in first), "\t")
    # A quoted cell may hold line breaks (a multi-line comment): read the text,
    # not the split lines, and number a row by the line it starts on.
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    start = 1
    for cells in reader:
        line, start = start, reader.line_num + 1
        cells = cells + [None] * 3
        yield line, cells[0], cells[1], cells[2]


def parse_upload(filename: str, data: bytes) -> list[dict]:
    """An uploaded `.xlsx`/`.csv`/`.txt` -> file rows."""
    if len(data) > MAX_FILE_BYTES:
        raise ScoreImportError("FILE_TOO_LARGE", "Файл больше 1 МБ")
    name = (filename or "").lower()
    if name.endswith(".xlsx"):
        return rows_from_pairs(_xlsx_pairs(data))
    if name.endswith((".csv", ".txt")):
        return rows_from_pairs(_text_pairs(_decode_text(data)))
    raise ScoreImportError("UNSUPPORTED_FILE", "Поддерживаются файлы .xlsx и .csv")


def parse_text(text: str) -> list[dict]:
    """Text pasted on the page (a copy from Excel or Moodle is tab-separated)."""
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        raise ScoreImportError("FILE_TOO_LARGE", "Текст больше 1 МБ")
    return rows_from_pairs(_text_pairs(text))


def normalize_login(key: str) -> str:
    return key.strip().lstrip("@").casefold()


def detect_key(rows: list[dict]) -> str:
    """`github` when every key looks like a GitHub login, otherwise `name` (§4.4)."""
    keys = [row["key"].lstrip("@") for row in rows]
    if keys and all(_LOGIN_RE.match(key) for key in keys):
        return KEY_GITHUB
    return KEY_NAME


def normalize_name(name: str) -> str:
    return normalize_full_name(name or "")


# ---------------------------------------------------------------------------
# Sheets and the column (§5)
# ---------------------------------------------------------------------------


@dataclass
class Sheet:
    title: str
    values: list[list[str]]
    worksheet: object = None


def read_sheets(spreadsheet, info_sheet: str | None) -> list[Sheet]:
    """Every group sheet, one `get_all_values` each."""
    return [
        Sheet(ws.title, ws.get_all_values(), ws)
        for ws in spreadsheet.worksheets()
        if ws.title != info_sheet
    ]


def find_column(values: list[list[str]], column: str) -> int | None:
    """
    1-based column of `column` - the same rule as a quiz (`quiz_column`):
    the second row first (dates by value), then the first row - exact text,
    and never for a date-like name: the first row holds lab deadlines.
    """
    return quiz_column(values, column)


def list_columns(sheets: list[Sheet]) -> list[dict]:
    """Choices for the column: second-row headers and non-date first-row ones."""
    names: list[str] = []
    seen = set()
    for sheet in sheets:
        candidates = []
        if len(sheet.values) >= 2:
            candidates += sheet.values[1]
        if sheet.values:
            candidates += [v for v in sheet.values[0] if parse_date_label((v or "").strip()) is None]
        for value in candidates:
            value = (value or "").strip()
            if value and value != GITHUB_HEADER and value not in seen:
                seen.add(value)
                names.append(value)
    return [
        {"name": name, "sheets": sum(1 for s in sheets if find_column(s.values, name) is not None)}
        for name in names
    ]


# ---------------------------------------------------------------------------
# Matching (§4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Student:
    sheet: str
    row: int
    name: str
    login: str


def _students(sheets: list[Sheet], name_column: int) -> tuple[list[Student], list[str]]:
    """Every student row; sheets without a `GitHub` header are reported."""
    students = []
    without_github = []
    for sheet in sheets:
        header = [(v or "").strip() for v in sheet.values[0]] if sheet.values else []
        github_col = header.index(GITHUB_HEADER) + 1 if GITHUB_HEADER in header else None
        if github_col is None:
            without_github.append(sheet.title)
        for row in range(FIRST_DATA_ROW, len(sheet.values) + 1):
            name = cell_from_grid(sheet.values, row, name_column + 1).strip()
            login = cell_from_grid(sheet.values, row, github_col).strip() if github_col else ""
            if name or login:
                students.append(Student(sheet.title, row, name, login))
    return students, without_github


def _match(row: dict, key: str, partial: bool, by_name: dict, by_login: dict, students) -> list[Student]:
    if key == KEY_GITHUB:
        return by_login.get(normalize_login(row["key"]), [])
    target = normalize_name(row["key"])
    exact = by_name.get(target, [])
    if exact or not partial:
        return exact
    words = target.split()
    return [
        s for s in students
        if s.name and normalize_name(s.name).split()[:len(words)] == words
    ]


def plan_import(rows: list[dict], sheets: list[Sheet], name_column: int, column: str, key: str,
                partial: bool, separator: str) -> dict:
    """
    Status of every file row against the sheets as they are now.

    Returns:
        {"results": [...], "summary": {status: count}, "sheets_without_column": [...],
         "sheets_without_github": [...]}
    """
    if key not in KEYS:
        raise ScoreImportError("BAD_KEY", "Неизвестный ключ сопоставления")
    columns = {sheet.title: find_column(sheet.values, column) for sheet in sheets}
    if not column or not any(columns.values()):
        raise ScoreImportError("COLUMN_NOT_FOUND", f"Столбец «{column}» не найден ни на одном листе")
    by_title = {sheet.title: sheet for sheet in sheets}

    students, without_github = _students(sheets, name_column)
    by_name: dict[str, list[Student]] = {}
    by_login: dict[str, list[Student]] = {}
    for s in students:
        if s.name:
            by_name.setdefault(normalize_name(s.name), []).append(s)
        if s.login:
            by_login.setdefault(normalize_login(s.login), []).append(s)

    normalize = normalize_login if key == KEY_GITHUB else normalize_name
    counts: dict[str, int] = {}
    for row in rows:
        counts[normalize(row["key"])] = counts.get(normalize(row["key"]), 0) + 1

    results = []
    for row in rows:
        result = {"line": row["line"], "key": row["key"], "value": row["value"],
                  "display": format_score(row["value"], separator) if row["number"] else row["value"],
                  "comment": row.get("comment")}
        results.append(result)
        if row["error"]:
            result.update(status=INVALID, error=row["error"])
            continue
        if counts[normalize(row["key"])] > 1:
            result["status"] = DUPLICATE
            continue
        found = _match(row, key, partial, by_name, by_login, students)
        if not found:
            result["status"] = NOT_FOUND
            continue
        if len(found) > 1:
            result.update(status=AMBIGUOUS, sheets=sorted({s.sheet for s in found}))
            continue
        student = found[0]
        result.update(sheet=student.sheet, row=student.row, name=student.name, login=student.login)
        col = columns[student.sheet]
        if col is None:
            result["status"] = NO_COLUMN
            continue
        result["cell"] = rowcol_to_a1(student.row, col)
        current = cell_from_grid(by_title[student.sheet].values, student.row, col).strip()
        if current:
            result.update(status=OCCUPIED, current=current)
            continue
        result["status"] = OK

    # Two file rows reaching one cell (partial match) - neither is written
    targets: dict[tuple, list[dict]] = {}
    for result in results:
        if result.get("status") == OK:
            targets.setdefault((result["sheet"], result["row"]), []).append(result)
    for same in targets.values():
        if len(same) > 1:
            for result in same:
                result["status"] = DUPLICATE

    return {
        "results": results,
        "summary": _summary(results),
        "sheets_without_column": [title for title, col in columns.items() if col is None],
        "sheets_without_github": without_github if key == KEY_GITHUB else [],
    }


def _summary(results: list[dict]) -> dict:
    summary = {status: 0 for status in STATUSES}
    for result in results:
        summary[result["status"]] += 1
    return summary


# ---------------------------------------------------------------------------
# Writing (§6) and the journal (§7)
# ---------------------------------------------------------------------------


def write_plan(plan: dict, sheets: list[Sheet], rows: list[dict]) -> dict:
    """
    Write the `ok` rows of a fresh plan: one `batch_update` per sheet. A failed
    sheet marks its rows `error` and does not stop the others. Then the
    comments of the written rows, one more request per sheet; a failed comment
    never fails the score.

    Returns:
        sheet title -> {"written": n, "error": str | None, "comments": n,
                        "comment_error": str | None}
    """
    by_line = {row["line"]: row for row in rows}
    by_title = {sheet.title: sheet for sheet in sheets}
    pending: dict[str, list[dict]] = {}
    for result in plan["results"]:
        if result["status"] == OK:
            pending.setdefault(result["sheet"], []).append(result)

    report = {}
    for title, results in pending.items():
        data = []
        for result in results:
            row = by_line[result["line"]]
            # A leading apostrophe keeps text as text: "01.02" stays a string
            value = result["display"] if row["number"] else "'" + row["value"]
            data.append({"range": result["cell"], "values": [[value]]})
        try:
            by_title[title].worksheet.batch_update(
                data, raw=False, value_input_option=ValueInputOption.user_entered
            )
            report[title] = {"written": len(data), "error": None, "comments": 0, "comment_error": None}
        except Exception as e:  # one broken sheet must not lose the others
            logger.exception(f"Score import: writing to sheet '{title}' failed")
            report[title] = {"written": 0, "error": str(e), "comments": 0, "comment_error": None}
            for result in results:
                result["status"] = WRITE_ERROR
            continue
        notes = [(*a1_to_rowcol(r["cell"]), r["comment"]) for r in results if r.get("comment")]
        if notes:
            worksheet = by_title[title].worksheet
            try:
                insert_comments(worksheet.spreadsheet, worksheet.id, notes)
                report[title]["comments"] = len(notes)
            except Exception as e:
                logger.warning(f"Score import: comments on sheet '{title}' not saved: {e}")
                report[title]["comment_error"] = str(e)
    plan["summary"] = _summary(plan["results"])
    return report


def append_journal(log_dir: str | None, course_id: str, entry: dict) -> None:
    """`{LOG_DIR}/score-import/{course_id}.jsonl` - one line per write."""
    if not log_dir:
        return
    path = os.path.join(log_dir, "score-import", f"{course_id}.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        logger.exception(f"Score import: journal {path} is not writable")
