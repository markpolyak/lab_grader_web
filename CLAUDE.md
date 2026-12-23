# CLAUDE.md

See `docs/PROJECT_DESCRIPTION.md` for full project documentation and `docs/DEVELOPMENT.md`
for local setup (own Google Sheet, service account, GitHub org, OAuth App).

## Quick Reference

- **Backend**: `main.py` (FastAPI app, all HTTP endpoints, ~2500 LOC) + `grading/` (grading,
  Sheets/GitHub clients, repo provisioning, teams, bulk jobs)
- **Frontend**: `frontend/courses-front/` (React 19 + Vite)
- **Courses**: `courses/index.yaml` + individual YAML files (see `docs/COURSE_CONFIG.md` for all options)
- **Tests**: `tests/` (pytest)

### Development Commands

```bash
# Docker (recommended)
docker-compose up
# Frontend: http://localhost:8080, Backend: http://localhost:8000

# Without Docker
cd frontend/courses-front && npm install --legacy-peer-deps && npm run dev
pip install -r requirements-dev.txt && uvicorn main:app --reload --port 8000

# Run tests (main.py refuses to import without these variables; dummy values are enough)
export ADMIN_LOGIN=test ADMIN_PASSWORD=test SECRET_KEY=test GITHUB_TOKEN=dummy
pytest tests/ -v
pytest tests/ --cov=. --cov-report=term-missing
cd frontend/courses-front && npm test
```

### Required Environment Variables

```bash
GITHUB_TOKEN=ghp_...      # GitHub API token (scopes: repo, read:org, workflow)
ADMIN_LOGIN=admin         # Emergency admin sign-in (superadmin rights)
ADMIN_PASSWORD=...        # Emergency admin sign-in password
SECRET_KEY=...            # Cookie signing key AND secret /j/{token} links (changing it revokes every link)
LOG_DIR=/app/logs         # Log directory (optional)
LOG_LEVEL=INFO            # Logging level (optional)

# Optional: course config storage - local courses/ (default) or a private GitHub repo
COURSES_SOURCE=local      # github on the server, with COURSES_GITHUB_REPO (token: COURSES_GITHUB_TOKEN, else GITHUB_TOKEN)

# Optional: how long a student stays signed in for quizzes (seconds, default 180 days)
STUDENT_SESSION_MAX_AGE=15552000

# Optional: GitHub logins (comma-separated) with access to every course in the admin panel
SUPERADMIN_GITHUB_LOGINS=markpolyak

# Optional: GitHub sign-in for /join/... (students, docs/REPO_GENERATION_PLAN.md) and for
# the admin panel (teachers, docs/MULTI_TEACHER_PLAN.md); without it only the emergency sign-in works
GITHUB_OAUTH_CLIENT_ID=...
GITHUB_OAUTH_CLIENT_SECRET=...
FRONTEND_URL=http://localhost:8080

# Optional: public address used to build secret /j/{token} links, and the
# reverse proxies allowed to set X-Forwarded-For (empty = trust nobody)
PUBLIC_BASE_URL=https://labgrader.example.ru
FORWARDED_ALLOW_IPS=
```

## Key Conventions

- All HTTP endpoints live in `main.py`; reusable logic goes to `grading/` (see Common Tasks)
- Course operations use `course_id` from `index.yaml`, not filename
- Error messages and UI text are in Russian
- Frontend components: `componentName/index.jsx` + `styled.js`
- Use `--legacy-peer-deps` for npm install
- Column indexing: 0-based in config, auto-converted to 1-based for gspread

## Common Tasks

| Task | Location |
|------|----------|
| Add API endpoint | `main.py` |
| Change grading logic | `grading/bulk.py` (`evaluate_student`, shared by single and bulk grading) |
| Team lab operations | `grading/teams.py` (`TeamRegistry`) |
| Add React component | `frontend/courses-front/src/components/` |
| Add/edit course | `courses/` directory + `index.yaml` |
| Secret link / availability window | `grading/join_links.py` |
| Add translation | `frontend/courses-front/src/locales/{en,ru,zh}/` |
| Add tests | `tests/` |

## Grading System

- **Success**: `v` written to Google Sheets
- **Failure**: `x` written to Google Sheets
- **With penalty**: `v-{n}` where n = penalty points
- **With score**: `v@{score}` where score = points earned (e.g., `v@10.5` or `v@10,5`)
- **With score and penalty**: `v@{score}-{n}` (e.g., `v@10.5-3` or `v@10,5-3`)
- **Protection**: Can only overwrite empty cells, `x`, or cells starting with `?`
- **Decimal separator**: Automatically detected from Google Sheets locale settings

### Lab Config Structure (course YAML)

```yaml
labs:
  "2":
    github-prefix: os-task2       # Repo name prefix
    short-name: ЛР2               # Column header in spreadsheet
    taskid-max: 20                # Max variant number
    taskid-shift: 4               # Offset for variant calculation
    penalty-max: 9                # Max penalty points
    ignore-task-id: False         # Skip variant check (default: False)
    ci:
      workflows:                  # Specific jobs to check
        - run-autograding-tests
        - cpplint
    files:                        # Required files in repo
      - lab2.cpp
    score:                        # Optional: Extract score from logs
      patterns:                   # List of regex patterns (tried in order)
        - '##\[notice\]Points\s+(\d+(?:[.,]\d+)?)/\d+'  # e.g., "##[notice]Points 10/10" -> 10
        - 'Score\s+is\s+(\d+(?:[.,]\d+)?)'              # e.g., "Score is 10.5" -> 10.5
        - 'Total:\s+(\d+(?:[.,]\d+)?)'                  # e.g., "Total: 10" -> 10
```

**Score extraction notes:**
- Patterns are regex with first capturing group = score value
- Accepts both `.` and `,` as decimal separator in logs
- Output format matches Google Sheets locale (e.g., `10.5` for en_US, `10,5` for ru_RU)
- If score patterns configured but not found in logs → error
- If score patterns not configured → no score extraction (backward compatible)

## Student Repo Auto-Creation (`/join/...`)

Replaces GitHub Classroom's "assignment link" flow (see `docs/REPO_GENERATION_PLAN.md` for full design):
`GET /join/{course_id}/{lab_id}` lands the student on a page with a "Sign in with GitHub" button;
`/join/{course_id}/{lab_id}/start` and `/join/callback` drive a GitHub OAuth Web Application Flow
(username is only ever taken from the verified `GET /user` response, never from the frontend) and then
create the student's repo from the lab's `template-repo` and fix up collaborator access, using the
server's `GITHUB_TOKEN` - not the student's OAuth token. Orchestration lives in
`grading/repo_provisioning.py` (`RepoProvisioner`), mirroring `grading/grader.py`'s `LabGrader`.
Requires a GitHub OAuth App registered by the teacher (not the student) - see `.env.example`.

Labs with `repo-provisioning: fork` (see `docs/COURSE_CONFIG.md`) can later have template updates propagated
to every student fork as pull requests, from the admin lab list page (`/admin/courses/{course_id}/labs`).
Orchestration lives in `grading/propagate.py` (in-memory job state, single-worker backend required - see
`docs/PROJECT_DESCRIPTION.md`). All `/admin/...` and course-management routes require the `require_admin`
FastAPI dependency in `main.py`, not just the frontend's `ProtectedRoute`; routes of one course
use `require_course_access` (see Admin Access below).

## Admin Access (multiple teachers)

Each teacher signs in with GitHub and manages only their own courses (see
`docs/MULTI_TEACHER_PLAN.md`; teacher-facing description in `docs/PROJECT_DESCRIPTION.md`).

- **Identity from GitHub OAuth only.** `GET /admin/login/github` uses the same OAuth App and the
  same `/join/callback` as students; the signed `state` carries `purpose: "admin"`
  (`_build_oauth_state`/`_parse_oauth_state`; a state without `purpose` is a join state, which is
  also how join states are still encoded). The login comes only from `_exchange_code_for_username`.
- **Rights from the course config.** A teacher of a course is a login listed in
  `course.github.teachers` (case-insensitive; name entries grant nothing) -
  `grading/admin_access.py:is_course_teacher`. Recomputed on every request, never cached in the
  cookie. `SUPERADMIN_GITHUB_LOGINS` - every course; `ADMIN_LOGIN`/`ADMIN_PASSWORD` is the emergency
  sign-in with superadmin rights.
- **`require_admin` returns `AdminIdentity`** (`login`, `role`, `via`), decoded from the signed JSON
  `admin_session` cookie. Every route of one course uses `require_course_access` instead; jobs
  (`/admin/propagate-jobs/...`, `/admin/bulk-grade-jobs/...`) check `job.course_id` via
  `_require_job_access`. New course routes must do the same.
- **Someone else's course is indistinguishable from a missing one**: same 404 and body
  (`COURSE_NOT_FOUND_DETAIL`, `JOB_NOT_FOUND_DETAIL`) - like secret labs, never a 403.
- The admin course list is `GET /admin/courses` (filtered by access, all statuses); the public
  `GET /courses` is unchanged. A teacher cannot upload a course without themselves in `teachers`
  or save one after removing themselves.

## Course Config Storage

Course configs are read and written only through a `CourseStore`
(`grading/course_store.py`; see `docs/COURSE_STORAGE_PLAN.md`):

- `COURSES_SOURCE=local` (default) - `LocalCourseStore` over `courses/`; dev and tests.
  `COURSES_SOURCE=github` - `GitHubCourseStore` over a private repo (`COURSES_GITHUB_REPO`,
  `COURSES_GITHUB_TOKEN`, falling back to `GITHUB_TOKEN`); reads from an in-memory snapshot of the branch (refreshed every
  `COURSES_REFRESH_SECONDS`, mirrored to `COURSES_CACHE_DIR`), writes as one Git Data API commit
  (blobs -> tree -> commit -> ref, no force) authored by the teacher.
- **No direct file access to course configs in `main.py`** - use `get_course_store()`,
  `load_course_index()`, `iter_course_configs()`, `get_course_by_id()`. Tests replace
  `main.COURSE_STORE` with a `LocalCourseStore` on a temp dir.
- Every write passes `expected` versions; a mismatch is `StoreConflictError` -> 409, an unreachable
  store `StoreUnavailableError` -> 503 (`_store_write`). `PUT .../edit` and `restore` take the
  `version` the editor loaded.
- `validate_course_change` runs before every save/upload/restore: YAML with a `course` mapping,
  `join` sections (no lowering `join.revision`), `team` sections, teacher keeps themselves in `teachers`.
- History/restore exist only when `store.supports_history` (github); logos are served from the
  store at `/courses/logos/{name}`.

## Lecture Quizzes

Live multiple-choice quiz at the end of a lecture, scores written to the course spreadsheet
(see `docs/QUIZ_PLAN.md`; teacher-facing description in `docs/PROJECT_DESCRIPTION.md`).

- **Files**: `quizzes/{course_id}/{quiz_id}.md` in the `CourseStore` - a `course-maker`
  `quiz_questions.md` bank with the parameters in a front matter. Parsing and scoring:
  `grading/quiz.py` (structural parsing, fenced code is never structure; 2-8 options per
  choice variant; every error listed at once).
- **Runs**: `grading/quiz_runs.py:QuizRunManager` (`main.QUIZ_RUNS`) - in memory, single backend
  process, mutated only on the event loop under one `asyncio.Lock`. The server owns time
  (deadline + 1 s grace); the correct answer is not in any snapshot before `reveal`. Option order
  is shuffled per student with `random.Random(f"{run_id}:{login}:{i}")`. With
  `variants-per-student: true` (tests) each student also gets their own variant of every question
  (`QuizRun.variant_index`, seeded by run/login/question); answers are checked against that variant
  and the projector shows per-variant stats instead of the text.
- **All quiz endpoints are `async def`**; Sheets and the store are called via `asyncio.to_thread`
  (roster read on open / re-read for an unknown login after 60 s; score writing after finish).
- **Student identity** - `student_session` cookie (signed JSON `{"login"}`, 180 days), issued by
  `/join/callback` for a `state` with `purpose: "student"`. Never from the body or query.
  Rate limits for join/answer are keyed by that login (`student_rate_key`) - a lecture hall is one NAT.
- **In the room only** (`in_room`, chosen per run at opening; incompatible with
  `variants-per-student`): the student snapshot has no question text (options still shuffled per
  student), the projector shows options only at reveal; joining closes after question 1 (the QR
  link is the plain `/q/{code}`). Already joined students reconnect at any time.
- **Close the answer on leaving the page** (`away_close`, per run at opening, logged in `open`):
  `QuizRun.answer_closed` - the student's away time during the question (`Participant.away_seconds`,
  closed absences) reached `AWAY_CLOSE_SECONDS` (3, a sum: short trips add up); `answer` closes an
  open absence first, then refuses with `AWAY_CLOSED`. Derived from the `away` events, nothing new
  to replay. The phone gets `focus_rule` and `closed` (field names avoid "away"). Number questions
  are exempt (`QuizRun.away_closes(i)`: a calculation needs the phone's calculator) - leaving is
  only recorded; `number_open` in the snapshot tells the lobby the quiz has such questions. A quiz
  with `calculator: true` shows an on-page calculator under number questions
  (`quiz-student/calc.js`, recursive descent, no `eval`) and the rule covers them again.
- **Question kinds** (`docs/QUIZ_QUESTION_TYPES_PLAN.md`): single/multiple choice, number, text -
  decided by the answer list, not by words (`grading/quiz.py:_build_variant`); all variants of a
  question share a kind. `check_answer` validates the request field for the kind, `Variant.credit`
  gives the share (partial for multiple choice) kept in `Participant.credit`; `Participant.correct`
  is the fully correct ones. `, 60 с` in a heading sets that question's time - use
  `QuizRun.seconds_for(i)`, never `settings.seconds_per_question`, for deadlines. Typed text never
  goes to the projector. `, ×K` makes a pool: the parser expands it into K questions
  (`Question.pick/slot/group`), each student gets K different variants
  (`QuizRun.variant_index`), a shared run K different ones (`choose_variants`).
  An answer pool (`**Правильные:**`/`**Неправильные:**` lists, `Variant.show`): each student sees
  their own set (`Variant.pick_shown`, seeded per run/login/question, via `QuizRun.option_order`);
  `check_answer(shown=...)` rejects ids outside it. A table of values (`**Значения:**` + a markdown
  table, `Variant.names/rows`, each row a number/text `Variant` with the values substituted):
  `QuizRun.student_variant` gives the k-th student to join (`Participant.order`) row `k mod n` of
  the rows shuffled per run; answers are checked against that row. Non-blocking problems go to `Quiz.warnings`.
- **Pacing**: `reveal-seconds` (default 10, 0 = manual) - after reveal an `advance_task` moves to
  the next question / finish at `next_at` (`next_in_ms` in snapshots); `end_question` reveals
  early, `hold` cancels the auto-advance. Both timers are cancelled on any state change and re-armed
  from the log on recovery. Quiz parameters are editable (`PUT .../quizzes/{q}` with `version`).
- **Leaderboard** (`leaderboard`, per run, default on): `QuizRun.ranking()` - points (as written to
  the sheet) desc, then total seconds on correct answers asc (`Participant.answer_seconds`, from
  the question start), cached per version. The projector gets logins only (`display_name`; never
  the sheet's names), `hidden` students as `None`; phones get their own `place`. The same rule after
  each question and at the end - the final board is the last one, speed never changes the grade.
- **Recovery**: every state change is appended to `{LOG_DIR}/quiz/{course}/{run_id}.jsonl` (the
  `open` event carries the quiz text, code and drawn variants); `QuizRunManager.recover` replays
  the logs of the last 24 h at startup (FastAPI lifespan): unfinished runs continue, a finished
  but unwritten run is written. A new state change must be logged with enough data to replay it.
  Refused answers are logged too (`accepted: false`, `reason` = the error code, `current`
  question) for disputes and regrading; replay skips them.
- **Results** (teacher-only, never in a snapshot): `grading/quiz_results.py` - `results_csv`,
  `list_runs`; a past run is rebuilt from its log by `quiz_runs.replay_events` (shared with
  recovery). `GET /admin/quiz-runs/{id}/results.csv`, `GET .../quizzes/{q}/runs`.
  `write_scores(comments=...)` adds a Sheets comment thread (`insertComment`, not a note) to a
  written score cell; a failed comment never fails the score (`comment_error` in the report).
  Check access with `scripts/sheets-comment-probe.py`.
- **SSE** sends full snapshots with a version; unchanged snapshots for a viewer are skipped; a
  stream ends when the run has ended (projector: after the write report). A named `ping` event
  goes to each viewer after `SSE_PING_SECONDS` (5) without an event - counted from the last thing
  sent, not the last change; the phone reconnects after `SSE_SILENCE_MS` (12 s) of silence and
  reports its return (`focus`, away=false) on load. Load test: `scripts/quiz-load-test.py`.
- Admin routes use `require_course_access`; a run of another course answers 404 like an unknown one.

## Team (group) Lab Assignments

Labs with a `team` section in their config are done by teams: one repository per team, shared by
its members (see `docs/TEAM_ASSIGNMENTS_PLAN.md` for the full design and
`docs/PROJECT_DESCRIPTION.md` for the teacher-facing instructions).

- **A team is a repository.** `{github-prefix}-team-{N}` in the course organization; the roster is
  its direct collaborators plus pending invitations, and the title/description live in the repo's
  `description` field as `Название — описание`. No new storage: `grading/teams.py:TeamRegistry`
  reads GitHub, caches the result for 30 s and mutates under a per-lab lock (single-worker backend
  required, like `propagate.py`/`bulk.py`). Mutations re-read with `fresh=True` inside the lock.
- **Username only from the cookie.** The team endpoints take the student's GitHub login from the
  signed `join_session` cookie (`require_join_session` in `main.py`) and never from the body, query
  or path - anything else hands out access to a private repo under someone else's login. The
  callback issues that cookie for a team lab instead of creating a repository.
- **`provision(access_username=...)`** separates the repo suffix (a team slug) from the student who
  gets access; omitting it keeps the individual-lab behaviour untouched.
- **Grading**: `evaluate_student(..., repo_name=...)` grades the team's repository. It is called
  exactly ONCE per team with a synthetic `SheetContext` (`current_cell_value=""`,
  `student_order=None`); `can_overwrite_cell` is then applied per member against their own cell.
  Calling it per member would triple the GitHub work. TASKID is off for team labs
  (`taskid_column` returns None), and bulk `by_file` mode is refused.

## Secret Join Links and Availability Windows

A lab can be reached through an unguessable `/j/{token}` link instead of
`/join/{course_id}/{lab_id}`, and can have an availability window. A test
("контрольная") is a lab with both (see `docs/SECRET_JOIN_LINKS_PLAN.md`; the
teacher-facing instructions are in `docs/PROJECT_DESCRIPTION.md`).

- **The token is computed, not stored.** `grading/join_links.py`:
  `base32(HMAC-SHA256(SECRET_KEY, "{join.id or course+lab key}\n{revision}"))[:10]`,
  alphabet `a-z2-7`. Nothing secret reaches git, the link is revoked by raising
  `join.revision`, and the server can always rebuild it. Comparison is always
  `secrets.compare_digest`, the format is checked by `TOKEN_RE` before any
  search, and the token is never logged - log the course id and lab key.
- **Indistinguishable from a missing lab.** For a secret lab, and for any lab
  that has not reached `join.opens-at`, `/join/{c}/{l}`, `/start`, the lab list
  and public grading must answer exactly what a nonexistent lab answers - same
  code, same body. Public paths resolve through `find_public_lab_config`
  (window + secrecy) or `find_visible_lab_config` (window only, so an open
  secret lab is still gradable); `find_lab_config` stays for admin paths,
  `/j/{token}` and bulk grading.
- **Two different defaults.** A lab with no `join` section behaves exactly as
  before. Missing `opens-at` means "open" for a public lab and "not open yet"
  for a secret one.
- **After `closes-at`** no new repository is created, but a student who
  already has one repairs access through the same link - that is
  `RepoProvisioner.provision(create=False)`, whose default must keep the
  behaviour of individual and team labs unchanged.
- **`team` + `link: secret` is a configuration error**, not a silent fallback
  (team labs are addressed by course/lab pair - out of scope, §12 of the plan).
- **Course enumeration goes through `main.iter_course_configs()`** (reading
  itself lives in `grading/course_index.py`, shared with
  `scripts/join-link.py`) - the single point the config storage migration will
  have to change.
- The link is shown by the admin lab list page and by `scripts/join-link.py`,
  built from `PUBLIC_BASE_URL` (then `FRONTEND_URL`, then `request.base_url`).

## Bulk Grading (admin)

Grades a whole group for one lab in a single run, started from the admin lab list page
(`/admin/courses/{course_id}/labs`) - see `docs/PROJECT_DESCRIPTION.md` for the full behaviour.

- `grading/bulk.py:evaluate_student` holds the grading decision and is shared by `grade_lab` and the
  bulk run, so the two cannot drift apart. It never touches Sheets: the spreadsheet context arrives
  through a lazily-invoked provider, which is what lets `grade_lab` still answer repository and CI
  errors without opening a Sheets connection.
- Endpoints: `POST /admin/courses/{id}/groups/{g}/labs/{l}/bulk-grade` (202 + `job_id`),
  `GET /admin/bulk-grade-jobs/{job_id}`, `POST /admin/bulk-grade-jobs/{job_id}/cancel`.
- Job state mirrors `grading/propagate.py` (in-memory, single-worker backend required, 409 on a
  second run for the same course/group/lab).
- With `name_file` set, repos are discovered by the lab's prefix and matched to sheet rows by the
  first line of that file; without it, only students who already have a username in the sheet are
  graded. Name matching is exact after normalization - no fuzzy matching, by design.
- Reads the worksheet once via `get_all_values()` and writes grades in batches of 10: the per-cell
  helpers spend ~6 Sheets requests per student, over the 60 reads/minute quota for a group of 30.

## Scores From a File (admin)

Writes externally obtained results (a Moodle test, attendance) into the course spreadsheet - see
`docs/SCORE_IMPORT_PLAN.md`; the teacher-facing description is in `docs/PROJECT_DESCRIPTION.md`.

- Logic in `grading/score_import.py` (parse xlsx/csv/pasted text, match, plan, write, journal);
  endpoints `GET /admin/courses/{id}/sheet-columns`, `POST .../score-import/preview` and `.../apply`
  in `main.py` (`require_course_access`). Tests replace `main._open_score_import_spreadsheet`.
- **Stateless and re-checked**: `apply` receives the parsed rows back from the frontend, validates
  them like a file, re-reads the sheets and re-matches; only rows that are `ok` now are written.
- **Only empty cells.** Exact normalized name match by default; partial match is by whole leading
  words and only without an exact match; a row matching several students, or two rows reaching one
  cell, is never written. GitHub logins match the `GitHub` column (row 1) case-insensitively.
- Column: second row (`quiz_column`, dates by value), then the first row by exact text, never for a
  date-like name (the first row holds lab deadlines).
- Values: numbers via `format_score` + `USER_ENTERED`; text is written with a leading `'` so it
  stays text; `=`/`+`/`@` text and xlsx formulas without a computed value are refused.

## Planned Features (specs)

Designs are fully decided in the plans below; implement them as written, in this order
(each builds on the previous one; do not run two features that change `require_admin` in parallel):

1. **Multiple teachers** - `docs/MULTI_TEACHER_PLAN.md`. Implemented - see Admin Access above.
2. **Course config storage** - `docs/COURSE_STORAGE_PLAN.md`. Implemented - see Course Config Storage above.
3. **Lecture quizzes** - `docs/QUIZ_PLAN.md`. Implemented - see Lecture Quizzes above.

## CI/CD

- **Tests**: Run via `.github/workflows/tests.yml` on push and on pull requests into `main`
  and `hackathon/**`
- **Docker images**: Built on push to `main`, `claude/**`, `feature/**` and `fix/**` branches
- Images published to `ghcr.io/markpolyak/lab_grader_web-{frontend,backend}`

## Notes

- Course IDs in `index.yaml` are stable identifiers; filenames can change
- Backend validates `index.yaml` on startup - check logs for errors
- Logs persist in `logs/` directory (mounted as Docker volume)
