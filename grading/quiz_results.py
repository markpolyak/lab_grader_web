"""
Results of a quiz run for the teacher: a CSV table and the list of past runs.

Both come from the run in memory or, for a run the backend no longer holds
(ended more than two hours ago, or before a restart), from its log
`{LOG_DIR}/quiz/{course_id}/{run_id}.jsonl` replayed by `replay_events`.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re

from grading.quiz import QuizFormatError
from grading.quiz_runs import CANCELLED, ENDED, FINISHED, QuizRun, RunLog, format_points, replay_events

logger = logging.getLogger(__name__)

RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _decimal(value: float) -> str:
    """Russian spreadsheets: a decimal comma."""
    return f"{value:.1f}".replace(".", ",")


def _question_cell(run: QuizRun, participant, i: int) -> str:
    parts = []
    if i in participant.answers:
        parts.append(format_points(participant.credit.get(i, 0.0)).replace(".", ","))
        if i in participant.answer_seconds:
            parts.append(f"{_decimal(participant.answer_seconds[i])} с")
    elif i < run.asked:
        parts.append("закрыт: уход" if run.answer_closed(participant, i) else "—")
    if participant.away_count.get(i):
        parts.append(f"уход {participant.away_count[i]}× {_decimal(participant.away_seconds.get(i, 0.0))} с")
    return " · ".join(parts)


def results_csv(run: QuizRun) -> str:
    """
    One row per participant: points, how many fully correct, mean answer time,
    leaving the page during questions, and per question
    `доля · время с · уход N× с`. `;`-separated with a BOM - opens in Excel.
    """
    out = io.StringIO()
    out.write("﻿")
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    labels = [f"В{i + 1}" for i in range(run.total)]
    writer.writerow([
        "Группа", "ФИО", "GitHub", "Баллы", "Верно", "Отвечено", "Среднее время ответа, с",
        "Уходов со страницы", "Вне страницы, с", *labels,
    ])
    rows = sorted(run.participants.values(), key=lambda p: (p.entry.group, p.entry.name, p.entry.login.casefold()))
    for p in rows:
        times = list(p.answer_seconds.values())
        writer.writerow([
            p.entry.group,
            p.entry.name,
            p.entry.login,
            format_points(run.score_of(p)).replace(".", ","),
            f"{len(p.correct)} из {run.asked}",
            len(p.answers),
            _decimal(sum(times) / len(times)) if times else "",
            sum(p.away_count.values()),
            _decimal(sum(p.away_seconds.values())),
            *(_question_cell(run, p, i) for i in range(run.total)),
        ])
    return out.getvalue()


def _read_events(path: str) -> list[dict]:
    events = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    return events


def find_run_log(log_dir: str | None, run_id: str) -> tuple[str, str] | None:
    """(course_id, path) of a run's log, or None. The run id is checked first: it becomes a file name."""
    if not log_dir or not RUN_ID_RE.match(run_id):
        return None
    root = os.path.join(log_dir, "quiz")
    if not os.path.isdir(root):
        return None
    for course_id in sorted(os.listdir(root)):
        path = os.path.join(root, course_id, f"{run_id}.jsonl")
        if os.path.isfile(path):
            return course_id, path
    return None


def load_run(path: str) -> QuizRun | None:
    """A past run rebuilt from its log, read-only (nothing is written)."""
    events = _read_events(path)
    if not events or events[0].get("event") != "open" or "quiz_text" not in events[0]:
        return None
    try:
        return replay_events(events, RunLog(None, events[0]["course_id"], events[0]["run_id"], lambda: 0.0))
    except (QuizFormatError, KeyError, ValueError, TypeError) as e:
        logger.warning(f"Quiz results: {path} could not be replayed: {e}")
        return None


def list_runs(log_dir: str | None, course_id: str, quiz_id: str) -> list[dict]:
    """Past runs of one quiz, newest first: when, state, how many took part."""
    if not log_dir:
        return []
    directory = os.path.join(log_dir, "quiz", course_id)
    if not os.path.isdir(directory):
        return []
    runs = []
    for filename in os.listdir(directory):
        if not filename.endswith(".jsonl") or not RUN_ID_RE.match(filename[:-6]):
            continue
        try:
            events = _read_events(os.path.join(directory, filename))
        except OSError:
            continue
        if not events or events[0].get("event") != "open" or events[0].get("quiz_id") != quiz_id:
            continue
        kinds = [e.get("event") for e in events]
        state = FINISHED if "finish" in kinds else CANCELLED if "cancel" in kinds else "unfinished"
        runs.append({
            "run_id": events[0]["run_id"],
            "created_at": events[0].get("created_at", events[0].get("ts")),
            "state": state,
            "participants": len({e.get("login", "").casefold() for e in events if e.get("event") == "join"}),
            "ended": state in ENDED,
        })
    runs.sort(key=lambda r: r["created_at"] or 0, reverse=True)
    return runs
