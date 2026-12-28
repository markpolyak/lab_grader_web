"""Scores from a file into the course spreadsheet (docs/SCORE_IMPORT_PLAN.md)."""
import io
import json

import pytest
import yaml
from fastapi.testclient import TestClient
from openpyxl import Workbook

import main as main_module
from grading.admin_access import AdminIdentity
from grading.course_store import LocalCourseStore
from grading.score_import import (
    KEY_GITHUB,
    KEY_NAME,
    ScoreImportError,
    Sheet,
    detect_key,
    find_column,
    list_columns,
    parse_text,
    parse_upload,
    parse_value,
    plan_import,
    rows_from_pairs,
    write_plan,
)
from main import app


# ---------------------------------------------------------------------------
# Fakes: row 1 - deadlines and GitHub, row 2 - headers, column B - names
# ---------------------------------------------------------------------------


class FakeWorksheet:
    def __init__(self, title, values, fail=False, spreadsheet=None):
        self.title = title
        self.values = values
        self.updates = []
        self.fail = fail
        self.id = abs(hash(title)) % 1000
        self.spreadsheet = spreadsheet or FakeSpreadsheet()

    def get_all_values(self):
        return self.values

    def batch_update(self, data, **kwargs):
        if self.fail:
            raise RuntimeError("quota")
        self.updates.append((data, kwargs))
        for item in data:
            from gspread.utils import a1_to_rowcol
            row, col = a1_to_rowcol(item["range"])
            while len(self.values) < row:
                self.values.append([])
            line = self.values[row - 1]
            while len(line) < col:
                line.append("")
            line[col - 1] = item["values"][0][0]


class FakeSpreadsheet:
    def __init__(self, *sheets, locale="ru_RU", comment_state="ALL_SAVED"):
        self.sheets = list(sheets)
        self.locale = locale
        self.requests = []
        self.comment_state = comment_state
        for sheet in self.sheets:
            sheet.spreadsheet = self

    def batch_update(self, body):
        if isinstance(self.comment_state, Exception):
            raise self.comment_state
        self.requests.append(body)
        return {"commentUpdateState": self.comment_state}

    def worksheets(self):
        return self.sheets

    def fetch_sheet_metadata(self):
        return {"properties": {"locale": self.locale}}


def group(title, students, headers=("ЛР1", "К5"), first_row=None, fail=False):
    """students: (name, login, *cells under `headers`)"""
    row1 = first_row or ["", "", "GitHub", "01.10.2026", ""]
    row2 = ["№", "ФИО", "", *headers]
    rows = [[str(i + 1), name, login, *cells] for i, (name, login, *cells) in enumerate(students)]
    return FakeWorksheet(title, [list(row1), row2] + [list(r) for r in rows], fail=fail)


def sheets_of(*worksheets):
    return [Sheet(ws.title, ws.get_all_values(), ws) for ws in worksheets]


def plan(rows, worksheets, column="К5", key=KEY_NAME, partial=False, separator=","):
    return plan_import(rows_from_pairs(rows), sheets_of(*worksheets), 1, column, key, partial, separator)


def statuses(result):
    return [r["status"] for r in result["results"]]


# ---------------------------------------------------------------------------
# Input (§3)
# ---------------------------------------------------------------------------


class TestValues:
    @pytest.mark.parametrize("raw,expected", [
        (None, ("1", True, None)),
        ("", ("1", True, None)),
        ("  ", ("1", True, None)),
        (5, ("5", True, None)),
        (2.0, ("2", True, None)),
        (0.1, ("0.1", True, None)),
        ("10,50", ("10.5", True, None)),
        ("+3", ("3", True, None)),
        ("-1.5", ("-1.5", True, None)),
        ("100", ("100", True, None)),
        ("зачёт", ("зачёт", False, None)),
        ("1e5", ("1e5", False, None)),
        ("=HYPERLINK(1)", ("=HYPERLINK(1)", False, "formula")),
        ("+A1", ("+A1", False, "formula")),
        ("@x", ("@x", False, "formula")),
    ])
    def test_parse_value(self, raw, expected):
        assert parse_value(raw) == expected

    def test_too_long_text(self):
        assert parse_value("я" * 101)[2] == "too_long"


class TestFiles:
    def test_csv_semicolon_cp1251(self):
        data = "Иванов Иван;5\nПетров Пётр;\n\n;7\n".encode("cp1251")
        rows = parse_upload("list.CSV", data)
        assert [(r["line"], r["key"], r["value"]) for r in rows] == [
            (1, "Иванов Иван", "5"), (2, "Петров Пётр", "1")]

    def test_csv_comma_utf8_bom(self):
        rows = parse_upload("a.csv", "﻿Иванов Иван,\"10,5\"\nПетров,2\n".encode("utf-8"))
        assert [(r["key"], r["value"]) for r in rows] == [("Иванов Иван", "10.5"), ("Петров", "2")]

    def test_single_column_means_one(self):
        rows = parse_upload("a.txt", "Иванов Иван\nПетров Пётр\n".encode())
        assert [(r["key"], r["value"]) for r in rows] == [("Иванов Иван", "1"), ("Петров Пётр", "1")]

    def test_pasted_tab_separated_with_invisible_chars(self):
        rows = parse_text("Иванов​ Иван\t7\nПетров\t8,5")
        assert [(r["key"], r["value"]) for r in rows] == [("Иванов Иван", "7"), ("Петров", "8.5")]

    def test_xlsx(self):
        wb = Workbook()
        ws = wb.active
        ws.append(["Иванов Иван", 4.5])
        ws.append(["Петров Пётр", None])
        ws.append([None, 3])
        ws.append(["Сидоров", "=1+1"])
        buffer = io.BytesIO()
        wb.save(buffer)
        rows = parse_upload("scores.xlsx", buffer.getvalue())
        assert [(r["line"], r["key"], r["value"], r["error"]) for r in rows] == [
            (1, "Иванов Иван", "4.5", None), (2, "Петров Пётр", "1", None), (4, "Сидоров", "=1+1", "formula")]

    def test_broken_xlsx(self):
        with pytest.raises(ScoreImportError) as e:
            parse_upload("a.xlsx", b"not a zip")
        assert e.value.code == "UNSUPPORTED_FILE"

    @pytest.mark.parametrize("name,data,code", [
        ("a.xls", b"x", "UNSUPPORTED_FILE"),
        ("a.csv", b"x" * 1_000_001, "FILE_TOO_LARGE"),
        ("a.csv", b"\n;5\n", "EMPTY_FILE"),
        ("a.csv", "".join(f"Студент {i};1\n" for i in range(2001)).encode(), "TOO_MANY_ROWS"),
    ])
    def test_refused(self, name, data, code):
        with pytest.raises(ScoreImportError) as e:
            parse_upload(name, data)
        assert e.value.code == code


class TestDetectKey:
    def test_logins(self):
        assert detect_key(rows_from_pairs([(1, "alice", 1), (2, "@Bob-2", 1)])) == KEY_GITHUB

    def test_names(self):
        assert detect_key(rows_from_pairs([(1, "Иванов Иван", 1)])) == KEY_NAME

    def test_mixed_is_names(self):
        assert detect_key(rows_from_pairs([(1, "alice", 1), (2, "Иванов Иван", 1)])) == KEY_NAME


# ---------------------------------------------------------------------------
# Column (§5)
# ---------------------------------------------------------------------------


class TestColumn:
    def test_second_row_then_first(self):
        values = [["", "Доклад", "03.11"], ["ФИО", "ЛР1", "К5"]]
        assert find_column(values, "К5") == 3
        assert find_column(values, "Доклад") == 2

    def test_date_is_never_taken_from_first_row(self):
        values = [["", "03.11.2026"], ["ФИО", "ЛР1"]]
        assert find_column(values, "03.11") is None

    def test_date_matches_second_row_by_value(self):
        values = [["", ""], ["ФИО", "03.11.2026"]]
        assert find_column(values, "03.11") == 2

    def test_second_row_wins(self):
        values = [["К5", ""], ["ФИО", "К5"]]
        assert find_column(values, "К5") == 2

    def test_list_columns(self):
        a = group("4431", [], first_row=["", "", "GitHub", "01.10.2026", "", "Доклад"])
        b = group("4432", [], headers=("К5",))
        assert list_columns(sheets_of(a, b)) == [
            {"name": "№", "sheets": 2}, {"name": "ФИО", "sheets": 2},
            {"name": "ЛР1", "sheets": 1}, {"name": "К5", "sheets": 2}, {"name": "Доклад", "sheets": 1}]

    def test_order_differs_between_sheets(self):
        a = group("4431", [("Иванов Иван", "", "", "")], headers=("ЛР1", "К5"))
        b = group("4432", [("Петров Пётр", "", "")], headers=("К5",))
        result = plan([(1, "Иванов Иван", 1), (2, "Петров Пётр", 2)], [a, b])
        assert [r["cell"] for r in result["results"]] == ["E3", "D3"]


# ---------------------------------------------------------------------------
# Matching (§4)
# ---------------------------------------------------------------------------


class TestMatching:
    def test_normalized_exact(self):
        a = group("4431", [("Алёшин  Алексей", "", "", "")])
        result = plan([(1, "алешин алексей​", "10,5")], [a])
        r = result["results"][0]
        assert (r["status"], r["sheet"], r["cell"], r["name"], r["display"]) == (
            "ok", "4431", "E3", "Алёшин  Алексей", "10,5")

    @pytest.mark.parametrize("in_file", [
        "Зайков Фëдор Константинович",          # Latin ë (U+00EB)
        "Зайков Фе\u0308дор Константинович",    # е + combining diaeresis
        "Зaйкoв Федоp Kонстантинович",          # Latin a, o, p, K
        "Зайков\u00a0Фёдор Конс\u00adтантинович",
    ])
    def test_lookalike_letters(self, in_file):
        a = group("4431", [("Зайков Фёдор Константинович", "", "", "")])
        assert statuses(plan([(1, in_file, 1)], [a])) == ["ok"]

    def test_latin_name_is_not_cyrillized(self):
        a = group("4431", [("Smith John", "", "", ""), ("Смитн Јонн", "", "", "")])
        result = plan([(1, "smith john", 1)], [a])
        assert statuses(result) == ["ok"] and result["results"][0]["row"] == 3

    def test_not_found_and_ambiguous(self):
        a = group("4431", [("Иванов Иван", "", "", "")])
        b = group("4432", [("Иванов Иван", "", "", ""), ("Петров Пётр", "", "", ""), ("Петров Пётр", "", "", "")])
        result = plan([(1, "Иванов Иван", 1), (2, "Петров Пётр", 1), (3, "Сидоров", 1)], [a, b])
        assert statuses(result) == ["ambiguous", "ambiguous", "not_found"]
        assert result["results"][0]["sheets"] == ["4431", "4432"]

    def test_partial_by_whole_words(self):
        a = group("4431", [("Иванов Иван Иванович", "", "", ""), ("Ивановский Пётр", "", "", "")])
        assert statuses(plan([(1, "Иванов Иван", 1)], [a], partial=True)) == ["ok"]
        assert statuses(plan([(1, "Иванов", 1)], [a], partial=True)) == ["ok"]
        assert statuses(plan([(1, "Иван", 1)], [a], partial=True)) == ["not_found"]
        assert statuses(plan([(1, "Иванов Иван", 1)], [a])) == ["not_found"]

    def test_exact_wins_over_partial(self):
        a = group("4431", [("Иванов Иван", "", "", ""), ("Иванов Иван Петрович", "", "", "")])
        result = plan([(1, "Иванов Иван", 1)], [a], partial=True)
        assert statuses(result) == ["ok"] and result["results"][0]["row"] == 3

    def test_duplicate_in_file(self):
        a = group("4431", [("Иванов Иван", "", "", "")])
        assert statuses(plan([(1, "Иванов Иван", 1), (2, "иванов  иван", 2)], [a])) == ["duplicate", "duplicate"]

    def test_two_rows_reaching_one_cell(self):
        a = group("4431", [("Иванов Иван Иванович", "", "", "")])
        result = plan([(1, "Иванов", 1), (2, "Иванов Иван", 2)], [a], partial=True)
        assert statuses(result) == ["duplicate", "duplicate"]

    def test_occupied_no_column_invalid(self):
        a = group("4431", [("Иванов Иван", "", "", "v")])
        b = group("4432", [("Петров Пётр", "", "")], headers=("ЛР1",))
        result = plan([(1, "Иванов Иван", 1), (2, "Петров Пётр", 1), (3, "Сидоров", "=1")], [a, b])
        assert statuses(result) == ["occupied", "no_column", "invalid"]
        assert result["results"][0]["current"] == "v"
        assert result["sheets_without_column"] == ["4432"]

    def test_column_missing_everywhere(self):
        with pytest.raises(ScoreImportError) as e:
            plan([(1, "Иванов", 1)], [group("4431", [])], column="К9")
        assert e.value.code == "COLUMN_NOT_FOUND"

    def test_github_logins(self):
        a = group("4431", [("Иванов Иван", "Alice", "", "")])
        b = group("4432", [("Петров Пётр", "bob", "", ""), ("Дубль", "BOB", "", "")])
        c = FakeWorksheet("4433", [["", "", "", ""], ["№", "ФИО", "", "К5"], ["1", "Сидоров", "", ""]])
        result = plan([(1, "@alice", 1), (2, "bob", 1), (3, "carol", 1)], [a, b, c], key=KEY_GITHUB)
        assert statuses(result) == ["ok", "ambiguous", "not_found"]
        assert result["results"][0]["name"] == "Иванов Иван" and result["results"][0]["login"] == "Alice"
        assert result["sheets_without_github"] == ["4433"]

    def test_github_ignores_partial(self):
        a = group("4431", [("Иванов Иван", "alice-long", "", "")])
        assert statuses(plan([(1, "alice", 1)], [a], key=KEY_GITHUB, partial=True)) == ["not_found"]


# ---------------------------------------------------------------------------
# Writing (§6)
# ---------------------------------------------------------------------------


class TestWrite:
    def test_one_batch_per_sheet_text_kept_as_text(self):
        a = group("4431", [("Иванов Иван", "", "", ""), ("Петров Пётр", "", "", "")])
        b = group("4432", [("Сидоров", "", "", "")], fail=True)
        rows = rows_from_pairs([(1, "Иванов Иван", "7,5"), (2, "Петров Пётр", "01.02"), (3, "Сидоров", 1)])
        sheets = sheets_of(a, b)
        result = plan_import(rows, sheets, 1, "К5", KEY_NAME, False, ",")
        report = write_plan(result, sheets, rows)
        assert report == {"4431": {"written": 2, "error": None, "comments": 0, "comment_error": None},
                          "4432": {"written": 0, "error": "quota", "comments": 0, "comment_error": None}}
        [(data, kwargs)] = a.updates
        assert data == [{"range": "E3", "values": [["7,5"]]}, {"range": "E4", "values": [["'01.02"]]}]
        assert kwargs["raw"] is False
        assert statuses(result) == ["ok", "ok", "error"]
        assert result["summary"]["ok"] == 2 and result["summary"]["error"] == 1


class TestComments:
    def test_third_column_csv_with_line_breaks(self):
        rows = parse_upload("a.csv", 'a;1;"Исходная оценка: 15\nИтог: 3,75"\nb;2;\nc;3;одна строка\n'.encode())
        assert [(r["line"], r["key"], r["comment"]) for r in rows] == [
            (1, "a", "Исходная оценка: 15\nИтог: 3,75"), (3, "b", None), (4, "c", "одна строка")]

    def test_semicolons_and_commas_inside_a_quoted_comment(self):
        rows = parse_upload("a.csv", 'kindaway;5,13;"списано 3 (В7, В8); штраф −2,25"\nb;1;x\n'.encode())
        assert rows[0]["value"] == "5.13" and rows[0]["comment"] == "списано 3 (В7, В8); штраф −2,25"

    def test_third_column_xlsx(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["Иванов Иван", 3.75, "Исходная оценка: 15\nИтог: 3,75"])
        sheet.append(["Петров Пётр", 5])
        data = io.BytesIO()
        book.save(data)
        rows = parse_upload("a.xlsx", data.getvalue())
        assert [(r["value"], r["comment"]) for r in rows] == [("3.75", "Исходная оценка: 15\nИтог: 3,75"),
                                                              ("5", None)]

    def test_too_long_comment_is_invalid(self):
        [row] = rows_from_pairs([(1, "a", "1", "я" * 2001)])
        assert row["error"] == "comment_too_long"

    def test_comments_only_on_written_cells(self):
        a = group("4431", [("Иванов Иван", "", "", ""), ("Петров Пётр", "", "", "x"), ("Сидоров", "", "", "")])
        book = FakeSpreadsheet(a)
        rows = rows_from_pairs([(1, "Иванов Иван", "3,75", "причина"), (2, "Петров Пётр", 1, "занято"),
                                (3, "Сидоров", 2, None)])
        sheets = sheets_of(a)
        result = plan_import(rows, sheets, 1, "К5", KEY_NAME, False, ",")
        assert [r["comment"] for r in result["results"]] == ["причина", "занято", None]
        report = write_plan(result, sheets, rows)
        assert report["4431"] == {"written": 2, "error": None, "comments": 1, "comment_error": None}
        assert book.requests == [{"requests": [{"insertComment": {
            "content": "причина", "coordinate": {"sheetId": a.id, "rowIndex": 2, "columnIndex": 4}}}]}]

    def test_failed_comment_keeps_the_score(self):
        a = group("4431", [("Иванов Иван", "", "", "")])
        FakeSpreadsheet(a, comment_state=RuntimeError("no comments"))
        rows = rows_from_pairs([(1, "Иванов Иван", "3", "причина")])
        sheets = sheets_of(a)
        result = plan_import(rows, sheets, 1, "К5", KEY_NAME, False, ",")
        report = write_plan(result, sheets, rows)
        assert report["4431"]["written"] == 1 and report["4431"]["comment_error"] == "no comments"
        assert statuses(result) == ["ok"] and a.values[2][4] == "3"


# ---------------------------------------------------------------------------
# Endpoints (§8)
# ---------------------------------------------------------------------------

ALICE_T = AdminIdentity(login="alice-t", role="teacher", via="github")


@pytest.fixture
def spreadsheet():
    return FakeSpreadsheet(
        FakeWorksheet("График", [["x"]]),
        group("4431", [("Иванов Иван", "alice", "", ""), ("Петров Пётр", "bob", "", "x")]),
    )


@pytest.fixture
def client(tmp_path, monkeypatch, spreadsheet):
    courses = tmp_path / "courses"
    courses.mkdir()
    for cid, teachers in (("os", ["alice-t"]), ("ml", ["bob-t"])):
        (courses / f"{cid}.yaml").write_text(yaml.dump({"course": {
            "name": cid.upper(), "github": {"teachers": teachers},
            "google": {"spreadsheet": "s", "info-sheet": "График", "student-name-column": 1}}}), encoding="utf-8")
    (courses / "index.yaml").write_text(yaml.dump({"courses": [
        {"id": "os", "file": "os.yaml"}, {"id": "ml", "file": "ml.yaml"}]}), encoding="utf-8")
    monkeypatch.setattr(main_module, "COURSE_STORE", LocalCourseStore(str(courses)))
    monkeypatch.setattr(main_module.limiter, "enabled", False)
    monkeypatch.setattr(main_module, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(main_module, "_open_score_import_spreadsheet", lambda course_info: spreadsheet)
    with TestClient(app) as c:
        c.cookies.set("admin_session", main_module._build_admin_session(ALICE_T))
        yield c


def preview(client, text, **form):
    return client.post("/admin/courses/os/score-import/preview",
                       files={"file": ("a.csv", text.encode(), "text/csv")}, data={"column": "К5", **form})


class TestEndpoints:
    def test_columns(self, client):
        response = client.get("/admin/courses/os/sheet-columns")
        assert response.status_code == 200
        assert {"name": "К5", "sheets": 1} in response.json()["columns"]
        assert response.json()["sheets"] == 1

    def test_preview_then_apply(self, client, spreadsheet, tmp_path):
        response = preview(client, "Иванов Иван;4,5\nПетров Пётр;1\nНикто;1\n")
        assert response.status_code == 200
        data = response.json()
        assert data["key"] == "name" and data["detected_key"] == "name"
        assert [r["status"] for r in data["results"]] == ["ok", "occupied", "not_found"]
        assert data["results"][0]["display"] == "4,5"
        assert spreadsheet.sheets[1].updates == []

        response = client.post("/admin/courses/os/score-import/apply", json={
            "rows": data["rows"], "column": "К5", "key": data["key"], "file_name": "a.csv"})
        assert response.status_code == 200
        assert response.json()["sheets"] == {"4431": {"written": 1, "error": None, "comments": 0,
                                                      "comment_error": None}}
        assert spreadsheet.sheets[1].values[2][4] == "4,5"

        [line] = (tmp_path / "logs" / "score-import" / "os.jsonl").read_text(encoding="utf-8").splitlines()
        entry = json.loads(line)
        assert entry["admin"] == "alice-t" and entry["file"] == "a.csv"
        assert entry["written"] == [{"sheet": "4431", "cell": "E3", "name": "Иванов Иван", "login": "alice",
                                     "value": "4,5"}]

        # The cell is no longer empty: a second apply writes nothing
        again = client.post("/admin/courses/os/score-import/apply", json={
            "rows": data["rows"], "column": "К5", "key": "name"}).json()
        assert [r["status"] for r in again["results"]] == ["occupied", "occupied", "not_found"]
        assert again["sheets"] == {}

    def test_comment_through_preview_and_apply(self, client, spreadsheet, tmp_path):
        data = preview(client, 'Иванов Иван;4,5;"Исходная оценка: 9\nснижено"\n').json()
        assert data["rows"][0]["comment"] == "Исходная оценка: 9\nснижено"
        assert data["results"][0]["comment"] == "Исходная оценка: 9\nснижено"
        response = client.post("/admin/courses/os/score-import/apply", json={
            "rows": data["rows"], "column": "К5", "key": data["key"]})
        assert response.json()["sheets"]["4431"]["comments"] == 1
        [request] = spreadsheet.requests
        assert request["requests"][0]["insertComment"]["content"] == "Исходная оценка: 9\nснижено"
        entry = json.loads((tmp_path / "logs" / "score-import" / "os.jsonl").read_text(encoding="utf-8"))
        assert entry["written"][0]["comment"] == "Исходная оценка: 9\nснижено"

    def test_logins_detected_and_overridable(self, client):
        assert preview(client, "alice;1\n").json()["key"] == "github"
        response = preview(client, "alice;1\n", key="name")
        assert response.json()["key"] == "name" and response.json()["results"][0]["status"] == "not_found"

    def test_pasted_text(self, client):
        response = client.post("/admin/courses/os/score-import/preview",
                               data={"text": "Иванов Иван\t3", "column": "К5"})
        assert response.status_code == 200 and response.json()["results"][0]["status"] == "ok"

    def test_apply_rechecks_rows(self, client, spreadsheet):
        response = client.post("/admin/courses/os/score-import/apply", json={
            "rows": [{"line": 1, "key": "Иванов Иван", "value": "=IMPORTXML(1)"}], "column": "К5", "key": "name"})
        assert response.status_code == 200
        assert response.json()["results"][0]["status"] == "invalid"
        assert spreadsheet.sheets[1].updates == []

    @pytest.mark.parametrize("form,code", [({"column": "К9"}, "COLUMN_NOT_FOUND"), ({"key": "phone"}, "BAD_KEY")])
    def test_errors(self, client, form, code):
        response = preview(client, "Иванов Иван;1\n", **form)
        assert response.status_code == 400 and response.json()["detail"] == code

    def test_sheets_unavailable(self, client, monkeypatch):
        def broken(course_info):
            raise RuntimeError("down")
        monkeypatch.setattr(main_module, "_open_score_import_spreadsheet", broken)
        response = client.get("/admin/courses/os/sheet-columns")
        assert response.status_code == 503 and response.json()["detail"] == "SHEETS_UNAVAILABLE"

    @pytest.mark.parametrize("method,path,kwargs", [
        ("GET", "/admin/courses/ml/sheet-columns", {}),
        ("POST", "/admin/courses/ml/score-import/preview", {"data": {"text": "a", "column": "К5"}}),
        ("POST", "/admin/courses/ml/score-import/apply", {"json": {"rows": [], "column": "К5", "key": "name"}}),
    ])
    def test_foreign_course_is_404(self, client, method, path, kwargs):
        response = client.request(method, path, **kwargs)
        assert response.status_code == 404 and response.json() == {"detail": "Курс не найден"}


class TestCookieSecure:
    def test_secure_over_https(self, client, monkeypatch):
        monkeypatch.setattr(main_module, "FRONTEND_URL", "https://labgrader.example.ru")
        response = TestClient(app).post("/admin/login", json={"login": "test", "password": "test"})
        assert response.status_code == 200
        assert "secure" in response.headers["set-cookie"].lower()

    def test_not_secure_over_http(self, client, monkeypatch):
        monkeypatch.setattr(main_module, "FRONTEND_URL", "http://localhost:8080")
        response = TestClient(app).post("/admin/login", json={"login": "test", "password": "test"})
        assert response.status_code == 200
        assert "secure" not in response.headers["set-cookie"].lower()
