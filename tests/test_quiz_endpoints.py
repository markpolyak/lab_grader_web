"""
Quiz runs and endpoints (docs/QUIZ_PLAN.md §5-§9, §14): state machine, time,
answers, shuffling, roster, writing scores, SSE, sign-in, access.
"""
import asyncio
import base64
import json
import os
import sys
from urllib.parse import parse_qs, urlparse

import pytest
import yaml
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main as main_module
from main import app
from grading.admin_access import AdminIdentity
from grading.course_store import LocalCourseStore
from grading.quiz import QuizSettings, build_quiz_file, parse_quiz
from grading.quiz_runs import (
    ANSWER_GRACE_SECONDS,
    QuizRunError,
    QuizRunManager,
    Roster,
    RosterEntry,
    read_roster,
    write_scores,
)

BANK = """# Квиз 5

### Вопрос 1, 50%
**Вариант А:** Первый?
- a ✓
- b
- c
- d

**Вариант Б:** Первый (Б)?
- a
- b ✓
- c
- d

### Вопрос 2, 50%
Второй?
- a
- b
- c ✓
- d
"""


def make_quiz(seconds=20, max_points=2):
    return parse_quiz(BANK, {"short-name": "К5", "max-points": max_points, "seconds-per-question": seconds})


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def roster_of(*logins, groups=None, read_at=0.0):
    entries = {}
    for i, login in enumerate(logins):
        group = (groups or {}).get(login, "4431")
        entries[login.casefold()] = RosterEntry(login=login, group=group, row=3 + i, name=f"Студент {login}")
    return Roster(entries=entries, sheets_without_column=[], read_at=read_at)


class Recorder:
    """Fake roster reader / score writer."""

    def __init__(self, roster):
        self.roster = roster
        self.reads = 0
        self.writes = []
        self.fail_groups = set()

    def read(self, course_info, short_name):
        self.reads += 1
        return self.roster

    def write(self, course_info, short_name, scores, comments=None):
        self.writes.append({g: [(e.login, s) for e, s in items] for g, items in scores.items()})
        self.comments = comments
        report = {}
        for group, items in scores.items():
            if group in self.fail_groups:
                report[group] = {"written": [], "skipped": [], "missing_column": False, "error": "quota"}
            else:
                report[group] = {"written": [e.login for e, _ in items], "skipped": [],
                                 "missing_column": False, "error": None}
        return report


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def recorder(clock):
    return Recorder(roster_of("alice", "Bob", "carol", groups={"carol": "4432"}, read_at=clock.now))


@pytest.fixture
def manager(recorder, clock, tmp_path):
    return QuizRunManager(recorder.read, recorder.write, log_dir=str(tmp_path / "logs"), clock=clock)


async def settle():
    """Let tasks created by the manager (writing scores) run."""
    for _ in range(5):
        await asyncio.sleep(0)
    await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


@pytest.mark.anyio
class TestStateMachine:
    async def test_full_run(self, manager, recorder):
        run = await manager.open("os", {"name": "ОС"}, "k5", make_quiz())
        assert run.state == "lobby" and len(run.code) == 6
        await manager.join(run, "alice")
        await manager.start(run)
        assert (run.state, run.question_index) == ("question", 0)
        await manager.reveal_if_due(run, 0, force=True)
        assert run.state == "reveal"
        await manager.next(run)
        assert (run.state, run.question_index) == ("question", 1)
        await manager.reveal_if_due(run, 1, force=True)
        await manager.next(run)
        assert run.state == "finished"
        await settle()
        assert run.writing is False
        assert run.write_report["4431"]["written"] == ["alice"]

    async def test_invalid_transitions(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz())
        with pytest.raises(QuizRunError) as e:
            await manager.next(run)
        assert e.value.code == "BAD_STATE"
        with pytest.raises(QuizRunError):
            await manager.finish(run)          # nothing asked yet
        await manager.start(run)
        with pytest.raises(QuizRunError):
            await manager.start(run)
        with pytest.raises(QuizRunError):
            await manager.next(run)            # still in question

    async def test_second_run_on_course_is_409(self, manager):
        first = await manager.open("os", {}, "k5", make_quiz())
        with pytest.raises(QuizRunError) as e:
            await manager.open("os", {}, "k6", make_quiz())
        assert e.value.status == 409 and e.value.extra["run_id"] == first.run_id
        await manager.open("ml", {}, "k5", make_quiz())  # another course is fine

    async def test_cancel_writes_nothing_and_frees_course(self, manager, recorder):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.cancel(run)
        await settle()
        assert run.state == "cancelled" and recorder.writes == []
        with pytest.raises(QuizRunError):
            await manager.cancel(run)
        await manager.open("os", {}, "k5", make_quiz())

    async def test_finish_early(self, manager, recorder):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.answer(run, "alice", 0, run.variant(0).correct)
        await manager.finish(run)
        await settle()
        # Question 2 never asked: 0 for it, max not recomputed -> 1 of 2
        assert recorder.writes == [{"4431": [("alice", "1")]}]
        assert run.projector_snapshot(0)["summary"]["asked"] == 1


# ---------------------------------------------------------------------------
# Time and answers
# ---------------------------------------------------------------------------


@pytest.mark.anyio
class TestAnswers:
    @pytest.fixture
    async def started(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz(seconds=20))
        for login in ("alice", "Bob"):
            await manager.join(run, login)
        await manager.start(run)
        return run

    async def test_before_deadline(self, manager, started, clock):
        clock.now += 19
        assert await manager.answer(started, "alice", 0, started.variant(0).correct) is True

    async def test_within_grace(self, manager, started, clock):
        clock.now += 20 + ANSWER_GRACE_SECONDS - 0.1
        await manager.answer(started, "alice", 0, 0)
        assert 0 in started.participants["alice"].answers

    async def test_after_grace_is_too_late_and_reveals(self, manager, started, clock):
        clock.now += 20 + ANSWER_GRACE_SECONDS + 0.1
        with pytest.raises(QuizRunError) as e:
            await manager.answer(started, "alice", 0, 0)
        assert (e.value.code, e.value.status) == ("TOO_LATE", 410)
        assert started.state == "reveal"

    async def test_reveal_by_timer(self, manager, clock):
        run = await manager.open("os", {}, "k5", make_quiz(seconds=5))
        await manager.start(run)
        task = run.reveal_task
        assert task is not None
        # The timer sleeps deadline + grace; run it without waiting 6 real seconds
        task.cancel()
        await manager._reveal_later(run, 0, 0)
        assert run.state == "reveal"

    async def test_reveal_by_timer_ignores_old_question(self, manager, started):
        await manager.reveal_if_due(started, 0, force=True)
        await manager.next(started)
        await manager.reveal_if_due(started, 0, force=True)   # stale timer of question 0
        assert started.state == "question" and started.question_index == 1

    async def test_first_answer_is_final(self, manager, started):
        await manager.answer(started, "alice", 0, 1)
        with pytest.raises(QuizRunError) as e:
            await manager.answer(started, "alice", 0, 0)
        assert (e.value.code, e.value.status) == ("ALREADY_ANSWERED", 409)
        assert started.participants["alice"].answers == {0: 1}

    async def test_wrong_question(self, manager, started):
        with pytest.raises(QuizRunError) as e:
            await manager.answer(started, "alice", 1, 0)
        assert (e.value.code, e.value.status) == ("WRONG_QUESTION", 400)

    async def test_answer_in_lobby_and_reveal(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        with pytest.raises(QuizRunError) as e:
            await manager.answer(run, "alice", 0, 0)
        assert e.value.code == "WRONG_QUESTION"
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        with pytest.raises(QuizRunError) as e:
            await manager.answer(run, "alice", 0, 0)
        assert e.value.code == "TOO_LATE"

    async def test_not_joined_and_bad_option(self, manager, started):
        with pytest.raises(QuizRunError) as e:
            await manager.answer(started, "carol", 0, 0)
        assert e.value.code == "NOT_JOINED"
        with pytest.raises(QuizRunError) as e:
            await manager.answer(started, "alice", 0, 7)
        assert e.value.code == "WRONG_OPTION"

    async def test_log_has_every_answer(self, manager, started, clock, tmp_path):
        clock.now += 3
        await manager.answer(started, "alice", 0, 0)
        clock.now += 30
        with pytest.raises(QuizRunError):
            await manager.answer(started, "Bob", 0, 1)
        lines = [json.loads(l) for l in open(started.log.path, encoding="utf-8")]
        answers = [l for l in lines if l["event"] == "answer"]
        assert [(a["login"], a["accepted"]) for a in answers] == [("alice", True), ("Bob", False)]
        assert answers[0]["received"] == clock.now - 30
        assert lines[0]["event"] == "open" and lines[0]["variants"][0] in ("Вариант А", "Вариант Б")


# ---------------------------------------------------------------------------
# Shuffling and snapshots
# ---------------------------------------------------------------------------


@pytest.mark.anyio
class TestSnapshots:
    async def test_shuffle_is_stable_per_student_and_differs_between_students(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz())
        assert run.option_order("alice", 0) == run.option_order("ALICE", 0)
        orders = {tuple(run.option_order(f"s{i}", 0)) for i in range(30)}
        assert len(orders) > 1
        assert sorted(run.option_order("alice", 0)) == [0, 1, 2, 3]

    async def test_correct_answer_hidden_until_reveal(self, manager, clock):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        await manager.start(run)
        student = run.student_snapshot("alice", clock.now)
        projector = run.projector_snapshot(clock.now)
        assert "correct" not in student and "correct" not in projector
        assert [o["id"] for o in student["options"]] == run.option_order("alice", 0)
        assert [o["letter"] for o in projector["options"]] == ["A", "B", "C", "D"]
        assert student["remaining_ms"] == 20000

        await manager.answer(run, "alice", 0, run.variant(0).correct)
        await manager.reveal_if_due(run, 0, force=True)
        student = run.student_snapshot("alice", clock.now)
        assert student["correct"] == run.variant(0).correct and student["answered_correctly"] is True
        projector = run.projector_snapshot(clock.now)
        assert projector["distribution"][run.variant(0).correct] == 1

    async def test_same_variant_for_everyone(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.start(run)
        texts = {run.student_snapshot(login, 0)["text"] for login in ("alice", "Bob", "x")}
        assert len(texts) == 1

    async def test_score_in_finished_snapshot(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz(max_points=2))
        await manager.join(run, "alice")
        await manager.join(run, "Bob")
        await manager.start(run)
        await manager.answer(run, "alice", 0, run.variant(0).correct)
        await manager.finish(run)
        assert run.student_snapshot("alice", 0)["score"] == "1"
        assert run.student_snapshot("bob", 0)["score"] == "0"
        assert run.projector_snapshot(0)["summary"]["average"] == "0.5"

    async def test_sse_sequence(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        seen = []

        async def consume():
            async for snap in manager.snapshots(run, lambda now: run.student_snapshot("alice", now), ping_seconds=5):
                seen.append(snap and snap["state"])

        task = asyncio.get_running_loop().create_task(consume())
        await asyncio.sleep(0.01)
        await manager.start(run)
        await asyncio.sleep(0.01)
        await manager.reveal_if_due(run, 0, force=True)
        await asyncio.sleep(0.01)
        await manager.finish(run)
        await asyncio.wait_for(task, 2)
        assert seen[0] == "lobby"
        assert "question" in seen and "reveal" in seen
        assert seen[-1] == "finished"

    async def test_sse_ping(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz())
        gen = manager.snapshots(run, run.projector_snapshot, ping_seconds=0.01)
        assert (await gen.__anext__())["state"] == "lobby"
        assert await gen.__anext__() is None
        await gen.aclose()

    async def test_sse_ping_while_others_change_the_run(self, manager):
        # Other students' answers bump the run all the time without changing this
        # phone's view; the phone must still hear something every ping_seconds,
        # or it cannot tell a quiet stream from a dead one.
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        gen = manager.snapshots(run, lambda now: run.student_snapshot("alice", now), ping_seconds=0.05)
        assert (await gen.__anext__())["state"] == "lobby"

        async def churn():
            for _ in range(40):
                run.bump()
                await asyncio.sleep(0.005)

        task = asyncio.get_running_loop().create_task(churn())
        assert await asyncio.wait_for(gen.__anext__(), 0.15) is None
        await task
        await gen.aclose()


# ---------------------------------------------------------------------------
# Roster
# ---------------------------------------------------------------------------


class FakeWorksheet:
    def __init__(self, title, values, sheet_id=7):
        self.id = sheet_id
        self.title = title
        self.values = values
        self.updates = []

    def get_all_values(self):
        return self.values

    def batch_update(self, data, **kwargs):
        self.updates.append((data, kwargs))


class FakeSpreadsheet:
    def __init__(self, *sheets, comment_state="ALL_SAVED"):
        self.sheets = {s.title: s for s in sheets}
        self.requests = []
        self.comment_state = comment_state

    def batch_update(self, body):
        self.requests.append(body)
        if isinstance(self.comment_state, Exception):
            raise self.comment_state
        return {"commentUpdateState": self.comment_state}

    def worksheets(self):
        return list(self.sheets.values())

    def worksheet(self, title):
        return self.sheets[title]


def group_sheet(title, rows, with_column=True):
    header = ["", "", "", "GitHub"]
    names = ["№", "ФИО", "К5" if with_column else "ЛР1", ""]
    return FakeWorksheet(title, [header, names] + rows)


class TestRoster:
    def test_read(self):
        spreadsheet = FakeSpreadsheet(
            FakeWorksheet("График", [["x"]]),
            group_sheet("4431", [["1", "Иванов", "", "Alice"], ["2", "Петров", "", ""]]),
            group_sheet("4432", [["1", "Сидоров", "", "bob"], ["2", "Дубль", "", "ALICE"]], with_column=False),
        )
        roster = read_roster(spreadsheet, "График", 1, "К5", 5.0)
        assert roster.find("alice") == RosterEntry(login="Alice", group="4431", row=3, name="Иванов")
        assert roster.find("BOB").group == "4432"
        assert roster.sheets_without_column == ["4432"]
        assert len(roster.entries) == 2

    @pytest.mark.anyio
    async def test_not_in_course_and_reread_after_60s(self, manager, recorder, clock):
        run = await manager.open("os", {}, "k5", make_quiz())
        reads = recorder.reads
        with pytest.raises(QuizRunError) as e:
            await manager.join(run, "dave")
        assert (e.value.code, e.value.status) == ("NOT_IN_COURSE", 403)
        assert recorder.reads == reads  # read just now - not again

        clock.now += 61
        recorder.roster = roster_of("alice", "dave", read_at=clock.now)
        participant = await manager.join(run, "DAVE")
        assert participant.entry.login == "dave"
        assert recorder.reads == reads + 1

    @pytest.mark.anyio
    async def test_warning_for_sheets_without_column(self, manager, recorder):
        recorder.roster.sheets_without_column = ["4432", "4433"]
        run = await manager.open("os", {}, "k5", make_quiz())
        assert run.summary()["warnings"] == [
            "В листах 4432, 4433 нет столбца «К5»: результаты этих групп не будут записаны"
        ]


# ---------------------------------------------------------------------------
# Writing scores
# ---------------------------------------------------------------------------


class TestWriteScores:
    def test_only_empty_cells_and_report(self):
        sheet = group_sheet("4431", [["1", "Иванов", "", "alice"], ["2", "Петров", "н", "bob"]])
        spreadsheet = FakeSpreadsheet(sheet)
        alice = RosterEntry("alice", "4431", 3, "Иванов")
        bob = RosterEntry("bob", "4431", 4, "Петров")
        report = write_scores(spreadsheet, "К5", {"4431": [(alice, "1.5"), (bob, "0")]}, ",")
        assert report["4431"]["written"] == ["alice"]
        assert report["4431"]["skipped"] == [{"login": "bob", "name": "Петров", "value": "н"}]
        (data, kwargs), = sheet.updates
        assert data == [{"range": "C3", "values": [["1,5"]]}]
        assert kwargs["raw"] is False

    def test_comments_only_on_written_cells(self):
        sheet = group_sheet("4431", [["1", "Иванов", "", "alice"], ["2", "Петров", "н", "bob"]])
        spreadsheet = FakeSpreadsheet(sheet)
        alice = RosterEntry("alice", "4431", 3, "Иванов")
        bob = RosterEntry("bob", "4431", 4, "Петров")
        report = write_scores(spreadsheet, "К5", {"4431": [(alice, "1"), (bob, "0")]}, ",",
                              {"alice": "уходил", "bob": "уходил"})
        assert report["4431"]["comments"] == 1 and report["4431"]["comment_error"] is None
        (body,) = spreadsheet.requests
        assert body == {"requests": [{"insertComment": {
            "content": "уходил", "coordinate": {"sheetId": 7, "rowIndex": 2, "columnIndex": 2}}}]}

    def test_failed_comment_keeps_the_score(self):
        sheet = group_sheet("4431", [["1", "Иванов", "", "alice"]])
        alice = RosterEntry("alice", "4431", 3, "Иванов")
        for state in ("ALL_FAILED_UNKNOWN_REASON", RuntimeError("403 PERMISSION_DENIED")):
            sheet.updates.clear()
            report = write_scores(FakeSpreadsheet(sheet, comment_state=state), "К5", {"4431": [(alice, "1")]}, ",",
                                  {"alice": "уходил"})
            assert report["4431"]["written"] == ["alice"] and report["4431"]["error"] is None
            assert report["4431"]["comments"] == 0 and report["4431"]["comment_error"]
        # No comments - no extra request
        spreadsheet = FakeSpreadsheet(group_sheet("4431", [["1", "Иванов", "", "alice"]]))
        write_scores(spreadsheet, "К5", {"4431": [(alice, "1")]}, ",")
        assert spreadsheet.requests == []

    def test_missing_column_and_broken_sheet(self):
        spreadsheet = FakeSpreadsheet(group_sheet("4431", [["1", "И", "", "a"]], with_column=False))
        entry = RosterEntry("a", "4431", 3, "И")
        report = write_scores(spreadsheet, "К5", {"4431": [(entry, "1")], "9999": [(entry, "1")]}, ".")
        assert report["4431"]["missing_column"] is True
        assert report["9999"]["error"]

    @pytest.mark.anyio
    async def test_zero_for_joined_nothing_for_absent(self, manager, recorder):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.finish(run)
        await settle()
        assert recorder.writes == [{"4431": [("alice", "0")]}]   # Bob and carol never joined

    @pytest.mark.anyio
    async def test_retry_writes_only_unwritten(self, manager, recorder):
        recorder.fail_groups = {"4432"}
        run = await manager.open("os", {}, "k5", make_quiz())
        for login in ("alice", "carol"):
            await manager.join(run, login)
        await manager.start(run)
        await manager.finish(run)
        await settle()
        assert run.write_report["4432"]["error"] == "quota"

        recorder.fail_groups = set()
        await manager.retry_write(run)
        await settle()
        assert recorder.writes[-1] == {"4432": [("carol", "0")]}
        assert run.write_report["4432"]["error"] is None
        assert run.write_report["4431"]["written"] == ["alice"]


# ---------------------------------------------------------------------------
# HTTP: student sign-in, join, answer; admin quiz files and runs; access
# ---------------------------------------------------------------------------


ALICE_T = AdminIdentity(login="alice-t", role="teacher", via="github")


@pytest.fixture
def env(tmp_path, monkeypatch, recorder, clock):
    courses = tmp_path / "courses"
    courses.mkdir()
    for cid, teachers in (("os", ["alice-t"]), ("ml", ["bob-t"])):
        (courses / f"{cid}.yaml").write_text(
            yaml.dump({"course": {"name": cid.upper(), "github": {"teachers": teachers},
                                  "google": {"spreadsheet": "s"}}}), encoding="utf-8")
    (courses / "index.yaml").write_text(yaml.dump({"courses": [
        {"id": "os", "file": "os.yaml"}, {"id": "ml", "file": "ml.yaml"}]}), encoding="utf-8")
    monkeypatch.setattr(main_module, "COURSE_STORE", LocalCourseStore(str(courses)))
    manager = QuizRunManager(recorder.read, recorder.write, log_dir=str(tmp_path / "logs"), clock=clock)
    monkeypatch.setattr(main_module, "QUIZ_RUNS", manager)
    monkeypatch.setattr(main_module.limiter, "enabled", False)
    monkeypatch.setattr(main_module, "FRONTEND_URL", "http://front")
    monkeypatch.setattr(main_module, "PUBLIC_BASE_URL", "http://public")
    return courses


@pytest.fixture
def client(env):
    with TestClient(app) as c:
        yield c


def as_teacher(client, identity=ALICE_T):
    client.cookies.set("admin_session", main_module._build_admin_session(identity))
    return client


def as_student(client, login):
    client.cookies.set("student_session", main_module._build_student_session(login))
    return client


def upload(client, course="os", name="lecture-5.md", text=BANK, **form):
    data = {"short-name": "К5", "max-points": "2", **form}
    return client.post(f"/admin/courses/{course}/quizzes", files={"file": (name, text.encode(), "text/markdown")},
                       data=data)


class TestQuizFiles:
    def test_upload_list_preview_delete(self, client, env):
        as_teacher(client)
        response = upload(client, **{"seconds-per-question": "30"})
        assert response.status_code == 201
        data = response.json()
        assert data.pop("version")
        assert data == {"id": "lecture-5", "title": "Квиз 5", "short_name": "К5", "questions": 2,
                        "max_points": "2", "seconds_per_question": 30, "reveal_seconds": 10,
                        "variants_per_student": False, "calculator": False, "max_variants": 2, "warnings": []}
        stored = (env / "quizzes" / "os" / "lecture-5.md").read_text(encoding="utf-8")
        assert stored.startswith("---\ntitle: Квиз 5\nshort-name: К5\n")

        assert [q["id"] for q in client.get("/admin/courses/os/quizzes").json()] == ["lecture-5"]
        preview = client.get("/admin/courses/os/quizzes/lecture-5").json()
        assert preview["items"][0]["variants"][1]["correct"] == 1
        assert preview["items"][0]["points"] == "1"

        assert upload(client).status_code == 409
        assert client.delete("/admin/courses/os/quizzes/lecture-5").status_code == 200
        assert client.get("/admin/courses/os/quizzes").json() == []

    def test_format_errors_listed(self, client):
        as_teacher(client)
        response = upload(client, text="### Вопрос 1\n**Вариант А:**\n- a ✓\n" + "- b\n" * 8)
        assert response.status_code == 400
        assert len(response.json()["errors"]) == 2

    def test_bad_parameters(self, client):
        as_teacher(client)
        assert upload(client, **{"max-points": "0"}).status_code == 400

    def test_front_matter_values_are_defaults(self, client, env):
        as_teacher(client)
        text = build_quiz_file(QuizSettings("Свой", "К9", 3, 15), BANK)
        response = client.post("/admin/courses/os/quizzes",
                               files={"file": ("q.md", text.encode(), "text/markdown")}, data={})
        assert response.status_code == 201
        assert response.json()["short_name"] == "К9" and response.json()["seconds_per_question"] == 15

    @pytest.mark.parametrize("method,path", [
        ("GET", "/admin/courses/ml/quizzes"),
        ("GET", "/admin/courses/ml/quizzes/x"),
        ("DELETE", "/admin/courses/ml/quizzes/x"),
        ("POST", "/admin/courses/ml/quizzes/x/runs"),
    ])
    def test_foreign_course_is_404(self, client, method, path):
        as_teacher(client)
        response = client.request(method, path)
        assert response.status_code == 404 and response.json() == {"detail": "Курс не найден"}


@pytest.fixture
def run_info(client):
    as_teacher(client)
    assert upload(client).status_code == 201
    response = client.post("/admin/courses/os/quizzes/lecture-5/runs")
    assert response.status_code == 201
    return response.json()


class TestRunsHttp:
    def test_open_returns_code_and_link(self, run_info):
        assert run_info["link"] == f"http://public/q/{run_info['code']}"
        assert run_info["state"] == "lobby"

    def test_second_run_is_409_with_run_id(self, client, run_info):
        response = client.post("/admin/courses/os/quizzes/lecture-5/runs")
        assert response.status_code == 409 and response.json()["run_id"] == run_info["run_id"]

    def test_whole_flow(self, client, run_info, recorder):
        code, run_id = run_info["code"], run_info["run_id"]
        teacher_cookie = client.cookies.get("admin_session")
        client.cookies.clear()

        assert client.get(f"/quiz/{code}").json()["logged_in"] is False
        assert client.post(f"/quiz/{code}/join").status_code == 401

        as_student(client, "Alice")
        assert client.post(f"/quiz/{code}/join").json()["group"] == "4431"

        client.cookies.set("admin_session", teacher_cookie)
        assert client.post(f"/admin/quiz-runs/{run_id}/start").json()["state"] == "question"

        info = client.get(f"/quiz/{code}").json()
        assert info["state"] == "question" and "correct" not in info
        option = main_module.QUIZ_RUNS.get(run_id).variant(0).correct
        typed = client.post(f"/quiz/{code}/answer", json={"question": 0, "value": "a"})
        assert typed.status_code == 400 and typed.json()["detail"] == "WRONG_OPTION"
        assert client.post(f"/quiz/{code}/answer", json={"question": 0, "option": option}).json() == {"accepted": True}
        again = client.post(f"/quiz/{code}/answer", json={"question": 0, "option": option})
        assert again.status_code == 409 and again.json()["detail"] == "ALREADY_ANSWERED"

        assert client.post(f"/admin/quiz-runs/{run_id}/finish").json()["state"] == "finished"
        assert client.get(f"/quiz/{code}").json()["score"] == "1"

        # SSE of a finished run: the final snapshot, then the stream ends
        response = client.get(f"/admin/quiz-runs/{run_id}/events")
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-accel-buffering"] == "no"
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert events[-1]["state"] == "finished"

    def test_not_in_course(self, client, run_info):
        client.cookies.clear()
        as_student(client, "stranger")
        response = client.post(f"/quiz/{run_info['code']}/join")
        assert response.status_code == 403 and response.json()["detail"] == "NOT_IN_COURSE"

    def test_unknown_code(self, client):
        assert client.get("/quiz/zzzzzz").status_code == 404
        assert client.get("/quiz/bad").json()["detail"] == "Квиз не найден или уже завершён"

    def test_foreign_run_is_404(self, client, run_info):
        as_teacher(client, AdminIdentity(login="bob-t", role="teacher", via="github"))
        for method, suffix in (("GET", ""), ("POST", "/start"), ("POST", "/cancel"), ("GET", "/events")):
            response = client.request(method, f"/admin/quiz-runs/{run_info['run_id']}{suffix}")
            assert response.status_code == 404
        unknown = client.get("/admin/quiz-runs/nope")
        assert unknown.status_code == 404


class TestStudentSignIn:
    def test_start_puts_student_purpose_and_return_page_in_state(self, client, monkeypatch):
        monkeypatch.setattr(main_module, "GITHUB_OAUTH_CLIENT_ID", "id")
        monkeypatch.setattr(main_module, "GITHUB_OAUTH_CLIENT_SECRET", "secret")
        response = client.get("/quiz/login/start", params={"code": "abc234"}, follow_redirects=False)
        state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
        purpose, payload = main_module._parse_oauth_state(state)
        assert (purpose, payload["next"]) == ("student", "/q/abc234")
        assert response.cookies.get("oauth_nonce") == payload["nonce"]

    def test_signed_in_student_skips_github(self, client):
        as_student(client, "alice")
        response = client.get("/quiz/login/start", params={"code": "abc234"}, follow_redirects=False)
        assert response.headers["location"] == "http://front/q/abc234"

    def test_callback_sets_long_session(self, client, monkeypatch):
        monkeypatch.setattr(main_module, "GITHUB_OAUTH_CLIENT_ID", "id")
        monkeypatch.setattr(main_module, "GITHUB_OAUTH_CLIENT_SECRET", "secret")
        monkeypatch.setattr(main_module, "_exchange_code_for_username", lambda code, uri: "Alice")
        state = main_module._build_oauth_state("student", next="/q/abc234", nonce="n1")
        client.cookies.set("oauth_nonce", "n1")
        response = client.get("/join/callback", params={"code": "c", "state": state}, follow_redirects=False)
        assert response.headers["location"] == "http://front/q/abc234"
        cookie = response.headers["set-cookie"]
        assert "student_session=" in cookie and f"Max-Age={main_module.STUDENT_SESSION_MAX_AGE}" in cookie
        value = response.cookies.get("student_session").strip('"')
        request = type("R", (), {"cookies": {"student_session": value}})()
        assert main_module.student_login(request) == "Alice"

    def test_callback_failure(self, client, monkeypatch):
        monkeypatch.setattr(main_module, "GITHUB_OAUTH_CLIENT_ID", "id")
        monkeypatch.setattr(main_module, "GITHUB_OAUTH_CLIENT_SECRET", "secret")
        monkeypatch.setattr(main_module, "_exchange_code_for_username", lambda code, uri: None)
        state = main_module._build_oauth_state("student", next="/q/abc234", nonce="n1")
        client.cookies.set("oauth_nonce", "n1")
        response = client.get("/join/callback", params={"code": "c", "state": state}, follow_redirects=False)
        assert response.headers["location"] == "http://front/q/abc234?login_error=oauth_exchange_failed"

    def test_rate_limit_key_is_the_login(self):
        def request_with(cookies):
            r = type("R", (), {})()
            r.cookies = cookies
            r.client = type("C", (), {"host": "10.0.0.1"})()
            r.headers = {}
            return r

        same_nat = [request_with({"student_session": main_module._build_student_session(l)}) for l in ("a", "B")]
        assert [main_module.student_rate_key(r) for r in same_nat] == ["student:a", "student:b"]
        assert main_module.student_rate_key(request_with({})) == "10.0.0.1"


@pytest.mark.anyio
async def test_sse_skips_unchanged_student_snapshots(manager):
    """Another student's answer must not send this student an identical snapshot."""
    run = await manager.open("os", {}, "k5", make_quiz())
    for login in ("alice", "Bob"):
        await manager.join(run, login)
    await manager.start(run)
    seen = []

    async def consume():
        async for snap in manager.snapshots(run, lambda now: run.student_snapshot("alice", now), ping_seconds=5):
            seen.append(snap)

    task = asyncio.get_running_loop().create_task(consume())
    await asyncio.sleep(0.01)
    await manager.answer(run, "Bob", 0, 0)      # alice's view unchanged
    await asyncio.sleep(0.01)
    assert len(seen) == 1
    await manager.answer(run, "alice", 0, 0)    # alice's own answer - sent
    await asyncio.sleep(0.01)
    assert len(seen) == 2 and seen[-1]["answer"] == 0
    await manager.cancel(run)
    await asyncio.wait_for(task, 2)


class TestQuizColumn:
    """Attendance quizzes are named by the lecture date; row 1 holds lab deadlines (dates too)."""

    def sheet(self):
        return FakeWorksheet("4431", [
            ["", "", "12.11.2026", "Посещаемость лекций", "", "GitHub"],
            ["№", "ФИО", "ЛР1", "05.11.2026", "12.11.2026", ""],
            ["1", "Иванов", "", "1", "", "alice"],
        ])

    def test_only_second_row_counts(self):
        from grading.quiz_runs import quiz_column
        values = self.sheet().values
        assert quiz_column(values, "12.11.2026") == 5      # not 3 - the lab deadline in row 1
        assert quiz_column(values, " 05.11.2026 ") == 4
        assert quiz_column(values, "Иванов") is None       # student rows are not headers
        assert quiz_column(values, "19.11.2026") is None
        # Not a date: also found in the first row (a merged header over a group of columns)
        assert quiz_column(values, "Посещаемость лекций") == 4
        assert quiz_column([["", "Тест / КР"], ["№", ""]], "Тест / КР") == 2
        assert quiz_column([["", "Тест / КР"], ["№", "Тест / КР2"]], "Тест / КР2") == 2

    def test_scores_go_to_the_lecture_column(self):
        sheet = self.sheet()
        entry = RosterEntry("alice", "4431", 3, "Иванов")
        report = write_scores(FakeSpreadsheet(sheet), "12.11.2026", {"4431": [(entry, "0.5")]}, ",")
        assert report["4431"]["written"] == ["alice"]
        assert sheet.updates[0][0] == [{"range": "E3", "values": [["0,5"]]}]



# ---------------------------------------------------------------------------
# Tests (контрольные): a variant per student
# ---------------------------------------------------------------------------

BANK3 = """### Вопрос 1, 50%
**Вариант А:** Первый А?
- a ✓
- b
- c
- d

**Вариант Б:** Первый Б?
- a
- b ✓
- c
- d

**Вариант В:** Первый В?
- a
- b
- c ✓
- d

### Вопрос 2, 50%
Общий второй?
- a
- b
- c
- d ✓
"""


def make_test_quiz(per_student=True):
    return parse_quiz(BANK3, {"title": "КР1", "short-name": "КР1", "max-points": 10,
                              "variants-per-student": "true" if per_student else ""})


class TestVariantSetting:
    def test_front_matter_round_trip(self):
        quiz = make_test_quiz()
        assert quiz.settings.variants_per_student is True
        text = build_quiz_file(quiz.settings, quiz.body)
        assert "variants-per-student: true" in text
        assert parse_quiz(text).settings.variants_per_student is True

    def test_off_by_default_and_not_written(self):
        quiz = make_test_quiz(per_student=False)
        assert quiz.settings.variants_per_student is False
        assert "variants-per-student" not in build_quiz_file(quiz.settings, quiz.body)


@pytest.mark.anyio
class TestVariantsPerStudent:
    @pytest.fixture
    async def run(self, manager, recorder):
        recorder.roster = roster_of(*[f"s{i}" for i in range(30)], read_at=0)
        run = await manager.open("os", {}, "kr1", make_test_quiz())
        for i in range(30):
            await manager.join(run, f"s{i}")
        await manager.start(run)
        return run

    async def test_stable_and_different(self, run):
        indices = [run.variant_index(0, f"s{i}") for i in range(30)]
        assert indices == [run.variant_index(0, f"S{i}") for i in range(30)]   # same after reconnect
        assert len(set(indices)) == 3                                          # neighbours differ
        assert {run.variant_index(1, f"s{i}") for i in range(30)} == {0}       # one variant - shared

    async def test_student_sees_own_variant(self, run):
        for i in range(30):
            login = f"s{i}"
            snap = run.student_snapshot(login, 0)
            assert snap["text"] == run.variant(0, login).text
            assert "correct" not in snap

    async def test_answer_checked_against_own_variant(self, manager, run):
        results = {}
        for i in range(30):
            login = f"s{i}"
            results[login] = await manager.answer(run, login, 0, run.variant(0, login).correct)
        assert all(results.values())
        await manager.reveal_if_due(run, 0, force=True)
        for i in range(30):
            assert run.student_snapshot(f"s{i}", 0)["answered_correctly"] is True

    async def test_projector_shows_no_text_and_stats_by_variant(self, manager, run):
        snap = run.projector_snapshot(0)
        assert snap["variants_per_student"] is True
        assert "text" not in snap and "options" not in snap
        assert snap["label"] == "Вопрос 1"
        await manager.answer(run, "s0", 0, run.variant(0, "s0").correct)
        await manager.reveal_if_due(run, 0, force=True)
        by_variant = run.projector_snapshot(0)["by_variant"]
        assert [v["label"] for v in by_variant] == ["Вариант А", "Вариант Б", "Вариант В"]
        assert sum(v["answered"] for v in by_variant) == 1
        assert sum(v["correct"] for v in by_variant) == 1
        assert "correct" not in run.projector_snapshot(0)

    async def test_shared_question_still_shown_on_projector(self, manager, run):
        await manager.reveal_if_due(run, 0, force=True)
        await manager.next(run)
        snap = run.projector_snapshot(0)
        assert snap["text"] == "Общий второй?"

    async def test_log_records_variant(self, manager, run):
        await manager.answer(run, "s1", 0, 0)
        lines = [json.loads(l) for l in open(run.log.path, encoding="utf-8")]
        answer = [l for l in lines if l["event"] == "answer"][0]
        assert answer["variant"] == run.variant(0, "s1").label
        assert lines[0]["variants"] == "per-student"


def test_calculator_setting_upload_edit_and_file(client, env):
    as_teacher(client)
    response = upload(client, calculator="on")
    assert response.status_code == 201 and response.json()["calculator"] is True
    stored = (env / "quizzes" / "os" / "lecture-5.md").read_text(encoding="utf-8")
    assert "calculator: true" in stored
    assert client.get("/admin/courses/os/quizzes").json()[0]["calculator"] is True
    form = {"title": "Квиз 5", "short-name": "К5", "max-points": "2", "seconds-per-question": 20,
            "reveal-seconds": 10, "version": response.json()["version"]}
    edited = client.put("/admin/courses/os/quizzes/lecture-5", json=form)
    assert edited.status_code == 200 and edited.json()["calculator"] is False
    assert "calculator" not in (env / "quizzes" / "os" / "lecture-5.md").read_text(encoding="utf-8")
    edited = client.put("/admin/courses/os/quizzes/lecture-5", json={**form, "version": edited.json()["version"],
                                                                     "calculator": True})
    assert edited.json()["calculator"] is True


def test_upload_with_variants_per_student(client):
    as_teacher(client)
    response = upload(client, name="kr1.md", text=BANK3, title="КР1", **{"variants-per-student": "on"})
    assert response.status_code == 201
    assert response.json()["variants_per_student"] is True
    assert response.json()["max_variants"] == 3


# ---------------------------------------------------------------------------
# Recovery after a backend restart: runs rebuilt from the answer log
# ---------------------------------------------------------------------------


@pytest.mark.anyio
class TestRecovery:
    @pytest.fixture
    def restart(self, recorder, clock, tmp_path):
        """A new manager on the same log directory - what a restarted backend gets."""
        def make():
            return QuizRunManager(recorder.read, recorder.write, log_dir=str(tmp_path / "logs"), clock=clock)
        return make

    async def course(self, course_id):
        return {"name": course_id}

    def loader(self, course_id):
        return {"name": course_id.upper(), "google": {"spreadsheet": "s"}}

    async def test_continues_mid_question(self, manager, restart, clock):
        run = await manager.open("os", {"name": "ОС"}, "k5", make_quiz())
        for login in ("alice", "Bob"):
            await manager.join(run, login)
        await manager.start(run)
        clock.now += 3
        await manager.answer(run, "alice", 0, run.variant(0).correct)

        new = restart()
        (recovered,) = await new.recover(self.loader)
        assert (recovered.run_id, recovered.code) == (run.run_id, run.code)
        assert new.by_student_code(run.code) is recovered
        assert (recovered.state, recovered.question_index) == ("question", 0)
        assert recovered.deadline == run.deadline
        assert recovered.participants["alice"].answers == {0: run.variant(0).correct}
        assert recovered.participants["alice"].correct == {0}
        assert recovered.variant(0).text == run.variant(0).text

        # The quiz goes on: Bob answers, the first answer of alice stays final
        await new.answer(recovered, "Bob", 0, 1)
        with pytest.raises(QuizRunError) as e:
            await new.answer(recovered, "alice", 0, 1)
        assert e.value.code == "ALREADY_ANSWERED"
        await new.reveal_if_due(recovered, 0, force=True)
        await new.next(recovered)
        assert recovered.question_index == 1

    async def test_deadline_passed_during_restart_reveals(self, manager, restart, clock):
        run = await manager.open("os", {}, "k5", make_quiz(seconds=10))
        await manager.start(run)
        clock.now += 60
        (recovered,) = await restart().recover(self.loader)
        assert recovered.state == "reveal"

    async def test_finished_but_not_written_is_written(self, manager, restart, recorder, clock):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.answer(run, "alice", 0, run.variant(0).correct)
        # finish logged, but the process dies before the write
        async with manager.lock:
            manager._cancel_timer(run)
            run.state = "finished"
            run.ended_at = clock.now
            run.log.write("finish", asked=1, scores={})
        assert recorder.writes == []

        new = restart()
        (recovered,) = await new.recover(self.loader)
        await settle()
        assert recorder.writes == [{"4431": [("alice", "1")]}]
        assert recovered.write_report["4431"]["written"] == ["alice"]

    async def test_new_joins_reread_the_roster(self, manager, restart, recorder):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        new = restart()
        (recovered,) = await new.recover(self.loader)
        reads = recorder.reads
        await new.join(recovered, "carol")      # was not a participant before the restart
        assert recorder.reads == reads + 1

    async def test_per_student_variants_survive(self, manager, restart, recorder):
        recorder.roster = roster_of(*[f"s{i}" for i in range(10)], read_at=0)
        run = await manager.open("os", {}, "kr1", make_test_quiz())
        await manager.start(run)
        (recovered,) = await restart().recover(self.loader)
        assert [recovered.variant_index(0, f"s{i}") for i in range(10)] == \
               [run.variant_index(0, f"s{i}") for i in range(10)]

    async def test_quiz_text_is_taken_from_the_log(self, manager, restart):
        run = await manager.open("os", {}, "k5", make_quiz())
        (recovered,) = await restart().recover(self.loader)
        assert recovered.quiz.settings == run.quiz.settings
        assert [q.label for q in recovered.quiz.questions] == [q.label for q in run.quiz.questions]

    async def test_ended_runs(self, manager, restart, clock):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.finish(run)
        await settle()
        # Within the hour: back read-only, the score is still shown
        (recovered,) = await restart().recover(self.loader)
        assert recovered.state == "finished"
        assert recovered.student_snapshot("alice", clock.now)["score"] == "0"
        # Long over and written: not recovered at all
        clock.now += 2 * 3600
        assert await restart().recover(self.loader) == []

    async def test_cancelled_run_does_not_block_course(self, manager, restart):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.cancel(run)
        new = restart()
        await new.recover(self.loader)
        await new.open("os", {}, "k5", make_quiz())     # no 409

    async def test_broken_line_skipped_and_no_duplicates(self, manager, restart):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        with open(run.log.path, "a", encoding="utf-8") as f:
            f.write("{not json\n")
        new = restart()
        (recovered,) = await new.recover(self.loader)
        assert "alice" in recovered.participants
        assert await new.recover(self.loader) == []     # already there


# ---------------------------------------------------------------------------
# "In the room only": question on the projector, changing QR, early join only
# ---------------------------------------------------------------------------


@pytest.mark.anyio
class TestInRoom:
    @pytest.fixture
    async def run(self, manager):
        return await manager.open("os", {}, "k5", make_quiz(), in_room=True)

    async def test_join_closes_after_first_question(self, manager, run):
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.join(run, "Bob")                          # still question 1 - allowed
        await manager.reveal_if_due(run, 0, force=True)
        with pytest.raises(QuizRunError) as e:
            await manager.join(run, "carol")
        assert e.value.code == "JOIN_CLOSED"
        # Already joined students reconnect at any time
        assert (await manager.join(run, "alice")).entry.login == "alice"

    async def test_question_only_on_projector_answers_shuffled_on_phone(self, manager, run):
        await manager.join(run, "alice")
        await manager.start(run)
        student = run.student_snapshot("alice", 0)
        assert "text" not in student and student["in_room"] is True
        assert [o["id"] for o in student["options"]] == run.option_order("alice", 0)
        assert student["options"][0]["text"]                     # answers are on the phone
        projector = run.projector_snapshot(0)
        assert projector["text"] == run.variant(0).text
        assert "options" not in projector                        # not on the projector...
        await manager.reveal_if_due(run, 0, force=True)
        projector = run.projector_snapshot(0)
        assert len(projector["options"]) == 4 and "distribution" in projector   # ...until reveal

    async def test_off_by_default(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        await manager.join(run, "Bob")                           # late join is fine
        assert "text" in run.student_snapshot("alice", 0)

    async def test_incompatible_with_variants_per_student(self, manager):
        with pytest.raises(QuizRunError) as e:
            await manager.open("os", {}, "kr1", make_test_quiz(), in_room=True)
        assert (e.value.code, e.value.status) == ("IN_ROOM_WITH_VARIANTS", 400)

    async def test_survives_restart(self, manager, run, recorder, clock, tmp_path):
        new = QuizRunManager(recorder.read, recorder.write, log_dir=str(tmp_path / "logs"), clock=clock)
        (recovered,) = await new.recover(lambda c: {})
        assert recovered.in_room is True


class TestInRoomHttp:
    @pytest.fixture
    def opened(self, client):
        as_teacher(client)
        assert upload(client).status_code == 201
        response = client.post("/admin/courses/os/quizzes/lecture-5/runs", json={"in_room": True})
        assert response.status_code == 201
        return response.json()

    def test_plain_link_and_join_without_qr(self, client, opened):
        run = main_module.QUIZ_RUNS.get(opened["run_id"])
        assert opened["in_room"] is True and opened["link"] == f"http://public/q/{run.code}"
        client.cookies.clear()
        info = client.get(f"/quiz/{run.code}").json()
        assert info["in_room"] is True and info["join_open"] is True and "entry_ok" not in info
        as_student(client, "alice")
        assert client.post(f"/quiz/{run.code}/join").status_code == 200

    def test_variants_quiz_refused(self, client):
        as_teacher(client)
        assert upload(client, name="kr1.md", text=BANK3, title="КР1",
                      **{"variants-per-student": "on"}).status_code == 201
        response = client.post("/admin/courses/os/quizzes/kr1/runs", json={"in_room": True})
        assert response.status_code == 400 and response.json()["detail"] == "IN_ROOM_WITH_VARIANTS"

    def test_open_without_body_still_works(self, client):
        as_teacher(client)
        upload(client)
        response = client.post("/admin/courses/os/quizzes/lecture-5/runs")
        assert response.status_code == 201 and response.json()["in_room"] is False
        assert "?t=" not in response.json()["link"]


class TestDateColumns:
    """The API returns a date header as displayed: `03.11` when the format hides the year."""

    VALUES = [
        ["", "", "", "Посещаемость лекций", "", "", "GitHub"],
        ["", "Ф.И.О.", "ЛР0", "03.11", "10.11", "1.12", ""],
    ]

    @pytest.mark.parametrize("name,col", [
        ("03.11.2026", 4), ("03.11", 4), ("3.11.2026", 4), ("2026-11-03", 4), ("03/11/26", 4),
        ("01.12.2026", 6), ("10.11", 5),
        ("04.11.2026", None), ("ЛР0", 3),
    ])
    def test_match(self, name, col):
        from grading.quiz_runs import quiz_column
        assert quiz_column(self.VALUES, name) == col

    def test_exact_text_wins(self):
        from grading.quiz_runs import quiz_column
        values = [[], ["03.11", "03.11.2026"]]
        assert quiz_column(values, "03.11.2026") == 2

    def test_years_must_agree_when_both_given(self):
        from grading.quiz_runs import quiz_column
        assert quiz_column([[], ["03.11.2025"]], "03.11.2026") is None

    def test_parse(self):
        from grading.quiz_runs import parse_date_label
        assert parse_date_label("03.11.2026") == (3, 11, 2026)
        assert parse_date_label("3.11") == (3, 11, None)
        assert parse_date_label("ЛР1") is None
        assert parse_date_label("31.13") is None


# ---------------------------------------------------------------------------
# Auto-advance after reveal, ending a question early, pause; editing a quiz
# ---------------------------------------------------------------------------


@pytest.mark.anyio
class TestPacing:
    async def test_reveal_seconds_setting(self):
        assert make_quiz().settings.reveal_seconds == 10
        quiz = parse_quiz(BANK, {"short-name": "К5", "max-points": 1, "reveal-seconds": 0})
        assert quiz.settings.reveal_seconds == 0
        text = build_quiz_file(quiz.settings, quiz.body)
        assert "reveal-seconds: 0" in text
        assert "reveal-seconds" not in build_quiz_file(make_quiz().settings, BANK)   # default not written
        with pytest.raises(Exception):
            parse_quiz(BANK, {"short-name": "К5", "max-points": 1, "reveal-seconds": 500})

    async def test_auto_advance_after_reveal(self, manager, clock):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        assert run.next_at == clock.now + 10
        assert run.projector_snapshot(clock.now)["next_in_ms"] == 10000
        task = run.advance_task
        task.cancel()                                  # don't wait 10 real seconds
        await manager._advance_later(run, 0, 0)
        assert (run.state, run.question_index) == ("question", 1)
        assert run.projector_snapshot(clock.now)["next_in_ms"] is None

    async def test_auto_advance_after_last_question_finishes(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        await manager.next(run)
        await manager.reveal_if_due(run, 1, force=True)
        run.advance_task.cancel()
        await manager._advance_later(run, 1, 0)
        assert run.state == "finished"

    async def test_stale_advance_does_nothing(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        await manager.next(run)                        # teacher pressed "Дальше" first
        await manager._advance_later(run, 0, 0)        # the old timer fires
        assert (run.state, run.question_index) == ("question", 1)

    async def test_zero_means_manual(self, manager):
        quiz = parse_quiz(BANK, {"short-name": "К5", "max-points": 1, "reveal-seconds": 0})
        run = await manager.open("os", {}, "k5", quiz)
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        assert run.next_at is None and run.advance_task is None

    async def test_end_question_early(self, manager, clock):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.join(run, "alice")
        await manager.join(run, "Bob")
        await manager.start(run)
        await manager.answer(run, "alice", 0, run.variant(0).correct)
        clock.now += 5                                  # well before the 20 s deadline
        await manager.end_question(run)
        assert run.state == "reveal"
        with pytest.raises(QuizRunError) as e:
            await manager.answer(run, "Bob", 0, 0)
        assert e.value.code == "TOO_LATE"
        with pytest.raises(QuizRunError):
            await manager.end_question(run)             # not in a question any more

    async def test_refused_answers_are_logged_with_reason(self, manager, clock, recorder, tmp_path):
        # A number the server did not take, a tap after the deadline, a second
        # answer, an answer to a question no longer asked - all in the log for
        # regrading, none counted by replay.
        run = await manager.open("os", {}, "k6", make_typed_quiz())
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        await manager.next(run)                                   # question 2 - number
        with pytest.raises(QuizRunError):
            await manager.answer(run, "alice", 1, value="минус 5")
        assert await manager.answer(run, "alice", 1, value="0.667") is True
        with pytest.raises(QuizRunError):
            await manager.answer(run, "alice", 1, value="0.7")
        with pytest.raises(QuizRunError):
            await manager.answer(run, "alice", 99, value="1")     # out of range: logged, no crash
        await manager.reveal_if_due(run, 1, force=True)
        with pytest.raises(QuizRunError):
            await manager.answer(run, "alice", 1, value="1")
        await manager.next(run)
        with pytest.raises(QuizRunError):
            await manager.answer(run, "alice", 1, value="2")      # the next question is on
        lines = [json.loads(l) for l in open(run.log.path, encoding="utf-8")]
        refused = [(l["question"], l.get("value"), l["reason"], l["current"]) for l in lines
                   if l["event"] == "answer" and l["accepted"] is False]
        assert refused == [(1, "минус 5", "BAD_NUMBER", 1), (1, "0.7", "ALREADY_ANSWERED", 1),
                           (99, "1", "WRONG_QUESTION", 1), (1, "1", "TOO_LATE", 1), (1, "2", "WRONG_QUESTION", 2)]
        assert all(l["login"] == "alice" for l in lines if l["event"] == "answer")
        restarted = QuizRunManager(recorder.read, recorder.write, log_dir=str(tmp_path / "logs"), clock=clock)
        (recovered,) = await restarted.recover(lambda course_id: {"name": course_id, "google": {"spreadsheet": "s"}})
        assert recovered.participants["alice"].answers == {1: "0.667"}

    async def test_hold(self, manager):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.start(run)
        with pytest.raises(QuizRunError):
            await manager.hold(run)                     # nothing to hold during a question
        await manager.reveal_if_due(run, 0, force=True)
        await manager.hold(run)
        assert run.next_at is None
        await manager._advance_later(run, 0, 0)         # a timer that slipped through does nothing
        assert run.state == "reveal"
        await manager.next(run)
        assert run.question_index == 1

    async def test_recovered_reveal_advances(self, manager, recorder, clock, tmp_path):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        run.advance_task.cancel()
        clock.now += 60                                 # restarted long after next_at
        new = QuizRunManager(recorder.read, recorder.write, log_dir=str(tmp_path / "logs"), clock=clock)
        (recovered,) = await new.recover(lambda c: {})
        await asyncio.sleep(0.01)
        assert (recovered.state, recovered.question_index) == ("question", 1)

    async def test_recovered_hold_stays(self, manager, recorder, clock, tmp_path):
        run = await manager.open("os", {}, "k5", make_quiz())
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        await manager.hold(run)
        clock.now += 60
        new = QuizRunManager(recorder.read, recorder.write, log_dir=str(tmp_path / "logs"), clock=clock)
        (recovered,) = await new.recover(lambda c: {})
        await asyncio.sleep(0.01)
        assert recovered.state == "reveal" and recovered.next_at is None


class TestPacingHttp:
    def test_end_question_and_hold(self, client):
        as_teacher(client)
        upload(client)
        run_id = client.post("/admin/courses/os/quizzes/lecture-5/runs").json()["run_id"]
        client.post(f"/admin/quiz-runs/{run_id}/start")
        snap = client.post(f"/admin/quiz-runs/{run_id}/end-question").json()
        assert snap["state"] == "reveal" and snap["next_in_ms"] == 10000
        snap = client.post(f"/admin/quiz-runs/{run_id}/hold").json()
        assert snap["next_in_ms"] is None
        assert client.post(f"/admin/quiz-runs/{run_id}/hold").status_code == 200   # idempotent in reveal


class TestEditQuiz:
    def form(self, version, **changes):
        return {"title": "Квиз 5", "short-name": "К5", "max-points": "2", "seconds-per-question": 20,
                "reveal-seconds": 10, "variants-per-student": False, "version": version, **changes}

    def test_change_column_keeps_questions(self, client, env):
        as_teacher(client)
        version = upload(client).json()["version"]
        response = client.put("/admin/courses/os/quizzes/lecture-5", json=self.form(version, **{"short-name": "03.11"}))
        assert response.status_code == 200
        assert response.json()["short_name"] == "03.11" and response.json()["version"] != version
        stored = (env / "quizzes" / "os" / "lecture-5.md").read_text(encoding="utf-8")
        assert "short-name: '03.11'" in stored
        assert "### Вопрос 1, 50%" in stored and stored.count("---\n") == 2
        assert client.get("/admin/courses/os/quizzes").json()[0]["short_name"] == "03.11"

    def test_stale_version_is_409(self, client):
        as_teacher(client)
        version = upload(client).json()["version"]
        assert client.put("/admin/courses/os/quizzes/lecture-5", json=self.form(version, title="A")).status_code == 200
        response = client.put("/admin/courses/os/quizzes/lecture-5", json=self.form(version, title="B"))
        assert response.status_code == 409

    def test_invalid_values(self, client):
        as_teacher(client)
        version = upload(client).json()["version"]
        response = client.put("/admin/courses/os/quizzes/lecture-5", json=self.form(version, **{"max-points": "0"}))
        assert response.status_code == 400 and response.json()["errors"]

    def test_foreign_course(self, client):
        as_teacher(client)
        response = client.put("/admin/courses/ml/quizzes/x", json=self.form("v"))
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# Leaderboard: points first, then less time on correct answers; logins only
# ---------------------------------------------------------------------------


@pytest.mark.anyio
class TestLeaderboard:
    @pytest.fixture
    async def run(self, manager, recorder):
        recorder.roster = roster_of("alice", "bob", "carol", "dave", read_at=0)
        run = await manager.open("os", {"name": "ОС"}, "k5", make_quiz())
        for login in ("alice", "bob", "carol", "dave"):
            await manager.join(run, login)
        return run

    async def answer_at(self, manager, run, clock, login, q, correct, after):
        start = run.deadline - run.quiz.settings.seconds_per_question
        clock.now = start + after
        option = run.variant(q, login).correct if correct else (run.variant(q, login).correct + 1) % 4
        await manager.answer(run, login, q, option)

    async def test_points_first_then_speed(self, manager, run, clock):
        await manager.start(run)
        await self.answer_at(manager, run, clock, "alice", 0, True, 8)
        await self.answer_at(manager, run, clock, "bob", 0, True, 3)      # faster than alice
        await self.answer_at(manager, run, clock, "carol", 0, False, 1)   # fastest but wrong
        await manager.reveal_if_due(run, 0, force=True)
        board = run.projector_snapshot(clock.now)["leaderboard"]
        # carol and dave have no points - not on the board (their places on the phone stay)
        assert [(r["place"], r["name"]) for r in board] == [(1, "bob"), (2, "alice")]
        assert board[0]["points"] == "1" and board[0]["seconds"] == 3.0
        assert run.projector_snapshot(clock.now)["fastest"] == {"name": "bob", "seconds": 3.0}

        await manager.next(run)
        await self.answer_at(manager, run, clock, "alice", 1, True, 2)
        await manager.finish(run)
        final = run.projector_snapshot(clock.now)["leaderboard"]
        # alice: 2 correct beats bob's 1 correct however fast he was
        assert [r["name"] for r in final[:2]] == ["alice", "bob"]
        assert final[0]["points"] == "2" and final[0]["seconds"] == 10.0

    async def test_places_on_phones(self, manager, run, clock):
        await manager.start(run)
        await self.answer_at(manager, run, clock, "bob", 0, True, 3)
        snap = run.student_snapshot("bob", clock.now)
        assert "place" not in snap                     # not during the question
        await manager.reveal_if_due(run, 0, force=True)
        assert (run.student_snapshot("bob", clock.now)["place"], run.student_snapshot("bob", clock.now)["of"]) == (1, 4)
        assert run.student_snapshot("dave", clock.now)["place"] == 2

    async def test_hidden_keeps_place_without_login(self, manager, run, clock):
        await manager.set_hidden(run, "bob", True)
        await manager.start(run)
        await self.answer_at(manager, run, clock, "bob", 0, True, 3)
        await manager.reveal_if_due(run, 0, force=True)
        snap = run.projector_snapshot(clock.now)
        assert snap["leaderboard"][0] == {"place": 1, "name": None, "points": "1", "seconds": 3.0}
        assert snap["fastest"]["name"] is None
        assert "bob" not in json.dumps(snap)
        assert run.student_snapshot("bob", clock.now)["hidden"] is True

    async def test_never_names_from_the_sheet(self, manager, run, clock):
        await manager.start(run)
        await self.answer_at(manager, run, clock, "alice", 0, True, 3)
        await manager.reveal_if_due(run, 0, force=True)
        assert "Студент" not in json.dumps(run.projector_snapshot(clock.now), ensure_ascii=False)

    async def test_lobby_names_newest_first(self, manager, run):
        assert run.projector_snapshot(0)["joined_names"][:2] == ["dave", "carol"]

    async def test_leaderboard_off(self, manager, recorder, clock):
        run = await manager.open("ml", {}, "k5", make_quiz(), leaderboard=False)
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        assert "leaderboard" not in run.projector_snapshot(clock.now)
        assert "place" not in run.student_snapshot("alice", clock.now)

    async def test_hidden_on_join_and_recovery(self, manager, recorder, clock, tmp_path):
        recorder.roster = roster_of("alice", "eve", read_at=0)
        run = await manager.open("ml", {}, "k5", make_quiz())
        await manager.join(run, "eve", hidden=True)
        await manager.join(run, "alice")
        await manager.start(run)
        clock.now += 4
        await manager.answer(run, "alice", 0, run.variant(0).correct)
        new = QuizRunManager(recorder.read, recorder.write, log_dir=str(tmp_path / "logs"), clock=clock)
        recovered = {r.course_id: r for r in await new.recover(lambda c: {})}["ml"]
        assert recovered.participants["eve"].hidden is True
        assert recovered.participants["alice"].answer_seconds[0] == pytest.approx(4.0)
        assert recovered.leaderboard is True


class TestLeaderboardHttp:
    def test_join_hidden_and_toggle(self, client):
        as_teacher(client)
        upload(client)
        info = client.post("/admin/courses/os/quizzes/lecture-5/runs", json={"leaderboard": True}).json()
        run = main_module.QUIZ_RUNS.get(info["run_id"])
        client.cookies.clear()
        as_student(client, "alice")
        assert client.post(f"/quiz/{run.code}/join", json={"hidden": True}).status_code == 200
        assert run.participants["alice"].hidden is True
        assert client.post(f"/quiz/{run.code}/visibility", json={"hidden": False}).json() == {"hidden": False}
        assert run.participants["alice"].hidden is False
        assert client.post(f"/quiz/{run.code}/join").status_code == 200         # no body is fine too

    def test_open_without_leaderboard(self, client):
        as_teacher(client)
        upload(client)
        info = client.post("/admin/courses/os/quizzes/lecture-5/runs", json={"leaderboard": False}).json()
        assert main_module.QUIZ_RUNS.get(info["run_id"]).leaderboard is False


# ---------------------------------------------------------------------------
# Question kinds (docs/QUIZ_QUESTION_TYPES_PLAN.md): multiple choice, number, text
# ---------------------------------------------------------------------------

TYPED_BANK = """# Типы

### Вопрос 1 — множественный, 25%
Какие?
- a ✓
- b ✓
- c
- d

### Вопрос 2 — число, 25%, 60 с
Сколько?
- 2/3 ≈ **0.667** ✓

### Вопрос 3 — термин, 25%
Как называется?
- **зомби** ✓
- zombie ✓

### Вопрос 4 — одиночный, 25%
Один?
- a
- b ✓
- c
- d
"""


def make_typed_quiz():
    return parse_quiz(TYPED_BANK, {"short-name": "К6", "max-points": 4, "seconds-per-question": 20})


@pytest.mark.anyio
class TestQuestionKinds:
    @pytest.fixture
    async def run(self, manager):
        run = await manager.open("os", {}, "k6", make_typed_quiz())
        for login in ("alice", "Bob", "carol"):
            await manager.join(run, login)
        await manager.start(run)
        return run

    async def test_multiple_choice_partial_and_distribution(self, manager, run, clock):
        assert await manager.answer(run, "alice", 0, options=[1, 0]) is True
        assert await manager.answer(run, "Bob", 0, options=[0]) is False
        assert await manager.answer(run, "carol", 0, options=[0, 2]) is False
        student = run.student_snapshot("Bob", clock.now)
        assert student["kind"] == "multiple" and len(student["options"]) == 4
        assert "correct" not in student and student["answer"] == [0]
        await manager.reveal_if_due(run, 0, force=True)
        student = run.student_snapshot("Bob", clock.now)
        assert student["correct"] == [0, 1] and student["credit"] == 0.5
        assert student["answered_correctly"] is False
        projector = run.projector_snapshot(clock.now)
        assert projector["distribution"] == [3, 1, 1, 0] and projector["correct"] == [0, 1]
        assert run.participants["bob"].credit == {0: 0.5}
        assert run.score_of(run.participants["bob"]) == 0.5
        # Partial points count in the standings
        assert [p.entry.login for _, p, _, _ in run.ranking()] == ["alice", "Bob", "carol"]

    async def test_number_has_own_time_and_tolerance(self, manager, run, clock):
        await manager.reveal_if_due(run, 0, force=True)
        await manager.next(run)
        assert run.deadline == clock.now + 60
        student = run.student_snapshot("alice", clock.now)
        assert student["kind"] == "number" and "options" not in student
        assert student["precision"] == {"decimals": 3} and student["seconds"] == 60
        clock.now += 50  # past the quiz's 20 s, within the question's 60 s
        with pytest.raises(QuizRunError) as e:
            await manager.answer(run, "alice", 1, value="2/3")
        assert e.value.code == "BAD_NUMBER"
        assert await manager.answer(run, "alice", 1, value="0,6667") is True  # the attempt was not spent
        assert await manager.answer(run, "Bob", 1, value="0.67") is False
        assert await manager.answer(run, "carol", 1, value="0,670") is False
        await manager.reveal_if_due(run, 1, force=True)
        projector = run.projector_snapshot(clock.now)
        assert projector["correct"] == "0.667" and projector["right"] == 1
        assert projector["wrong_numbers"] == [{"value": "0.67", "count": 2}]
        assert "options" not in projector

    async def test_text_answers_not_on_projector(self, manager, run, clock):
        for i in range(2):
            await manager.reveal_if_due(run, i, force=True)
            await manager.next(run)
        assert await manager.answer(run, "alice", 2, value="Zombie.") is True
        assert await manager.answer(run, "Bob", 2, value="что-то") is False
        await manager.reveal_if_due(run, 2, force=True)
        projector = run.projector_snapshot(clock.now)
        assert projector["correct"] == "зомби" and projector["right"] == 1
        assert "что-то" not in json.dumps(projector, ensure_ascii=False)
        assert run.student_snapshot("Bob", clock.now)["answer"] == "что-то"

    async def test_wrong_field_for_kind(self, manager, run):
        for kwargs in ({"option": 0}, {"value": "a"}, {"options": [7]}):
            with pytest.raises(QuizRunError) as e:
                await manager.answer(run, "alice", 0, **kwargs)
            assert e.value.code == "WRONG_OPTION" and e.value.status == 400
        assert await manager.answer(run, "alice", 0, options=[0, 1]) is True

    async def test_recovery_keeps_typed_answers_and_shares(self, manager, run, recorder, clock, tmp_path):
        await manager.answer(run, "Bob", 0, options=[0])
        await manager.reveal_if_due(run, 0, force=True)
        await manager.next(run)
        clock.now += 30
        await manager.answer(run, "alice", 1, value="0.667")
        new = QuizRunManager(recorder.read, recorder.write, log_dir=str(tmp_path / "logs"), clock=clock)
        (recovered,) = await new.recover(lambda c: {"name": c})
        assert recovered.deadline == run.deadline
        assert recovered.participants["bob"].answers == {0: [0]}
        assert recovered.participants["bob"].credit == {0: 0.5}
        assert recovered.participants["alice"].answers == {1: "0.667"}
        assert recovered.participants["alice"].answer_seconds[1] == 30


EIGHT_BANK = """# Восемь

### Вопрос 1 — восемь вариантов, 50%
Какой?
- o0
- o1
- o2
- o3
- o4
- o5
- o6
- o7 ✓

### Вопрос 2 — да или нет, 50%
Верно?
- да ✓
- нет
"""


@pytest.mark.anyio
async def test_eight_and_two_options(manager, clock):
    quiz = parse_quiz(EIGHT_BANK, {"short-name": "К8", "max-points": 2, "seconds-per-question": 20})
    run = await manager.open("os2", {}, "k8", quiz)
    await manager.join(run, "alice")
    await manager.join(run, "Bob")
    await manager.start(run)
    student = run.student_snapshot("alice", clock.now)
    assert sorted(o["id"] for o in student["options"]) == list(range(8))
    assert await manager.answer(run, "alice", 0, option=7) is True
    assert await manager.answer(run, "Bob", 0, option=3) is False
    await manager.reveal_if_due(run, 0, force=True)
    projector = run.projector_snapshot(clock.now)
    assert [o["letter"] for o in projector["options"]] == list("ABCDEFGH")
    assert projector["correct"] == 7 and projector["distribution"] == [0, 0, 0, 1, 0, 0, 0, 1]
    await manager.next(run)
    assert len(run.student_snapshot("Bob", clock.now)["options"]) == 2
    assert await manager.answer(run, "Bob", 1, option=1) is False
    with pytest.raises(QuizRunError) as e:
        await manager.answer(run, "alice", 1, option=2)
    assert e.value.code == "WRONG_OPTION"


POOL_BANK = """# Пул

### Тема 1, ×3
""" + "".join(f"**Вопрос {n}:** Q{n}?\n- a ✓\n- b\n- c\n- d\n" for n in range(1, 6)) + """
### Тема 2
Один?
- a ✓
- b
- c
- d
"""


def make_pool_quiz(per_student):
    return parse_quiz(POOL_BANK, {"short-name": "К7", "max-points": 4, "variants-per-student": per_student})


@pytest.mark.anyio
class TestPools:
    async def test_shared_run_asks_different_questions_of_the_pool(self, manager):
        for _ in range(10):
            run = await manager.open("os1", {}, "k7", make_pool_quiz(False))
            assert len(set(run.variant_choice[:3])) == 3
            await manager.cancel(run)

    async def test_each_student_gets_own_different_questions(self, manager, recorder, clock):
        logins = [f"s{n}" for n in range(30)]
        recorder.roster = roster_of(*logins, read_at=clock.now)
        run = await manager.open("os1", {}, "k7", make_pool_quiz(True))
        sets = set()
        for login in logins:
            picked = [run.variant_index(i, login) for i in range(3)]
            assert len(set(picked)) == 3, picked
            assert picked == [run.variant_index(i, login.upper()) for i in range(3)]  # stable
            sets.add(tuple(picked))
        assert len(sets) > 10
        assert run.projector_snapshot(clock.now)["total"] == 4


# ---------------------------------------------------------------------------
# Leaving the page during a question; teacher-only results


@pytest.mark.anyio
class TestAway:
    @pytest.fixture
    async def run(self, manager):
        run = await manager.open("os", {}, "lecture-5", make_quiz())
        for login in ("alice", "Bob"):
            await manager.join(run, login)
        return run

    async def test_comment_text_goes_to_the_writer(self, manager, run, clock, recorder):
        await manager.start(run)
        clock.now += 2
        await manager.focus(run, "Bob", True)
        clock.now += 6.4
        await manager.focus(run, "Bob", False)
        await manager.finish(run)
        await settle()
        assert set(recorder.comments) == {"Bob"}
        assert recorder.comments["Bob"].endswith("- В1: 1× 6 с. Всего 1×, 6 с.")
        assert run.write_report["4431"]["comments"] == 0  # the fake writer adds none

    async def test_counts_only_during_an_unanswered_question(self, manager, run, clock):
        await manager.focus(run, "alice", True)        # lobby - not counted
        await manager.focus(run, "alice", False)
        await manager.start(run)
        clock.now += 2
        await manager.focus(run, "alice", True)
        clock.now += 5
        await manager.focus(run, "alice", False)
        await manager.focus(run, "alice", True)        # second time, closed by the answer
        clock.now += 1
        await manager.answer(run, "alice", 0, run.variant(0).correct)
        await manager.focus(run, "alice", True)        # after the answer - not counted
        clock.now += 3
        await manager.focus(run, "alice", False)
        alice = run.participants["alice"]
        assert alice.away_count == {0: 2} and alice.away_seconds == {0: 6.0}
        assert "away" not in json.dumps(run.student_snapshot("alice", clock.now))
        assert "away" not in json.dumps(run.projector_snapshot(clock.now))

    async def test_away_close_closes_the_question(self, manager, clock, tmp_path):
        run = await manager.open("os", {}, "lecture-5", make_quiz(), away_close=True)
        for login in ("alice", "Bob", "carol"):
            await manager.join(run, login)
        assert run.student_snapshot("alice", clock.now)["focus_rule"] is True
        await manager.start(run)
        right = run.variant(0).correct
        # Short trips add up: 1.5 + 1.6 s >= 3 s closes the question
        for seconds in (1.5, 1.6):
            await manager.focus(run, "Bob", True)
            clock.now += seconds
            await manager.focus(run, "Bob", False)
        version = run.version
        assert run.student_snapshot("Bob", clock.now)["closed"] is True
        with pytest.raises(QuizRunError) as e:
            await manager.answer(run, "Bob", 0, right)
        assert e.value.code == "AWAY_CLOSED" and run.version > version
        # Under the threshold - the answer counts
        await manager.focus(run, "alice", True)
        clock.now += 2.5
        await manager.focus(run, "alice", False)
        assert "closed" not in run.student_snapshot("alice", clock.now)
        assert await manager.answer(run, "alice", 0, right) is True
        # Still away when answering (the return was not received): counted up to the answer
        await manager.focus(run, "carol", True)
        clock.now += 4
        with pytest.raises(QuizRunError):
            await manager.answer(run, "carol", 0, right)
        # The next question is open again
        await manager.reveal_if_due(run, 0, force=True)
        await manager.next(run)
        assert "closed" not in run.student_snapshot("Bob", clock.now)
        assert await manager.answer(run, "Bob", 1, run.variant(1).correct) is True
        await manager.finish(run)
        await settle()
        from grading.quiz_results import find_run_log, load_run, results_csv
        past = load_run(find_run_log(str(tmp_path / "logs"), run.run_id)[1])
        assert past.away_close and past.answer_closed(past.participants["bob"], 0)
        assert "закрыт: уход" in results_csv(past)

    async def test_away_close_spares_number_questions(self, manager, clock):
        # A calculation needs the phone's calculator: on a number question leaving is
        # recorded, the answer stays open; the next (choice) question closes as usual.
        run = await manager.open("os", {}, "k6", make_typed_quiz(), away_close=True)
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        await manager.next(run)                      # question 2 - number
        assert run.variant(1).kind == "number" and not run.away_closes(1) and run.away_closes(0)
        await manager.focus(run, "alice", True)
        clock.now += 20
        await manager.focus(run, "alice", False)
        snap = run.student_snapshot("alice", clock.now)
        assert snap["focus_rule"] is True and snap["number_open"] is True and "closed" not in snap
        assert await manager.answer(run, "alice", 1, value="0.667") is True
        alice = run.participants["alice"]
        assert alice.away_count == {1: 1} and alice.away_seconds == {1: 20.0}
        from grading.quiz_results import results_csv
        assert "уход 1× 20,0 с" in results_csv(run)
        await manager.reveal_if_due(run, 1, force=True)
        await manager.next(run)                      # question 3 - text: closes
        await manager.focus(run, "alice", True)
        clock.now += 4
        await manager.focus(run, "alice", False)
        assert run.student_snapshot("alice", clock.now)["closed"] is True

    async def test_number_open_only_with_number_questions(self, manager):
        # The lobby mentions the calculator only when the quiz has a number question
        typed = await manager.open("os1", {}, "k7", make_typed_quiz(), away_close=True)
        assert typed.student_snapshot(None, 0)["number_open"] is True
        plain = await manager.open("os2", {}, "k8", make_quiz(), away_close=True)
        snap = plain.student_snapshot(None, 0)
        assert snap["focus_rule"] is True and "number_open" not in snap
        off = await manager.open("os3", {}, "k9", make_typed_quiz())
        assert "number_open" not in off.student_snapshot(None, 0)

    async def test_calculator_brings_the_rule_back_to_number_questions(self, manager, clock, recorder, tmp_path):
        # With the calculator on the page there is no reason to leave it: number questions close too
        quiz = parse_quiz(TYPED_BANK, {"short-name": "К6", "max-points": 4, "calculator": True})
        assert quiz.settings.calculator is True
        run = await manager.open("os", {}, "k6", quiz, away_close=True)
        await manager.join(run, "alice")
        lobby = run.student_snapshot("alice", clock.now)
        assert lobby["focus_rule"] is True and "number_open" not in lobby
        await manager.start(run)
        assert "calculator" not in run.student_snapshot("alice", clock.now)   # choice question
        await manager.reveal_if_due(run, 0, force=True)
        await manager.next(run)                      # question 2 - number
        assert run.away_closes(1)
        assert run.student_snapshot("alice", clock.now)["calculator"] is True
        await manager.focus(run, "alice", True)
        clock.now += 4
        await manager.focus(run, "alice", False)
        assert run.student_snapshot("alice", clock.now)["closed"] is True
        with pytest.raises(QuizRunError) as e:
            await manager.answer(run, "alice", 1, value="0.667")
        assert e.value.code == "AWAY_CLOSED"
        # The setting is in the logged quiz text: a recovered run keeps it
        restarted = QuizRunManager(recorder.read, recorder.write, log_dir=str(tmp_path / "logs"), clock=clock)
        (recovered,) = await restarted.recover(lambda course_id: {"name": course_id, "google": {"spreadsheet": "s"}})
        assert recovered.quiz.settings.calculator is True and recovered.away_closes(1)

    async def test_calculator_without_away_close(self, manager, clock):
        quiz = parse_quiz(TYPED_BANK, {"short-name": "К6", "max-points": 4, "calculator": True})
        run = await manager.open("os", {}, "k6", quiz)
        await manager.join(run, "alice")
        await manager.start(run)
        await manager.reveal_if_due(run, 0, force=True)
        await manager.next(run)
        snap = run.student_snapshot("alice", clock.now)
        assert snap["calculator"] is True and snap["focus_rule"] is False and not run.away_closes(1)

    async def test_without_away_close_nothing_closes(self, manager, run, clock):
        await manager.start(run)
        await manager.focus(run, "Bob", True)
        clock.now += 10
        await manager.focus(run, "Bob", False)
        assert run.student_snapshot("Bob", clock.now)["focus_rule"] is False
        assert await manager.answer(run, "Bob", 0, run.variant(0).correct) is True

    async def test_absence_closed_by_the_deadline(self, manager, run, clock):
        await manager.start(run)
        clock.now += 15
        await manager.focus(run, "Bob", True)
        clock.now += 100                               # never came back
        await manager.reveal_if_due(run, 0)
        bob = run.participants["bob"]
        assert bob.away_count == {0: 1} and bob.away_seconds == {0: 6.0}  # 20 s + 1 s grace - 15 s
        await manager.focus(run, "Bob", False)        # late return - nothing more
        assert bob.away_count == {0: 1}

    async def test_not_joined(self, manager, run):
        with pytest.raises(QuizRunError) as e:
            await manager.focus(run, "carol", True)
        assert e.value.code == "NOT_JOINED"

    async def test_recovered_and_in_results(self, manager, run, clock, recorder, tmp_path):
        from grading.quiz_results import find_run_log, list_runs, load_run, results_csv
        await manager.start(run)
        clock.now += 3
        await manager.focus(run, "Bob", True)
        clock.now += 4
        await manager.focus(run, "Bob", False)
        await manager.answer(run, "Bob", 0, run.variant(0).correct)
        await manager.finish(run)
        await settle()

        log_dir = str(tmp_path / "logs")
        course_id, path = find_run_log(log_dir, run.run_id)
        assert course_id == "os"
        past = load_run(path)
        bob = past.participants["bob"]
        assert bob.away_count == {0: 1} and bob.away_seconds == {0: 4.0}
        assert bob.answer_seconds[0] == 7.0 and past.state == "finished"

        lines = results_csv(past).lstrip("﻿").splitlines()
        assert lines[0].startswith("Группа;ФИО;GitHub;Баллы;Верно;Отвечено;Среднее время ответа, с;"
                                   "Уходов со страницы;Вне страницы, с;В1;В2")
        bob_row = next(line for line in lines if ";Bob;" in line).split(";")
        assert bob_row[3:9] == ["1", "1 из 1", "1", "7,0", "1", "4,0"]
        assert bob_row[9] == "1 · 7,0 с · уход 1× 4,0 с" and bob_row[10] == ""
        alice_row = next(line for line in lines if ";alice;" in line).split(";")
        assert alice_row[3:9] == ["0", "0 из 1", "0", "", "0", "0,0"] and alice_row[9] == "—"

        runs = list_runs(log_dir, "os", "lecture-5")
        assert [(r["run_id"], r["state"], r["participants"]) for r in runs] == [(run.run_id, "finished", 2)]
        assert list_runs(log_dir, "os", "other") == []
        assert find_run_log(log_dir, "../../etc/passwd") is None


class TestResultsHttp:
    def test_focus_and_results(self, client, run_info):
        code, run_id = run_info["code"], run_info["run_id"]
        teacher_cookie = client.cookies.get("admin_session")
        client.cookies.clear()
        assert client.post(f"/quiz/{code}/focus", json={"away": True}).status_code == 401
        as_student(client, "alice")
        assert client.post(f"/quiz/{code}/focus", json={"away": True}).status_code == 409
        client.post(f"/quiz/{code}/join")
        assert client.post(f"/quiz/{code}/focus", json={"away": True}).json() == {"ok": True}
        # A student cannot download the results
        assert client.get(f"/admin/quiz-runs/{run_id}/results.csv").status_code == 401

        client.cookies.set("admin_session", teacher_cookie)
        client.post(f"/admin/quiz-runs/{run_id}/finish")
        response = client.get(f"/admin/quiz-runs/{run_id}/results.csv")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/csv")
        assert "attachment" in response.headers["content-disposition"]
        assert ";alice;" in response.content.decode("utf-8")

        runs = client.get("/admin/courses/os/quizzes/lecture-5/runs").json()["runs"]
        assert [r["run_id"] for r in runs] == [run_id]

        # Gone from memory - rebuilt from the log
        main_module.QUIZ_RUNS.runs.clear()
        again = client.get(f"/admin/quiz-runs/{run_id}/results.csv")
        assert again.status_code == 200 and again.content == response.content

    def test_foreign_course_is_404(self, client, run_info):
        run_id = run_info["run_id"]
        as_teacher(client, AdminIdentity(login="bob-t", role="teacher", via="github"))
        assert client.get(f"/admin/quiz-runs/{run_id}/results.csv").status_code == 404
        main_module.QUIZ_RUNS.runs.clear()
        assert client.get(f"/admin/quiz-runs/{run_id}/results.csv").status_code == 404
        assert client.get("/admin/courses/os/quizzes/lecture-5/runs").status_code == 404
        assert client.get("/admin/quiz-runs/zzz/results.csv").status_code == 404


ANSWER_POOL_BANK = """# Пул ответов

### Вопрос 1 — файловые вызовы, 100%
Какой системный вызов работает с файловым дескриптором?

**Правильные:**
- read
- write
- lseek

**Неправильные:**
- fork
- kill
- wait
- brk
- getpid
- exec
- mmap
- pipe
- signal
"""


@pytest.mark.anyio
async def test_answer_pool_run(manager, clock, tmp_path, recorder):
    quiz = parse_quiz(ANSWER_POOL_BANK, {"short-name": "К9", "max-points": 1, "seconds-per-question": 20})
    run = await manager.open("os3", {}, "k9", quiz)
    for login in ("alice", "Bob", "carol"):
        await manager.join(run, login)
    await manager.start(run)
    variant = run.variant(0, "alice")
    sets = {}
    for login in ("alice", "Bob", "carol"):
        snap = run.student_snapshot(login, clock.now)
        ids = [o["id"] for o in snap["options"]]
        assert len(ids) == 4 and len([o for o in ids if o in variant.correct_options]) == 1
        assert snap["kind"] == "single" and "correct" not in snap
        assert ids == [o["id"] for o in run.student_snapshot(login, clock.now)["options"]]   # stable
        sets[login] = ids
    projector = run.projector_snapshot(clock.now)
    assert projector["pool"] is True and "options" not in projector

    right = next(o for o in sets["alice"] if o in variant.correct_options)
    assert await manager.answer(run, "alice", 0, right) is True
    bob_wrong = next(o for o in sets["Bob"] if o not in variant.correct_options)
    assert await manager.answer(run, "Bob", 0, bob_wrong) is False
    foreign = next(o for o in range(len(variant.options)) if o not in sets["carol"])
    with pytest.raises(QuizRunError) as e:
        await manager.answer(run, "carol", 0, foreign)
    assert e.value.code == "WRONG_OPTION"

    await manager.reveal_if_due(run, 0, force=True)
    assert run.student_snapshot("alice", clock.now)["correct"] == right
    bob = run.student_snapshot("Bob", clock.now)
    assert bob["correct"] in sets["Bob"] and bob["correct"] in variant.correct_options
    projector = run.projector_snapshot(clock.now)
    assert projector["correct_texts"] == ["read", "write", "lseek"] and projector["right"] == 1
    assert "distribution" not in projector

    # The same sets after a restart
    await manager.finish(run)
    await settle()
    from grading.quiz_results import find_run_log, load_run
    past = load_run(find_run_log(str(tmp_path / "logs"), run.run_id)[1])
    assert past.option_order("Bob", 0) == run.option_order("Bob", 0)
    assert past.participants["alice"].credit == {0: 1.0}


VALUES_TABLE_BANK = """# Т
### Вопрос 1 — номер страницы, 60 с
Страница {размер} КиБ, адрес {адрес}. Номер?

**Значения:**
| размер | адрес | ответ |
|---|---|---|
| 4 | 0x1000 | 1 |
| 4 | 0x2000 | 2 |
| 4 | 0x3000 | 3 |
"""


@pytest.mark.anyio
async def test_values_table_run(manager, clock, tmp_path, recorder):
    recorder.roster = roster_of("alice", "Bob", "carol", "dave")
    quiz = parse_quiz(VALUES_TABLE_BANK, {"short-name": "К9", "max-points": 1, "seconds-per-question": 20})
    run = await manager.open("os3", {}, "k9", quiz, in_room=True)
    for login in ("alice", "Bob", "carol", "dave"):
        await manager.join(run, login)
    await manager.start(run)
    rows = {}
    for login in ("alice", "Bob", "carol", "dave"):
        snap = run.student_snapshot(login, clock.now)
        assert "text" not in snap and snap["kind"] == "number" and "correct" not in snap
        assert snap["values"][0]["name"] == "размер"
        rows[login] = snap["values"][1]["value"]
    assert len({rows["alice"], rows["Bob"], rows["carol"]}) == 3   # no repeats while rows last
    assert rows["dave"] == rows["alice"]                             # the 4th wraps around
    projector = run.projector_snapshot(clock.now)
    assert projector["table"] is True and projector["text"] == "Страница [размер] КиБ, адрес [адрес]. Номер?"

    alice_answer = rows["alice"][2]   # 0x2000 -> 2
    assert await manager.answer(run, "alice", 0, value=alice_answer) is True
    bob_wrong = "3" if rows["Bob"] != "0x3000" else "1"
    assert await manager.answer(run, "Bob", 0, value=bob_wrong) is False

    await manager.reveal_if_due(run, 0, force=True)
    assert run.student_snapshot("alice", clock.now)["correct"] == alice_answer
    projector = run.projector_snapshot(clock.now)
    assert projector["right"] == 1 and "correct" not in projector and "wrong_numbers" not in projector

    await manager.finish(run)
    await settle()
    from grading.quiz_results import find_run_log, load_run
    past = load_run(find_run_log(str(tmp_path / "logs"), run.run_id)[1])
    assert past.student_variant(0, "carol").values == run.student_variant(0, "carol").values
    assert past.participants["alice"].credit == {0: 1.0}


@pytest.mark.anyio
async def test_values_table_outside_room(manager, clock, recorder):
    recorder.roster = roster_of("alice")
    quiz = parse_quiz(VALUES_TABLE_BANK, {"short-name": "К9", "max-points": 1, "seconds-per-question": 20})
    run = await manager.open("os3", {}, "k9", quiz)
    await manager.start(run)
    assert "values" not in run.student_snapshot("alice", clock.now)   # not joined: no row
    await manager.join(run, "alice")
    snap = run.student_snapshot("alice", clock.now)
    assert snap["text"].startswith("Страница 4 КиБ, адрес 0x") and snap["precision"] == {"decimals": 0}
