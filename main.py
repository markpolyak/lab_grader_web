from fastapi import FastAPI, Request, Response, HTTPException, Depends
import os
import yaml
import gspread
import requests
from oauth2client.service_account import ServiceAccountCredentials
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, RedirectResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi import UploadFile, File
from dotenv import load_dotenv
from itsdangerous import TimestampSigner, BadSignature
import re
import json
import base64
import logging
import threading
import asyncio
from contextlib import asynccontextmanager
import time
from datetime import datetime
from urllib.parse import quote, urlencode
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from grading.admin_access import (
    AdminIdentity,
    ROLE_SUPERADMIN,
    ROLE_TEACHER,
    VIA_GITHUB,
    VIA_PASSWORD,
    course_teachers as _admin_course_teachers,
    is_course_teacher,
    is_teacher_in_upload,
    parse_login_list,
)
from grading import (
    LabGrader,
    GitHubClient,
    GradeStatus,
    RepoProvisioner,
    ProvisionStatus,
    find_student_row,
    find_lab_column_by_name,
    calculate_lab_column,
    can_overwrite_cell,
    get_deadline_from_sheet,
    get_student_order,
    calculate_expected_taskid,
    get_decimal_separator,
    format_grade_with_score,
    format_score,
    PropagateSetupError,
    dry_run_propagation,
    try_start_propagate_job,
    run_propagation,
    get_propagate_job,
    SheetContext,
    evaluate_student,
    taskid_column,
    try_start_bulk_job,
    get_bulk_job,
    get_running_bulk_job,
    fail_bulk_job,
    bulk_worker_thread_name,
    request_bulk_job_cancel,
    run_bulk_grading,
    TeamActionStatus,
    TeamConfig,
    TeamConfigError,
    TeamInfo,
    TeamRegistry,
    is_team_lab,
    parse_team_config,
    team_too_small_message,
    JoinConfigError,
    JoinWindow,
    STATE_CLOSED,
    STATE_NOT_OPEN,
    STATE_OPEN,
    check_token_collisions,
    is_secret_lab,
    lab_token,
    parse_join_config,
    parse_window,
    resolve_token,
)
from grading.course_index import (
    INDEX_FILENAME,
    course_files,
    course_meta,
    index_errors,
    iter_course_configs as _iter_course_configs,
    load_course_index as _load_course_index,
    parse_course_index,
    read_course_file,
)
from grading.course_store import (
    StoreConflictError,
    StoreUnavailableError,
    create_course_store,
)
import mimetypes

# Configure logging to both file and console
LOG_DIR = os.getenv("LOG_DIR", "logs")
os.makedirs(LOG_DIR, exist_ok=True)

# Set log level from environment (default: INFO)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
log_level = getattr(logging, LOG_LEVEL, logging.INFO)

# Create formatters
log_formatter = logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

# Root logger configuration
root_logger = logging.getLogger()
root_logger.setLevel(log_level)

# Console handler (for docker logs)
console_handler = logging.StreamHandler()
console_handler.setFormatter(log_formatter)
root_logger.addHandler(console_handler)

# File handler (persistent logs)
log_file = os.path.join(LOG_DIR, "labgrader.log")
file_handler = logging.FileHandler(log_file, encoding='utf-8')
file_handler.setFormatter(log_formatter)
root_logger.addHandler(file_handler)

# Configure uvicorn loggers to use the same format
uvicorn_access = logging.getLogger("uvicorn.access")
uvicorn_access.handlers = [console_handler, file_handler]

uvicorn_error = logging.getLogger("uvicorn.error")
uvicorn_error.handlers = [console_handler, file_handler]

uvicorn_main = logging.getLogger("uvicorn")
uvicorn_main.handlers = [console_handler, file_handler]

logger = logging.getLogger(__name__)
logger.info(f"Logging initialized. Log file: {log_file}")

load_dotenv()


@asynccontextmanager
async def _lifespan(app):
    # Defined further down; looked up when the app starts.
    await recover_quiz_runs()
    yield


app = FastAPI(lifespan=_lifespan)
COURSES_DIR = "courses"
CREDENTIALS_FILE = os.getenv("CREDENTIALS_FILE", "credentials.json")  # Файл с учетными данными Google API

SHEETS_SCOPE = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]

# Сколько ждать ответа Google Sheets. Без таймаута gspread ждёт вечно, и одно
# повисшее соединение останавливает всю фоновую работу целиком - ту же ошибку
# для GitHub исправлял PR #42.
SHEETS_TIMEOUT_SECONDS = 30


def sheets_client() -> gspread.Client:
    """Authorized gspread client with a request timeout set."""
    creds = ServiceAccountCredentials.from_json_keyfile_name(CREDENTIALS_FILE, SHEETS_SCOPE)
    client = gspread.authorize(creds)
    client.set_timeout(SHEETS_TIMEOUT_SECONDS)
    return client


def _start_background_job(func, *args, name: str) -> None:
    """
    Run a long background job (bulk grading, template propagation) in a
    daemon thread.

    Not FastAPI's BackgroundTasks: those run only after the response has been
    delivered, so a client that disconnects (a closed tab, a proxy dropping
    the connection) leaves the job registered as running while nothing ever
    runs it - and the course/group/lab stays locked until the backend is
    restarted. A thread starts the work immediately, independently of the
    response. Still single-process state, so the single-worker requirement
    from docs/PROJECT_DESCRIPTION.md is unchanged.
    """
    threading.Thread(target=func, args=args, name=name, daemon=True).start()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
ADMIN_LOGIN = os.getenv("ADMIN_LOGIN")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
# GitHub logins with access to every course in the admin panel
# (docs/MULTI_TEACHER_PLAN.md §3.3). Comma-separated, case-insensitive.
SUPERADMIN_GITHUB_LOGINS = parse_login_list(os.getenv("SUPERADMIN_GITHUB_LOGINS"))
# Admin session lifetime (seconds) - same for both ways of signing in.
ADMIN_SESSION_COOKIE = "admin_session"
ADMIN_SESSION_MAX_AGE = 3600
SECRET_KEY = os.getenv("SECRET_KEY", "super-secret-key")

# GitHub OAuth App for the /join student repo creation flow (see docs/REPO_GENERATION_PLAN.md).
# Optional: existing deployments that don't use this feature can leave these unset;
# the /join endpoints then respond with a clear 503 instead of the app failing to start.
GITHUB_OAUTH_CLIENT_ID = os.getenv("GITHUB_OAUTH_CLIENT_ID")
GITHUB_OAUTH_CLIENT_SECRET = os.getenv("GITHUB_OAUTH_CLIENT_SECRET")
# Explicit override for the OAuth callback URL registered with the OAuth App.
# Falls back to request.base_url + "join/callback" when unset (see _oauth_redirect_uri).
GITHUB_OAUTH_CALLBACK_URL = os.getenv("GITHUB_OAUTH_CALLBACK_URL")
# Where to send the student's browser after the /join/callback finishes (the frontend's
# /join/:courseId/:labId route, which renders the "after" state from the query params).
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:8080")


def _cookie_secure() -> bool:
    """
    `Secure` on every cookie the backend sets when the site is served over
    HTTPS (FRONTEND_URL), so the browser never sends a session over plain HTTP.
    Local development over http://localhost keeps working without it.
    """
    return FRONTEND_URL.startswith("https://")
# Public address of the service, used to build the secret /j/{token} links the
# admin page shows. Behind a reverse proxy request.base_url can hold the
# container's internal address, so production should set this explicitly
# (docs/SECRET_JOIN_LINKS_PLAN.md §9.1).
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL")
# Max age (seconds) for the signed OAuth `state` param - see docs/REPO_GENERATION_PLAN.md §3.3.
JOIN_STATE_MAX_AGE = 600

# Таймаут прямых обращений к GitHub из main.py. Без него requests ждёт ответа
# бесконечно: зависшее соединение держало бы воркер, а студент - открытую
# вкладку. Обращения через GitHubClient пользуются его собственными таймаутами.
GITHUB_REQUEST_TIMEOUT = 10
# Student session issued by /join/callback for team labs, so that the team
# endpoints can take the confirmed username from a signed cookie and never
# from the request - see docs/TEAM_ASSIGNMENTS_PLAN.md §6.
JOIN_SESSION_COOKIE = "join_session"
JOIN_SESSION_MAX_AGE = 1800

# Rate limiting configuration
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Проверка обязательных переменных окружения
if not ADMIN_LOGIN or not ADMIN_PASSWORD:
    raise RuntimeError(
        "ADMIN_LOGIN и ADMIN_PASSWORD должны быть установлены в переменных окружения. "
        "Приложение не может быть запущено без корректной конфигурации безопасности."
    )

if not GITHUB_TOKEN:
    raise RuntimeError(
        "GITHUB_TOKEN должен быть установлен в переменных окружения. "
        "Приложение требует доступ к GitHub API."
    )
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Разрешить запросы с любых источников
    allow_credentials=True,
    allow_methods=["*"],  # Разрешить все HTTP-методы
    allow_headers=["*"],  # Разрешить все заголовки
)
signer = TimestampSigner(SECRET_KEY)

# Course configs live in a CourseStore (docs/COURSE_STORAGE_PLAN.md): the
# courses/ directory by default, a private GitHub repository with
# COURSES_SOURCE=github. Created once at startup; tests replace it.
COURSE_STORE = create_course_store(os.environ, COURSES_DIR)


def get_course_store():
    return COURSE_STORE


def load_course_index():
    """Load and validate course index file"""
    return _load_course_index(get_course_store())

def iter_course_configs():
    """
    Перечислить конфигурации всех курсов индекса - единственная точка
    перечисления на весь проект (docs/SECRET_JOIN_LINKS_PLAN.md §6, §13).

    Резолв секретной ссылки и список курсов читают конфиги через неё, поэтому
    перенос конфигов в отдельное хранилище (БД, приватный git) потребует
    правки одного места, а не десятка чтений с диска. Там же потом появится
    индекс `token -> (курс, лаба)`.

    Само чтение файлов живёт в grading/course_index.py: тем же кодом
    пользуется scripts/join-link.py, которому сервер целиком не нужен.

    Yields:
        (course_id, course_info) - `course_info` с заполненным `_meta`
    """
    yield from _iter_course_configs(get_course_store())


def warn_about_join_links(filename: str, course_info: dict) -> None:
    """
    Log problems in labs' `join` sections (see warn_about_team_labs).

    A malformed section is answered per request by the endpoint that names
    the lab; here it makes it into the startup log, where the teacher sees it
    before a student does. Public paths hide such a lab rather than guess
    what was meant - see find_public_lab_config.
    """
    labs = course_info.get("labs", {})
    if not isinstance(labs, dict):
        return

    for lab_key, lab_config in labs.items():
        try:
            parse_join_config(lab_config, course_info.get("timezone"))
        except JoinConfigError as e:
            logger.warning(f"{filename}: лаба '{lab_key}' - {e}")


def warn_about_team_labs(filename: str, course_info: dict) -> None:
    """
    Log config problems of team labs that are not fatal on their own.

    A malformed `team` section is reported by /join for that lab (see
    _load_lab_for_join); here it only makes it into the startup log, together
    with `taskid-max`, which a team lab ignores - the variant number is
    derived from the student's position in the sheet and a team has none
    (docs/TEAM_ASSIGNMENTS_PLAN.md §4, §10.3).
    """
    labs = course_info.get("labs", {})
    if not isinstance(labs, dict):
        return

    for lab_key, lab_config in labs.items():
        if not is_team_lab(lab_config):
            continue

        try:
            parse_team_config(lab_config)
        except TeamConfigError as e:
            logger.warning(f"{filename}: лаба '{lab_key}' - {e}")

        if lab_config.get("taskid-max") is not None:
            logger.warning(
                f"{filename}: лаба '{lab_key}' - командная, поэтому taskid-max игнорируется "
                "(проверка варианта для командных лаб не выполняется)"
            )


def validate_course_index():
    """Validate that index.yaml is synchronized with course files (through the store)"""
    store = get_course_store()
    try:
        index_data = load_course_index()
    except Exception as e:
        print(f"❌ Failed to load course index: {e}")
        return False

    courses = index_data.get("courses", [])
    actual_files = course_files(store)

    errors = index_errors(index_data, actual_files)
    if errors:
        for error in errors:
            print(f"❌ ERROR: {error}")
        return False

    orphaned_files = actual_files - {entry["file"] for entry in courses}
    if orphaned_files:
        print(f"⚠️  WARNING: Course files not in index (will be ignored): {orphaned_files}")

    # Validate each indexed file can be loaded
    for entry in courses:
        try:
            data = yaml.safe_load(store.read(entry["file"]).content)
            if not isinstance(data, dict) or not isinstance(data.get("course"), dict):
                print(f"❌ ERROR: Invalid course structure in {entry['file']}")
                return False
            warn_about_team_labs(entry["file"], data["course"])
            warn_about_join_links(entry["file"], data["course"])
        except Exception as e:
            print(f"❌ ERROR: Failed to load {entry['file']}: {e}")
            return False

    print(f"✅ Course index validated successfully ({len(courses)} courses)")
    return True

def get_course_by_id(course_id: str):
    """Get course configuration by ID from index"""
    index_data = load_course_index()

    # Find course entry in index
    course_entry = None
    for entry in index_data.get("courses", []):
        if entry.get("id") == course_id:
            course_entry = entry
            break

    if not course_entry:
        raise HTTPException(status_code=404, detail="Course not found")

    # Course file with index metadata merged in as `_meta`
    course_info = read_course_file(get_course_store(), course_entry)
    if course_info is None:
        raise HTTPException(status_code=404, detail="Course file not found")

    return course_info

# Validate index on startup
print("Validating course index...")
if not validate_course_index():
    raise RuntimeError("Course index validation failed. Please fix index.yaml before starting.")

def log_token_collisions() -> None:
    """
    Two secret links resolving to the same lab would be silent; this turns that
    into a log line a teacher can fix by raising join.revision
    (docs/SECRET_JOIN_LINKS_PLAN.md §3.1). Run at startup and after every
    refresh of the config store that brought a new commit.
    """
    for collision in check_token_collisions(SECRET_KEY, iter_course_configs()):
        logger.error(f"Конфликт секретных ссылок: {collision}")


log_token_collisions()
if hasattr(COURSE_STORE, "add_listener"):
    COURSE_STORE.add_listener(log_token_collisions)


# Course logos are served from the config store (`logos/{name}`), not from a
# mounted directory - on the server the configs live in another repository.
# Registered before the /courses/{course_id}/... routes so it wins the match.
LOGO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@app.get("/courses/logos/{name}")
def course_logo(request: Request, name: str):
    stored = get_course_store().read(f"logos/{name}") if LOGO_NAME_RE.match(name) else None
    if stored is None:
        raise HTTPException(status_code=404, detail="Логотип не найден")

    etag = f'"{stored.version}"'
    headers = {"ETag": etag, "Cache-Control": "public, max-age=3600"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)

    media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return Response(content=stored.content, media_type=media_type, headers=headers)

class AuthRequest(BaseModel):
    login: str
    password: str


class StudentRegistration(BaseModel):
    name: str = Field(..., min_length=1)
    surname: str = Field(..., min_length=1)
    patronymic: str = ""
    github: str = Field(..., min_length=1)


@app.get("/")
@limiter.limit("100/minute")
async def read_index(request: Request):
    return FileResponse("dist/index.html")

def _build_admin_session(identity: AdminIdentity) -> str:
    """
    Signed value of the `admin_session` cookie: JSON {login, role, via},
    encoded like the OAuth `state` (docs/MULTI_TEACHER_PLAN.md §5).
    """
    payload = json.dumps(identity.to_dict()).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload).decode("ascii")
    return signer.sign(payload_b64.encode("ascii")).decode("ascii")


def _parse_admin_session(cookie: str) -> AdminIdentity | None:
    """
    Verify and decode an `admin_session` cookie.

    Returns:
        The identity, or None if the cookie is forged, expired, or of the old
        format (a bare signed login) - that one just means "sign in again".
    """
    try:
        payload_b64 = signer.unsign(cookie, max_age=ADMIN_SESSION_MAX_AGE).decode("ascii")
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")))
    except (BadSignature, ValueError, TypeError, UnicodeDecodeError):
        return None
    return AdminIdentity.from_dict(payload)


def _set_admin_session_cookie(response: Response, identity: AdminIdentity) -> None:
    response.set_cookie(
        key=ADMIN_SESSION_COOKIE,
        value=_build_admin_session(identity),
        httponly=True,
        max_age=ADMIN_SESSION_MAX_AGE,
        path="/",
        secure=_cookie_secure(),
    )


def _is_superadmin_login(login: str) -> bool:
    return login.casefold() in SUPERADMIN_GITHUB_LOGINS


@app.post("/admin/login")
@limiter.limit("5/minute")
def admin_login(request: Request, data: AuthRequest, response: Response):
    """
    Emergency sign-in (GitHub unavailable, OAuth App not configured):
    ADMIN_LOGIN/ADMIN_PASSWORD, with superadmin rights (§3.3 of the plan).
    """
    if data.login == ADMIN_LOGIN and data.password == ADMIN_PASSWORD:
        identity = AdminIdentity(login=data.login, role=ROLE_SUPERADMIN, via=VIA_PASSWORD)
        _set_admin_session_cookie(response, identity)
        logger.info(f"Admin sign-in: login='{identity.login}', role={identity.role}, via={identity.via}")
        return {"authenticated": True}
    logger.warning("Admin sign-in refused: wrong login or password")
    raise HTTPException(status_code=401, detail="Неверный логин или пароль")

def require_admin(request: Request) -> AdminIdentity:
    """
    Auth dependency for every admin-only endpoint (issue #52), now returning
    who is signed in (docs/MULTI_TEACHER_PLAN.md §6).

    Attached via Depends() to every admin route instead of relying on the
    frontend's ProtectedRoute alone. Routes of one particular course use
    require_course_access on top of it.
    """
    cookie = request.cookies.get(ADMIN_SESSION_COOKIE)
    if not cookie:
        raise HTTPException(status_code=401, detail="Нет сессии")
    identity = _parse_admin_session(cookie)
    if identity is None:
        raise HTTPException(status_code=401, detail="Невалидная или просроченная сессия")

    if identity.via == VIA_PASSWORD and identity.login != ADMIN_LOGIN:
        # ADMIN_LOGIN changed since this cookie was issued.
        raise HTTPException(status_code=401, detail="Невалидная сессия")

    if identity.is_superadmin and identity.via == VIA_GITHUB and not _is_superadmin_login(identity.login):
        # Removed from SUPERADMIN_GITHUB_LOGINS after signing in: the right is
        # gone now, not when the cookie expires.
        logger.warning(f"Superadmin session of '{identity.login}' refused: no longer in SUPERADMIN_GITHUB_LOGINS")
        raise HTTPException(status_code=401, detail="Невалидная сессия")

    return identity


# Same answer for a course that does not exist and for someone else's course,
# so the admin API never confirms that another teacher's course exists (§6).
COURSE_NOT_FOUND_DETAIL = "Курс не найден"
JOB_NOT_FOUND_DETAIL = "Работа не найдена"


def _course_info_or_none(course_id: str) -> dict | None:
    try:
        return get_course_by_id(course_id)
    except HTTPException as e:
        if e.status_code == 404:
            return None
        raise


def can_access_course(identity: AdminIdentity, course_id: str, course_info: dict | None = None) -> bool:
    """
    Superadmin - any course; teacher - a course listing their login in
    `course.github.teachers`, checked against the config as it is now.
    """
    if identity.is_superadmin:
        return True
    if course_info is None:
        course_info = _course_info_or_none(course_id)
    return course_info is not None and is_course_teacher(course_info, identity.login)


def require_course_access(
    request: Request,
    course_id: str,
    identity: AdminIdentity = Depends(require_admin),
) -> AdminIdentity:
    """
    Dependency for the admin routes of one course: 404 - the same answer as
    for a course that does not exist - unless the signed-in user may manage it.
    """
    course_info = _course_info_or_none(course_id)
    if course_info is None:
        raise HTTPException(status_code=404, detail=COURSE_NOT_FOUND_DETAIL)
    if not can_access_course(identity, course_id, course_info):
        logger.warning(f"Course access refused: login='{identity.login}', course_id='{course_id}'")
        raise HTTPException(status_code=404, detail=COURSE_NOT_FOUND_DETAIL)
    return identity


def _require_job_access(identity: AdminIdentity, job, job_id: str) -> None:
    """A background job of a course the user can't manage looks like an unknown job_id."""
    if job is None:
        raise HTTPException(status_code=404, detail=JOB_NOT_FOUND_DETAIL)
    if not can_access_course(identity, job.course_id):
        logger.warning(
            f"Job access refused: login='{identity.login}', job_id='{job_id}', course_id='{job.course_id}'"
        )
        raise HTTPException(status_code=404, detail=JOB_NOT_FOUND_DETAIL)


@app.get("/admin/check-auth")
@limiter.limit("30/minute")
def check_auth(request: Request, admin: AdminIdentity = Depends(require_admin)):
    return {"authenticated": True, **admin.to_dict()}

@app.post("/admin/logout")
@limiter.limit("30/minute")
def logout(request: Request, response: Response):
    response.delete_cookie(ADMIN_SESSION_COOKIE, path="/")
    return {"message": "Logged out"}


def _course_list_item(course_id: str, course_info: dict) -> dict:
    """One element of the course lists - public GET /courses and GET /admin/courses."""
    meta = course_info["_meta"]
    return {
        "id": course_id,
        "name": course_info.get("name", "Unknown"),
        "university": course_info.get("university", ""),
        "semester": course_info.get("semester", "Unknown"),
        "logo": meta["logo"],  # Logo from index, not course file
        "email": course_info.get("email", ""),
        "status": meta["status"],
        "priority": meta["priority"],
        "featured": meta["featured"],
    }


def _sort_course_list(courses: list[dict]) -> list[dict]:
    # Sort by priority (descending), then by name
    courses.sort(key=lambda x: (-x["priority"], x["name"]))
    return courses


@app.get("/admin/courses")
@limiter.limit("60/minute")
def admin_list_courses(request: Request, admin: AdminIdentity = Depends(require_admin)):
    """
    Courses the signed-in user may manage, of every status - hidden and
    archived included (§7.1 of the plan). The public GET /courses is unchanged.
    """
    courses = [
        _course_list_item(course_id, course_info)
        for course_id, course_info in iter_course_configs()
        if can_access_course(admin, course_id, course_info)
    ]
    return _sort_course_list(courses)


@app.get("/courses")
@limiter.limit("100/minute")
def get_courses(request: Request, status: str = "active"):
    """
    Get courses filtered by status

    Args:
        status: Filter by status (active, archived, all). Default: active
    """
    courses = []

    for course_id, course_info in iter_course_configs():
        # Filter by status
        if status != "all" and course_info["_meta"]["status"] != status:
            continue
        courses.append(_course_list_item(course_id, course_info))

    return _sort_course_list(courses)


def parse_lab_id(lab_id: str) -> int:
    match = re.search(r"\d+", lab_id)
    if not match:
        raise HTTPException(status_code=400, detail="Некорректный lab_id")
    return int(match.group(0))


def optional_lab_number(lab_id: str) -> int | None:
    """
    The lab's number, or None when its identifier has none.

    A lab key doesn't have to be a number - "quiz" is a perfectly good key -
    and the number is only a fallback for placing the grade column when the
    lab has no `short-name`. Refusing the whole request over it (what
    parse_lab_id does) broke bulk grading of a test: the 400 was raised after
    the job had been registered, so nothing ran it and the group stayed
    locked behind HTTP 409.
    """
    match = re.search(r"\d+", lab_id)
    return int(match.group(0)) if match else None


def find_lab_config(labs: dict, lab_id: str) -> tuple[str, dict] | None:
    r"""
    Найти лабораторную по идентификатору, которым её назвал вызывающий.

    Одна и та же лаба адресуется тремя разными способами:
      - ключом из YAML ("01", "1") - URL /join и админки;
      - коротким именем ("ЛР0.1", "ЛР1") - интерфейс проверки, потому что
        GET /courses/{id}/groups/{gid}/labs отдаёт именно short-name;
      - произвольной строкой с числом ("lab3") - исторические вызовы.

    Сопоставление по одному лишь числу (прежнее `labs[str(parse_lab_id(...))]`)
    склеивает разные лабы: int("01") == 1 делает ключ "01" недостижимым, а
    re.search(r"\d+", "ЛР0.1") останавливается на "0", из-за чего ЛР0.1
    разрешалась в ЛР0 - чужой github-prefix и чужой столбец в таблице.

    Returns:
        (ключ в конфиге, конфиг лабы) или None, если лаба не найдена
    """
    if not isinstance(labs, dict):
        return None

    if lab_id in labs:
        return lab_id, labs[lab_id]

    for key, config in labs.items():
        if isinstance(config, dict) and config.get("short-name") == lab_id:
            return str(key), config

    # Запасной путь для строк, которые не являются ни ключом, ни коротким
    # именем ("lab3"). Неоднозначные случаи выше уже разобраны точным
    # совпадением, так что сюда доходят только однозначные.
    match = re.search(r"\d+", lab_id)
    if match:
        numeric_key = str(int(match.group(0)))
        if numeric_key in labs:
            return numeric_key, labs[numeric_key]

    return None

def find_visible_lab_config(
    course_info: dict,
    lab_id: str,
    now: datetime | None = None,
) -> tuple[str, dict] | None:
    """
    Найти лабораторную, которая уже открыта для студентов.

    Обёртка над find_lab_config, которая пропускает:
      - лабы, не достигшие `join.opens-at` (у секретной лабы отсутствие
        `opens-at` тоже означает «ещё не открыта», см. JoinWindow);
      - лабы с неразбираемой секцией `join` - конфигурация сломана, и
        безопаснее спрятать работу, чем гадать, что имелось в виду (ошибка
        при этом попадает в лог при старте, см. warn_about_join_links).

    После `closes-at` лаба остаётся видимой: работы сдают как раз после
    окончания контрольной, закрывается только выдача репозиториев.

    Вызывающий обязан ответить на None ровно так же, как на несуществующую
    лабу: одинаковый код и одинаковое тело ответа. Иначе публичный эндпоинт
    становится оракулом, подтверждающим существование контрольной, ради
    устранения которого секретные ссылки и сделаны
    (docs/SECRET_JOIN_LINKS_PLAN.md §5, §7.2).

    Админские пути, /j/{token} и массовая проверка продолжают пользоваться
    прямым find_lab_config: окно на них не распространяется.

    Returns:
        (ключ в конфиге, конфиг лабы) или None
    """
    resolved = find_lab_config(course_info.get("labs", {}), lab_id)
    if not resolved:
        return None

    lab_key, lab_config = resolved
    try:
        window = parse_window(lab_config, course_info.get("timezone"))
    except JoinConfigError as e:
        logger.warning(f"Лаба '{lab_key}' скрыта из публичных путей: {e}")
        return None

    if not window.is_visible(now):
        return None

    return lab_key, lab_config


def find_public_lab_config(
    course_info: dict,
    lab_id: str,
    now: datetime | None = None,
) -> tuple[str, dict] | None:
    """
    То же, что find_visible_lab_config, но дополнительно прячет лабы с
    `join.link: secret`.

    Разница нужна ровно в одном месте: адрес `/join/{курс}/{лаба}` для
    секретной лабы не работает НИКОГДА, а список работ и самостоятельная
    проверка после открытия работают - иначе студент не сдал бы контрольную
    (§5 плана).
    """
    resolved = find_visible_lab_config(course_info, lab_id, now)
    if resolved is None or is_secret_lab(resolved[1]):
        return None
    return resolved


def visible_labs(course_info: dict, now: datetime | None = None) -> list[dict]:
    """Конфиги лаб курса, открытых студенту сейчас (см. find_visible_lab_config)."""
    labs = course_info.get("labs", {})
    if not isinstance(labs, dict):
        return []

    visible = []
    for lab_key in labs:
        resolved = find_visible_lab_config(course_info, str(lab_key), now)
        if resolved is not None:
            visible.append(resolved[1])
    return visible


@app.get("/courses/{course_id}")
@limiter.limit("100/minute")
def get_course(request: Request, course_id: str):
    course_info = get_course_by_id(course_id)

    return {
        "id": course_id,
        "config": course_info["_meta"]["filename"],
        "name": course_info.get("name", "Unknown"),
        "university": course_info.get("university", ""),
        "semester": course_info.get("semester", "Unknown"),
        "email": course_info.get("email", "Unknown"),
        "github-organization": course_info.get("github", {}).get("organization", "Unknown"),
        "google-spreadsheet": course_info.get("google", {}).get("spreadsheet", "Unknown"),
        "status": course_info["_meta"]["status"],
        "priority": course_info["_meta"]["priority"],
    }

@app.delete("/courses/{course_id}")
@limiter.limit("20/minute")
def delete_course(request: Request, course_id: str, admin: AdminIdentity = Depends(require_course_access)):
    """
    Mark course as hidden in index (soft delete)
    The course file is preserved in repository
    """
    store = get_course_store()
    index_file = store.read(INDEX_FILENAME)
    index_data = parse_course_index(index_file)

    # Find course in index
    course_found = False
    for entry in index_data.get("courses", []):
        if entry.get("id") == course_id:
            entry["status"] = "hidden"
            course_found = True
            break

    if not course_found:
        raise HTTPException(status_code=404, detail="Курс не найден")

    _store_write(
        {INDEX_FILENAME: _dump_index(index_data)},
        {INDEX_FILENAME: index_file.version},
        f"{course_id}: курс скрыт",
        admin,
    )

    return {"message": "Курс успешно скрыт (файл сохранен в репозитории)"}


STORE_CONFLICT_DETAIL = (
    "Конфигурацию курса изменил другой пользователь. Скопируйте свои правки и обновите страницу"
)
STORE_UNAVAILABLE_DETAIL = "Хранилище конфигураций недоступно, изменения не сохранены"


def _store_write(changes: dict, expected: dict, message: str, admin: AdminIdentity) -> None:
    """
    One write to the config store (one commit on GitHub), authored by the
    signed-in user. Store errors become the HTTP answers of §7.1 of
    docs/COURSE_STORAGE_PLAN.md.
    """
    try:
        get_course_store().write(changes, expected, message, admin.login)
    except StoreConflictError as e:
        logger.info(f"Config store conflict on {e} ({message}, login='{admin.login}')")
        raise HTTPException(status_code=409, detail=STORE_CONFLICT_DETAIL)
    except StoreUnavailableError as e:
        logger.error(f"Config store unavailable ({message}, login='{admin.login}'): {e}")
        raise HTTPException(status_code=503, detail=STORE_UNAVAILABLE_DETAIL)


def _dump_index(index_data: dict) -> bytes:
    return yaml.dump(index_data, allow_unicode=True, sort_keys=False).encode("utf-8")


def _read_course_file(course_id: str):
    """The stored file of a course (content + version) and its filename."""
    course_info = get_course_by_id(course_id)
    filename = course_info["_meta"]["filename"]
    stored = get_course_store().read(filename)
    if stored is None:
        raise HTTPException(status_code=404, detail="Файл курса не найден")
    return filename, stored


def _parse_yaml_or_none(content: bytes):
    try:
        return yaml.safe_load(content)
    except yaml.YAMLError:
        return None


COMMIT_MESSAGE_MAX_LENGTH = 200


def _commit_message(course_id: str, default: str, custom: str | None) -> str:
    """
    `{course_id}: {what}` - the teacher's own description of the change when
    given, the generic one otherwise. One line: the course prefix keeps
    `git log` of the config repo readable whoever wrote the message.
    """
    text = " ".join((custom or "").split())
    return f"{course_id}: {text[:COMMIT_MESSAGE_MAX_LENGTH] if text else default}"


class EditCourseRequest(BaseModel):
    content: str
    # Version of the file the editor loaded (GET .../edit) - a save over a
    # newer version is a conflict, not a silent overwrite.
    version: str
    # Optional description of the change - becomes the commit message.
    message: str | None = None


@app.get("/courses/{course_id}/edit")
@limiter.limit("30/minute")
def edit_course_get(request: Request, course_id: str, admin: AdminIdentity = Depends(require_course_access)):
    """Получить YAML содержимое курса для редактирования"""
    filename, stored = _read_course_file(course_id)
    return {"filename": filename, "content": stored.text, "version": stored.version}


def _labs_of(course_data) -> dict:
    """Секция labs разобранного YAML курса, или пустой словарь."""
    if not isinstance(course_data, dict):
        return {}
    course = course_data.get("course")
    if not isinstance(course, dict):
        return {}
    labs = course.get("labs")
    return labs if isinstance(labs, dict) else {}


def _validate_join_sections(new_data, old_data) -> None:
    """
    Проверить секции `join` сохраняемого конфига (§7.2 плана).

    Файл читается на каждый запрос и не кэшируется, поэтому сохранение с
    испорченной секцией `join` ломает /j/{token} немедленно и до следующей
    правки - проверять надо до записи, а не при старте.

    Отдельно запрещается уменьшать `join.revision`: это воскресило бы уже
    отозванную ссылку. Когда конфиги переедут в версионируемое хранилище,
    та же проверка понадобится и восстановлению версии (§13).

    Raises:
        HTTPException(400): секция не разбирается или ревизия уменьшена
    """
    new_course = new_data.get("course") if isinstance(new_data, dict) else None
    timezone_str = new_course.get("timezone") if isinstance(new_course, dict) else None

    old_labs = _labs_of(old_data)

    for lab_key, lab_config in _labs_of(new_data).items():
        try:
            settings = parse_join_config(lab_config, timezone_str)
        except JoinConfigError as e:
            raise HTTPException(status_code=400, detail=f"Лаба '{lab_key}': {e}")

        try:
            old_settings = parse_join_config(old_labs.get(str(lab_key)) or old_labs.get(lab_key))
        except JoinConfigError:
            # Прежний конфиг сам был испорчен - сравнивать не с чем,
            # сохранение исправленной версии блокировать нельзя.
            continue

        if settings.revision < old_settings.revision:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Лаба '{lab_key}': join.revision нельзя уменьшать "
                    f"({old_settings.revision} -> {settings.revision}) - это вернуло бы к жизни "
                    "уже отозванную ссылку"
                ),
            )


TEACHER_NOT_LISTED_DETAIL = "Добавьте свой GitHub-логин в course.github.teachers"


def _validate_teacher_keeps_access(admin: AdminIdentity, new_data) -> None:
    """
    A teacher (not a superadmin) may not save a course without themselves in
    `course.github.teachers` - that would lock them out of it (§7.2 of the plan).

    Raises:
        HTTPException(400)
    """
    if admin.is_superadmin:
        return
    if not is_teacher_in_upload(new_data, admin.login):
        raise HTTPException(status_code=400, detail="Нельзя удалить себя из преподавателей курса")


def _validate_team_sections(new_data) -> None:
    """A broken `team` section blocks the save instead of only reaching the startup log."""
    for lab_key, lab_config in _labs_of(new_data).items():
        if not is_team_lab(lab_config):
            continue
        try:
            parse_team_config(lab_config)
        except TeamConfigError as e:
            raise HTTPException(status_code=400, detail=f"Лаба '{lab_key}': {e}")


def validate_course_change(course_id: str | None, new_text, old_data, identity: AdminIdentity):
    """
    Checks before any course file is written - save, upload and restore alike
    (docs/COURSE_STORAGE_PLAN.md §6):

    1. YAML parses and has a `course` mapping;
    2. `join` sections parse and `join.revision` does not go down (a restored
       old version too - it would revive a revoked link);
    3. `team` sections parse;
    4. a teacher does not remove themselves from `teachers`.

    Returns:
        The parsed YAML

    Raises:
        HTTPException(400)
    """
    try:
        new_data = yaml.safe_load(new_text)
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"Ошибка в YAML формате: {str(e)}")

    if not isinstance(new_data, dict) or not isinstance(new_data.get("course"), dict):
        raise HTTPException(status_code=400, detail="Некорректная структура курса: отсутствует ключ 'course'")

    _validate_join_sections(new_data, old_data)
    _validate_team_sections(new_data)
    _validate_teacher_keeps_access(identity, new_data)
    return new_data


@app.put("/courses/{course_id}/edit")
@limiter.limit("20/minute")
def edit_course_put(
    request: Request,
    course_id: str,
    data: EditCourseRequest,
    admin: AdminIdentity = Depends(require_course_access),
):
    """Сохранить изменения в YAML файле курса"""
    filename, stored = _read_course_file(course_id)
    validate_course_change(course_id, data.content, _parse_yaml_or_none(stored.content), admin)

    _store_write(
        {filename: data.content.encode("utf-8")},
        {filename: data.version},
        _commit_message(course_id, "правка через админку", data.message),
        admin,
    )
    return {"message": "Изменения успешно сохранены"}


# ---------------------------------------------------------------------------
# Version history of a course file (docs/COURSE_STORAGE_PLAN.md §7.2)
# ---------------------------------------------------------------------------

REVISION_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
HISTORY_UNSUPPORTED_DETAIL = "История версий недоступна для этого хранилища"


def _history_store():
    store = get_course_store()
    if not store.supports_history:
        raise HTTPException(status_code=404, detail=HISTORY_UNSUPPORTED_DETAIL)
    return store


def _read_revision(store, filename: str, sha: str):
    if not REVISION_SHA_RE.match(sha):
        raise HTTPException(status_code=404, detail="Версия не найдена")
    try:
        stored = store.read_at(filename, sha)
    except StoreUnavailableError as e:
        logger.error(f"Config store unavailable reading {filename}@{sha}: {e}")
        raise HTTPException(status_code=503, detail="Хранилище конфигураций недоступно")
    if stored is None:
        raise HTTPException(status_code=404, detail="Версия не найдена")
    return stored


@app.get("/admin/courses/{course_id}/history")
@limiter.limit("30/minute")
def course_history(request: Request, course_id: str, admin: AdminIdentity = Depends(require_course_access)):
    """Versions of the course file, newest first: sha, date, author, message."""
    store = _history_store()
    filename = get_course_by_id(course_id)["_meta"]["filename"]
    try:
        revisions = store.history(filename)
    except StoreUnavailableError as e:
        logger.error(f"Config store unavailable reading history of {filename}: {e}")
        raise HTTPException(status_code=503, detail="Хранилище конфигураций недоступно")
    return [revision.to_dict() for revision in revisions]


@app.get("/admin/courses/{course_id}/history/{sha}")
@limiter.limit("60/minute")
def course_history_version(
    request: Request, course_id: str, sha: str, admin: AdminIdentity = Depends(require_course_access)
):
    """The course file as it was in one version (read-only)."""
    store = _history_store()
    filename = get_course_by_id(course_id)["_meta"]["filename"]
    stored = _read_revision(store, filename, sha)
    return {"sha": sha, "filename": filename, "content": stored.text}


class RestoreCourseRequest(BaseModel):
    sha: str
    # Version of the current file the teacher saw, as for a save
    version: str
    message: str | None = None


@app.post("/admin/courses/{course_id}/restore")
@limiter.limit("10/minute")
def course_restore(
    request: Request,
    course_id: str,
    body: RestoreCourseRequest,
    admin: AdminIdentity = Depends(require_course_access),
):
    """Save the content of an old version as a new version - same checks as a save."""
    store = _history_store()
    filename, current = _read_course_file(course_id)
    old_version = _read_revision(store, filename, body.sha)

    validate_course_change(course_id, old_version.content, _parse_yaml_or_none(current.content), admin)
    _store_write(
        {filename: old_version.content},
        {filename: body.version},
        _commit_message(course_id, f"восстановлена версия {body.sha[:7]}", body.message),
        admin,
    )
    return {"message": "Версия восстановлена"}


@app.get("/courses/{course_id}/groups")
@limiter.limit("10/minute")
def get_course_groups(request: Request, course_id: str):
    course_info = get_course_by_id(course_id)
    spreadsheet_id = course_info.get("google", {}).get("spreadsheet")
    info_sheet = course_info.get("google", {}).get("info-sheet")

    if not spreadsheet_id:
        raise HTTPException(status_code=400, detail="Spreadsheet ID not found in course config")


    client = sheets_client()

    try:
        spreadsheet = client.open_by_key(spreadsheet_id)
        sheet_names = [sheet.title for sheet in spreadsheet.worksheets() if sheet.title != info_sheet]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch sheets: {str(e)}")

    return sheet_names


@app.get("/courses/{course_id}/groups/{group_id}/labs")
@limiter.limit("10/minute")
def get_course_labs(request: Request, course_id: str, group_id: str):
    course_info = get_course_by_id(course_id)
    spreadsheet_id = course_info.get("google", {}).get("spreadsheet")
    # Работа, не достигшая join.opens-at, в список не попадает: до публикации
    # её не должно быть видно даже по названию столбца (§5, §7.2 плана).
    labs = [lab["short-name"] for lab in visible_labs(course_info) if "short-name" in lab]

    if not spreadsheet_id or not labs:
        raise HTTPException(status_code=400, detail="Missing spreadsheet ID or labs in config")


    client = sheets_client()

    try:
        spreadsheet = client.open_by_key(spreadsheet_id)
        sheet = spreadsheet.worksheet(group_id)


        headers = sheet.row_values(2)[2:]
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Group not found in spreadsheet: {str(e)}")

    available_labs = [lab for lab in labs if lab in headers]
    return available_labs


@app.post("/courses/{course_id}/groups/{group_id}/register")
@limiter.limit("10/minute")
def register_student(request: Request, course_id: str, group_id: str, student: StudentRegistration):
    # Build full name first for consistent logging
    full_name = f"{student.surname} {student.name} {student.patronymic}".strip()

    logger.info(f"Registration attempt - Course: {course_id}, Group: {group_id}, Full name: '{full_name}', GitHub: {student.github}")
    logger.debug(f"Input data - Surname: '{student.surname}', Name: '{student.name}', Patronymic: '{student.patronymic}'")

    try:
        course_info = get_course_by_id(course_id)
        spreadsheet_id = course_info.get("google", {}).get("spreadsheet")
        # Get column index (0-based in config, convert to 1-based for gspread)
        student_col_config = course_info.get("google", {}).get("student-name-column", 1)
        student_col = student_col_config + 1  # gspread uses 1-based indexing

        logger.debug(f"student-name-column from config: {student_col_config} (0-based) -> gspread column: {student_col} (1-based)")

        if not spreadsheet_id:
            logger.error(f"Spreadsheet ID not found for course {course_id}")
            raise HTTPException(status_code=400, detail="Spreadsheet ID not found in course config")

        client = sheets_client()

        try:
            spreadsheet = client.open_by_key(spreadsheet_id)
            sheet = spreadsheet.worksheet(group_id)
        except Exception as e:
            logger.error(f"Group '{group_id}' not found in spreadsheet for course {course_id}: {str(e)}")
            raise HTTPException(status_code=404, detail="Group not found in spreadsheet")

        logger.info(f"Searching for student '{full_name}' in column {student_col}")

        student_list = sheet.col_values(student_col)[2:]
        logger.info(f"Found {len(student_list)} students in spreadsheet")
        logger.debug(f"Student list: {student_list[:5]}..." if len(student_list) > 5 else f"Student list: {student_list}")

        # Check for exact match
        if full_name not in student_list:
            logger.warning(f"Student '{full_name}' not found in group {group_id}")
            # Log similarity for debugging
            similar = [s for s in student_list if student.surname in s]
            if similar:
                logger.info(f"Found {len(similar)} students with matching surname: {similar}")
            logger.debug(f"Search string length: {len(full_name)}, repr: {repr(full_name)}")
            if student_list:
                logger.debug(f"First student in list - length: {len(student_list[0])}, repr: {repr(student_list[0])}")
            raise HTTPException(status_code=404, detail="Студент не найден")

        row_idx = student_list.index(full_name) + 3
        logger.info(f"Student found at row {row_idx}")

        header_row = sheet.row_values(1)
        try:
            github_col_idx = header_row.index("GitHub") + 1
        except ValueError:
            logger.error(f"'GitHub' column not found in spreadsheet headers")
            raise HTTPException(status_code=400, detail="Столбец 'GitHub' не найден в таблице")

        try:
            github_response = requests.get(
                f"https://api.github.com/users/{student.github}", timeout=GITHUB_REQUEST_TIMEOUT
            )
            if github_response.status_code != 200:
                logger.warning(f"GitHub user '{student.github}' not found (status: {github_response.status_code})")
                raise HTTPException(status_code=404, detail="Пользователь GitHub не найден")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error checking GitHub user '{student.github}': {str(e)}")
            raise HTTPException(status_code=500, detail="Ошибка проверки GitHub пользователя")

        existing_github = sheet.cell(row_idx, github_col_idx).value

        if not existing_github:
            sheet.update_cell(row_idx, github_col_idx, student.github)
            logger.info(f"Successfully registered GitHub '{student.github}' for student '{full_name}'")
            return {"status": "registered", "message": "Аккаунт GitHub успешно задан"}

        if existing_github == student.github:
            logger.info(f"Student '{full_name}' already registered with GitHub '{student.github}'")
            return {
                "status": "already_registered",
                "message": "Этот аккаунт GitHub уже был указан ранее для этого же студента"
            }

        # Конфликт: студент пытается указать другой аккаунт
        logger.warning(f"GitHub conflict for '{full_name}': existing='{existing_github}', attempted='{student.github}'")
        raise HTTPException(
            status_code=409,
            detail="Аккаунт GitHub уже был указан ранее. Для изменения аккаунта обратитесь к преподавателю"
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Unexpected error during registration: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Внутренняя ошибка сервера: {str(e)}")


class GradeRequest(BaseModel):
    github: str = Field(..., min_length=1)

@app.post("/courses/{course_id}/groups/{group_id}/labs/{lab_id}/grade")
@limiter.limit("10/minute")
def grade_lab(request: Request, course_id: str, group_id: str, lab_id: str, grade_request: GradeRequest):
    """
    Grade a lab submission by checking GitHub repository and CI status.

    The grading decision itself lives in grading.bulk.evaluate_student, shared
    with the bulk admin run; this endpoint supplies the spreadsheet context and
    translates the outcome into an HTTP response.

    Flow (preserves original behavior):
    1. GitHub checks (files, workflows, commits, forbidden mods)
    2. CI evaluation
    3. Return early for errors/pending (no Sheets connection needed)
    4. Connect to Sheets only when we have a result to write
    """
    logger.info(f"Grading attempt - Course: {course_id}, Group: {group_id}, Lab: {lab_id}, GitHub: {grade_request.github}")

    try:
        # Load course and lab configuration
        course_info = get_course_by_id(course_id)
        org = course_info.get("github", {}).get("organization")
        spreadsheet_id = course_info.get("google", {}).get("spreadsheet")

        # lab_id приходит из интерфейса как short-name ("ЛР0.1"), а из прочих
        # вызовов - как ключ конфига. Разбор по числу выбирал не ту лабу,
        # см. find_lab_config.
        #
        # Лаба, не достигшая join.opens-at, отвечает здесь тем же, чем и
        # несуществующая: публичная проверка не должна подтверждать, что
        # контрольная существует (§5 плана). Массовая проверка из админки
        # окном не ограничена и резолвит лабу напрямую.
        resolved = find_visible_lab_config(course_info, lab_id)
        if not resolved:
            logger.info(f"Lab '{lab_id}' is not available in course {course_id}")
            raise HTTPException(status_code=404, detail="Лабораторная работа не найдена")
        lab_key, lab_config_dict = resolved
        repo_prefix = lab_config_dict.get("github-prefix")

        logger.debug(f"Looking for lab config by '{lab_id}', resolved key: {lab_key!r}, found: {bool(lab_config_dict)}")

        if not all([org, spreadsheet_id, repo_prefix]):
            logger.error(f"Missing course configuration for {course_id}: org={org}, spreadsheet={spreadsheet_id}, repo_prefix={repo_prefix}")
            raise HTTPException(status_code=400, detail="Missing course configuration")

        # Create grader and do GitHub checks FIRST (before Sheets connection)
        github_client = GitHubClient(GITHUB_TOKEN)
        grader = LabGrader(github_client)

        username = grade_request.github

        # Where the grade goes once evaluate_student produces one. Filled in by
        # load_sheet_context(), which only runs if we get that far.
        target: dict = {}

        def load_sheet_context() -> SheetContext:
            """Open the group's sheet and read everything the grading needs from it."""
            logger.info(f"Connecting to Google Sheets for group {group_id}")
            client = sheets_client()

            try:
                spreadsheet = client.open_by_key(spreadsheet_id)
                sheet = spreadsheet.worksheet(group_id)
                logger.info(f"Successfully opened worksheet '{group_id}'")
            except Exception as e:
                logger.error(f"Failed to open worksheet '{group_id}': {str(e)}")
                raise HTTPException(status_code=404, detail="Группа не найдена в Google Таблице")

            # Get decimal separator from spreadsheet locale
            decimal_separator = get_decimal_separator(spreadsheet)
            logger.info(f"Using decimal separator: '{decimal_separator}'")

            # Find GitHub column and student row
            header_row = sheet.row_values(1)
            try:
                github_col_idx = header_row.index("GitHub") + 1
            except ValueError:
                logger.error(f"'GitHub' column not found in spreadsheet headers")
                raise HTTPException(status_code=400, detail="Столбец 'GitHub' не найден")

            github_values = sheet.col_values(github_col_idx)[2:]
            row_idx = find_student_row(github_values, username)

            if row_idx is None:
                logger.warning(f"GitHub username '{username}' not found in spreadsheet for group {group_id}")
                raise HTTPException(status_code=404, detail="GitHub логин не найден в таблице. Зарегистрируйтесь.")

            # Find lab column
            lab_short_name = lab_config_dict.get("short-name")
            if lab_short_name:
                lab_col = find_lab_column_by_name(sheet, lab_short_name)
                if lab_col:
                    logger.info(f"Found lab column '{lab_short_name}' at column {lab_col}")
                else:
                    logger.error(f"Lab column '{lab_short_name}' not found in spreadsheet")
                    raise HTTPException(status_code=400, detail=f"Столбец '{lab_short_name}' не найден в таблице")
            else:
                logger.warning(f"Lab config for '{lab_id}' is missing 'short-name', using offset calculation")
                lab_offset = course_info.get("google", {}).get("lab-column-offset", 1)
                # Номер берём из ключа конфига: строка клиента может быть short-name.
                lab_number = parse_lab_id(lab_key or lab_id)
                lab_col = calculate_lab_column(lab_number, lab_offset)
                logger.info(f"Calculated lab column using offset: {lab_offset} + {lab_number} = {lab_col}")

            # Get current cell value for protection check
            current_value = sheet.cell(row_idx, lab_col).value or ""
            logger.info(f"Current cell value at row {row_idx}, column {lab_col}: '{current_value}'")

            # Student order is only read when the TASKID check applies to this lab
            student_order = None
            task_id_column = taskid_column(course_info, lab_config_dict)
            if task_id_column is not None:
                student_order = get_student_order(sheet, row_idx, task_id_column)

            # Deadline for penalty calculation, in the course timezone
            timezone_str = course_info.get("timezone")
            deadline = get_deadline_from_sheet(sheet, lab_col, deadline_row=1, timezone_str=timezone_str)

            target["sheet"] = sheet
            target["row"] = row_idx
            target["col"] = lab_col

            return SheetContext(
                current_cell_value=current_value,
                student_order=student_order,
                deadline=deadline,
                decimal_separator=decimal_separator,
            )

        # A team lab has one repository per team, not per student: find the
        # student's team and grade that repository, writing the result only
        # into this student's own row (docs/TEAM_ASSIGNMENTS_PLAN.md §10.2).
        team_repo_name = None
        if is_team_lab(lab_config_dict):
            registry = TeamRegistry(github_client)
            teams = registry.list_teams(
                org, repo_prefix, _course_teachers(course_info)
            )
            if teams is None:
                raise HTTPException(
                    status_code=502,
                    detail="Не удалось получить список команд с GitHub. Попробуйте ещё раз позже",
                )
            team = registry.find_member_team(teams, username)
            if team is None:
                raise HTTPException(
                    status_code=404,
                    detail="Вы ещё не состоите в команде для этой лабораторной работы",
                )
            too_small = team_too_small_message(team, parse_team_config(lab_config_dict))
            if too_small:
                logger.info(f"Team {team.slug} of '{username}' is below team.size-min")
                raise HTTPException(status_code=400, detail=too_small)
            team_repo_name = team.repo_name
            logger.info(f"Grading team repository {org}/{team_repo_name} for '{username}'")

        outcome = evaluate_student(
            grader, org, username, lab_config_dict, course_info, load_sheet_context,
            repo_name=team_repo_name,
        )

        if outcome.status == "error":
            # Use 404 for "no commits" and 403 for forbidden edits, as before
            if outcome.error_code == "NO_COMMITS":
                status_code = 404
            elif outcome.error_code == "FORBIDDEN_MODIFICATION":
                status_code = 403
            else:
                status_code = 400
            raise HTTPException(status_code=status_code, detail=outcome.message)

        if outcome.status == "pending":
            return {
                "status": "pending",
                "message": outcome.message,
                "passed": outcome.passed,
                "checks": outcome.checks
            }

        if outcome.status == "rejected":
            response = {
                "status": "rejected",
                "result": outcome.current_grade,
                "message": outcome.message,
                "passed": outcome.passed,
                "checks": outcome.checks,
                "current_grade": outcome.current_grade
            }
            if outcome.score is not None:
                response["score"] = outcome.score
            return response

        # Update Google Sheets with new grade
        logger.info(f"Updating cell at row {target['row']}, column {target['col']} with result '{outcome.cell_value}'")
        target["sheet"].update_cell(target["row"], target["col"], outcome.cell_value)
        logger.info(f"Successfully updated grade for '{username}' in lab {lab_id}")

        response = {
            "status": "updated",
            "result": outcome.cell_value,
            "message": outcome.message,
            "passed": outcome.passed,
            "checks": outcome.checks
        }
        if outcome.score is not None:
            response["score"] = outcome.score
        return response
    except HTTPException:
        raise
    except requests.RequestException as e:
        # Таймаут или обрыв связи с GitHub - не внутренняя ошибка сервиса:
        # студенту нужно предложить повторить, а не "Внутреннюю ошибку".
        logger.error(
            f"GitHub API request failed while grading {grade_request.github} "
            f"in {course_id}/{lab_id}: {e}"
        )
        raise HTTPException(
            status_code=502,
            detail="GitHub не ответил вовремя. Попробуйте запустить проверку ещё раз",
        )
    except Exception as e:
        logger.exception(f"Unexpected error during grading: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Внутренняя ошибка сервера: {str(e)}")



# ---------------------------------------------------------------------------
# /join: automatic student repo creation (replaces GitHub Classroom)
# See docs/REPO_GENERATION_PLAN.md for the full design.
# ---------------------------------------------------------------------------

# Valid values of a lab's `repo-provisioning` config field (see docs/COURSE_CONFIG.md).
# "template" is the default (backward-compatible) - GitHub's `generate` API.
# "fork" creates a real fork of template-repo instead (issue #51).
REPO_PROVISIONING_MODES = {"template", "fork"}


def _load_lab_for_join(
    course_id: str,
    lab_id: str,
    public: bool = True,
) -> tuple[dict, str, dict, str, TeamConfig | None]:
    """
    Load course/lab config needed by the /join flow.

    Args:
        public: resolve the lab the way a student without a secret link sees
            it - a lab with `join.link: secret` and a lab that has not
            reached `join.opens-at` are then indistinguishable from a lab
            that does not exist (same 404, same body). Callers that already
            hold the secret (the /j/{token} endpoints and the OAuth callback,
            which reads the lab out of a signed `state`) pass False and check
            the window themselves.

    Returns:
        (course_info, lab_key, lab_config, github_organization, team_config).
        `lab_key` is the lab's canonical key in the course YAML: one lab is
        reachable through several spellings of lab_id ("5", "05", "ЛР5"), and
        anything that keys shared state by lab must use this value rather than
        the raw path segment. team_config is None for an individual lab and a
        TeamConfig for a team one (docs/TEAM_ASSIGNMENTS_PLAN.md §4).

    Raises:
        HTTPException: 404 for unknown course/lab, 400 if the lab has no
        `template-repo` configured, has an unrecognized `repo-provisioning`
        value, has a malformed `team` section, or the course has no GitHub
        organization.
    """
    course_info = get_course_by_id(course_id)  # raises 404 if course unknown

    labs = course_info.get("labs", {})
    resolved = (
        find_public_lab_config(course_info, lab_id)
        if public
        else find_lab_config(labs, lab_id)
    )
    if not resolved:
        raise HTTPException(status_code=404, detail="Лабораторная работа не найдена")
    lab_key, lab_config = resolved

    template_repo = lab_config.get("template-repo")
    if not template_repo:
        raise HTTPException(
            status_code=400,
            detail="Для этой лабораторной работы не настроено автоматическое создание репозитория (template-repo)",
        )

    repo_provisioning = lab_config.get("repo-provisioning", "template")
    if repo_provisioning not in REPO_PROVISIONING_MODES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Некорректное значение repo-provisioning: '{repo_provisioning}' "
                f"(допустимо: {', '.join(sorted(REPO_PROVISIONING_MODES))})"
            ),
        )

    try:
        team_config = parse_team_config(lab_config)
    except TeamConfigError as e:
        # Same treatment as an unknown repo-provisioning value: a config
        # mistake answers with a clear 400, never a 500.
        raise HTTPException(status_code=400, detail=f"Некорректная настройка команд: {e}")

    org = course_info.get("github", {}).get("organization")
    if not org:
        raise HTTPException(status_code=400, detail="Для курса не настроена GitHub организация")

    return course_info, lab_key, lab_config, org, team_config


def _oauth_redirect_uri(request: Request) -> str:
    """Authorization callback URL - must exactly match the one registered with the OAuth App."""
    if GITHUB_OAUTH_CALLBACK_URL:
        return GITHUB_OAUTH_CALLBACK_URL
    return f"{str(request.base_url).rstrip('/')}/join/callback"


OAUTH_PURPOSE_JOIN = "join"
OAUTH_PURPOSE_ADMIN = "admin"
OAUTH_PURPOSE_STUDENT = "student"
OAUTH_PURPOSES = (OAUTH_PURPOSE_JOIN, OAUTH_PURPOSE_ADMIN, OAUTH_PURPOSE_STUDENT)


def _build_oauth_state(purpose: str, **payload) -> str:
    """
    Build a signed OAuth `state` param, using the same itsdangerous signer as
    admin_session (see §3.3 of docs/REPO_GENERATION_PLAN.md).

    One OAuth App and one callback URL (/join/callback) serve every sign-in -
    GitHub accepts only the registered callback or its subpaths - so `purpose`
    tells the callback what the sign-in was for (docs/MULTI_TEACHER_PLAN.md §4.1).
    """
    if purpose not in OAUTH_PURPOSES:
        raise ValueError(f"Unknown OAuth purpose: {purpose}")
    # A join state carries no `purpose`: that is how it was encoded before
    # this field existed, and _parse_oauth_state reads its absence as "join".
    fields = payload if purpose == OAUTH_PURPOSE_JOIN else {"purpose": purpose, **payload}
    data = json.dumps(fields).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(data).decode("ascii")
    return signer.sign(payload_b64.encode("ascii")).decode("ascii")


def _parse_oauth_state(state: str | None) -> tuple[str, dict]:
    """
    Verify and decode a `state` param built by _build_oauth_state.

    A state without `purpose` is a join state issued before this field
    existed: a student who went to github.com right before a deploy comes
    back without an error.

    Returns:
        (purpose, payload without `purpose`)

    Raises:
        HTTPException(400): if the state is missing, malformed, unsigned, or
        expired, or a join state lacks course_id/lab_id
    """
    try:
        payload_b64 = signer.unsign(state, max_age=JOIN_STATE_MAX_AGE).decode("ascii")
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")))
    except (BadSignature, ValueError, TypeError, KeyError):
        raise HTTPException(
            status_code=400,
            detail="Невалидная или просроченная ссылка. Запросите ссылку на подключение заново",
        )

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Невалидная ссылка")

    purpose = payload.pop("purpose", OAUTH_PURPOSE_JOIN)
    if purpose not in OAUTH_PURPOSES:
        raise HTTPException(status_code=400, detail="Невалидная ссылка")

    if purpose == OAUTH_PURPOSE_JOIN and ("course_id" not in payload or "lab_id" not in payload):
        raise HTTPException(status_code=400, detail="Невалидная ссылка")

    return purpose, payload


def _build_join_state(course_id: str, lab_id: str) -> str:
    """Signed `state` for a student's /join sign-in, carrying course_id/lab_id."""
    return _build_oauth_state(OAUTH_PURPOSE_JOIN, course_id=course_id, lab_id=lab_id)


def _build_join_session(username: str, course_id: str, lab_id: str) -> str:
    """
    Build the signed value of the `join_session` cookie.

    An individual lab finishes inside the OAuth callback, but a team lab needs
    a dialogue (show the teams, wait for the choice), so the confirmed
    username is carried in a short-lived session instead
    (docs/TEAM_ASSIGNMENTS_PLAN.md §6). Same signer and encoding as
    _build_join_state.
    """
    payload = json.dumps({
        "username": username,
        "course_id": course_id,
        "lab_id": lab_id,
    }).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload).decode("ascii")
    return signer.sign(payload_b64.encode("ascii")).decode("ascii")


def _parse_join_session(cookie: str | None) -> dict | None:
    """
    Verify and decode a `join_session` cookie.

    Returns:
        The payload, or None if the cookie is missing, forged or expired
    """
    if not cookie:
        return None
    try:
        payload_b64 = signer.unsign(cookie, max_age=JOIN_SESSION_MAX_AGE).decode("ascii")
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")))
    except (BadSignature, ValueError, TypeError, KeyError):
        return None

    if not isinstance(payload, dict) or not payload.get("username"):
        return None
    return payload


def _set_join_session_cookie(response: Response, username: str, course_id: str, lab_id: str) -> None:
    """Attach the `join_session` cookie to a response (§6 of the plan)."""
    response.set_cookie(
        key=JOIN_SESSION_COOKIE,
        value=_build_join_session(username, course_id, lab_id),
        httponly=True,
        samesite="lax",
        max_age=JOIN_SESSION_MAX_AGE,
        # "/", не "/join": за обратным прокси браузер обращается к API по
        # /api/v1/join/..., и cookie с path=/join к этим запросам не прикладывается.
        path="/",
        secure=_cookie_secure(),
    )


def require_join_session(request: Request, course_id: str, lab_id: str) -> str:
    """
    The confirmed GitHub username of the student behind a team request.

    The username comes from this cookie and from nowhere else - never from the
    request body, a query parameter or the path. That is the same requirement
    as §3.2 of docs/REPO_GENERATION_PLAN.md: an identity is only ever
    established by the server-side `code -> access_token -> GET /user`
    exchange. Accepting a username from the request would hand out access to a
    private repository under someone else's login.

    The course and lab in the cookie must match the ones in the path, so a
    session obtained for one lab cannot act on another.

    Raises:
        HTTPException(401): with the stable code SESSION_REQUIRED
    """
    payload = _parse_join_session(request.cookies.get(JOIN_SESSION_COOKIE))
    if payload is None:
        raise HTTPException(status_code=401, detail="SESSION_REQUIRED")

    if payload.get("course_id") != course_id or payload.get("lab_id") != lab_id:
        logger.warning(
            "join_session for %s/%s presented for %s/%s",
            payload.get("course_id"), payload.get("lab_id"), course_id, lab_id,
        )
        raise HTTPException(status_code=401, detail="SESSION_REQUIRED")

    return payload["username"]


def _join_result_redirect(course_id: str, lab_id: str, status: str, **extra) -> str:
    """Build the frontend result URL (/join/:courseId/:labId) the student's browser lands on."""
    params = {"status": status, **{k: v for k, v in extra.items() if v is not None}}
    base = FRONTEND_URL.rstrip("/")
    return f"{base}/join/{course_id}/{lab_id}?{urlencode(params)}"


def _secret_join_result_redirect(token: str, status: str, **extra) -> str:
    """
    Same, for a lab reached through a secret link: the student must land back
    on /j/{token} and never on /join/{course}/{lab}, which for such a lab is
    indistinguishable from a lab that does not exist.
    """
    params = {"status": status, **{k: v for k, v in extra.items() if v is not None}}
    return f"{FRONTEND_URL.rstrip('/')}/j/{token}?{urlencode(params)}"


def _result_redirect_for(
    course_id: str,
    lab_id: str,
    lab_key: str,
    lab_config: dict,
    status: str,
    **extra,
) -> str:
    """Result URL for either kind of lab - the token is recomputed, never carried in `state`."""
    if is_secret_lab(lab_config):
        token = lab_token(SECRET_KEY, course_id, lab_key, lab_config)
        return _secret_join_result_redirect(token, status, **extra)
    return _join_result_redirect(course_id, lab_id, status, **extra)


def _join_error_redirect(reason: str) -> str:
    """Результат для случая, когда course_id/lab_id ещё неизвестны (битый state)."""
    return f"{FRONTEND_URL.rstrip('/')}/join/error?{urlencode({'status': 'error', 'reason': reason})}"


def _exchange_code_for_username(code: str, redirect_uri: str) -> str | None:
    """
    Exchange an OAuth `code` for the confirmed GitHub username of the student.

    This is the ONLY source of truth for the student's identity (see §3.2 of
    the plan) - the student's access token obtained here is used for exactly
    one request (GET /user) and is never logged, stored, or returned.

    Returns:
        The confirmed GitHub login, or None if any step of the exchange failed
    """
    try:
        token_resp = requests.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data={
                "client_id": GITHUB_OAUTH_CLIENT_ID,
                "client_secret": GITHUB_OAUTH_CLIENT_SECRET,
                "code": code,
                "redirect_uri": redirect_uri,
            },
            timeout=10,
        )
    except requests.RequestException as e:
        logger.error(f"OAuth token exchange request failed: {e}")
        return None

    if token_resp.status_code != 200:
        logger.error(f"OAuth token exchange failed with status {token_resp.status_code}")
        return None

    access_token = token_resp.json().get("access_token")
    if not access_token:
        logger.error("OAuth token exchange response had no access_token")
        return None

    try:
        user_resp = requests.get(
            "https://api.github.com/user",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=10,
        )
    except requests.RequestException as e:
        logger.error(f"GitHub /user request failed: {e}")
        return None

    if user_resp.status_code != 200:
        logger.error(f"GitHub /user returned status {user_resp.status_code}")
        return None

    username = user_resp.json().get("login")
    if not username:
        logger.error("GitHub /user response had no 'login' field")
        return None

    return username


# ---------------------------------------------------------------------------
# /j/{token}: the same flow behind a secret, unguessable link.
# See docs/SECRET_JOIN_LINKS_PLAN.md. The prefix is deliberately not /join/:
# /join/{token} would collide with /join/{course_id}/{lab_id} and
# /join/callback.
# ---------------------------------------------------------------------------

# Никакой ответ по секретной ссылке не должен утащить токен в заголовке
# Referer при переходе на github.com (§10 плана). Заголовок ставится и на
# ответы backend, и на саму страницу фронтенда (index.html).
NO_REFERRER_HEADERS = {"Referrer-Policy": "no-referrer"}


def _join_error(status_code: int, code: str, **extra) -> JSONResponse:
    """
    Стабильный код ошибки секретной ссылки (§7.3 плана) - фронтенд переводит
    его сам, как и коды провижининга.
    """
    # `None` остаётся в теле намеренно: у секретной лабы без opens-at времени
    # открытия нет, и фронтенду нужно отличать «времени нет» от «поля нет».
    return JSONResponse(
        status_code=status_code,
        content={"detail": code, **extra},
        headers=NO_REFERRER_HEADERS,
    )


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _load_lab_by_token(token: str) -> tuple[str, dict, str, dict]:
    """
    Найти лабораторную по токену секретной ссылки.

    Returns:
        (course_id, course_info, lab_key, lab_config)

    Raises:
        HTTPException(404): токен не совпал ни с одной лабой - испорчен,
        отозван увеличением revision или просто ничей. Все три случая
        отвечают одинаково: различать их снаружи нельзя.
    """
    resolved = resolve_token(SECRET_KEY, token, iter_course_configs())
    if resolved is None:
        raise HTTPException(status_code=404, detail="LINK_NOT_FOUND")

    course_id, lab_key = resolved
    course_info = get_course_by_id(course_id)
    labs = course_info.get("labs", {})
    lab_config = labs.get(lab_key)
    if not isinstance(lab_config, dict):
        # iter_secret_labs приводит ключ к строке, а незакавыченный ключ в
        # YAML разбирается в число - сверяем по строковому представлению.
        lab_config = next(
            (cfg for key, cfg in labs.items() if str(key) == lab_key and isinstance(cfg, dict)),
            None,
        )
    if not isinstance(lab_config, dict):
        # Конфиг изменился между перечислением и чтением курса.
        raise HTTPException(status_code=404, detail="LINK_NOT_FOUND")

    # Токен в лог не пишется - только курс и ключ лабы.
    logger.info(f"Secret join link resolved to {course_id}/{lab_key}")
    return course_id, course_info, lab_key, lab_config


def _lab_window(course_info: dict, lab_config: dict) -> JoinWindow:
    """
    Окно доступности лабы.

    Raises:
        HTTPException(400): секция join не разбирается - это ошибка
        конфигурации, а не 500
    """
    try:
        return parse_window(lab_config, course_info.get("timezone"))
    except JoinConfigError as e:
        logger.error(f"Некорректная секция join: {e}")
        raise HTTPException(status_code=400, detail="LAB_MISCONFIGURED")


@app.get("/j/{token}")
@limiter.limit("120/minute")
def secret_join_info(request: Request, token: str):
    """
    Публичная информация для лендинга секретной ссылки.

    Лимит намеренно высокий: в момент открытия контрольной вся группа
    заходит сюда одновременно, а за обратным прокси без --proxy-headers все
    30 студентов делят одну корзину (§11 плана). Перебор токена
    ограничивается не этим лимитом, а его длиной - 50 бит.
    """
    try:
        course_id, course_info, lab_key, lab_config = _load_lab_by_token(token)
    except HTTPException as e:
        return _join_error(e.status_code, str(e.detail))

    try:
        window = _lab_window(course_info, lab_config)
    except HTTPException as e:
        return _join_error(e.status_code, str(e.detail))

    state = window.state()
    if state == STATE_NOT_OPEN:
        # До публикации ссылка не раскрывает даже названия работы.
        return _join_error(403, "JOIN_NOT_OPEN", opens_at=_iso(window.opens_at))

    return JSONResponse(
        content={
            "token": token,
            "course_name": course_info.get("name", "Unknown"),
            "lab_short_name": lab_config.get("short-name", lab_key),
            "join_state": state,
            "opens_at": _iso(window.opens_at),
            "closes_at": _iso(window.closes_at),
        },
        headers=NO_REFERRER_HEADERS,
    )


@app.get("/j/{token}/start")
@limiter.limit("20/minute")
def secret_join_start(request: Request, token: str):
    """
    Начинает GitHub OAuth для секретной ссылки.

    После closes-at вход остаётся открытым: новый репозиторий не создастся,
    но студент с уже созданным чинит по этой же ссылке доступ (§8 плана).
    """
    try:
        course_id, course_info, lab_key, lab_config = _load_lab_by_token(token)
        window = _lab_window(course_info, lab_config)
    except HTTPException as e:
        return _join_error(e.status_code, str(e.detail))

    if window.state() == STATE_NOT_OPEN:
        return _join_error(403, "JOIN_NOT_OPEN", opens_at=_iso(window.opens_at))

    if not GITHUB_OAUTH_CLIENT_ID or not GITHUB_OAUTH_CLIENT_SECRET:
        logger.error("GITHUB_OAUTH_CLIENT_ID/GITHUB_OAUTH_CLIENT_SECRET is not configured")
        return _join_error(503, "OAUTH_NOT_CONFIGURED")

    # В state кладётся канонический ключ лабы, а не токен: колбэк вычислит
    # токен заново из конфига (§7.1 плана).
    params = {
        "client_id": GITHUB_OAUTH_CLIENT_ID,
        "redirect_uri": _oauth_redirect_uri(request),
        "scope": "read:user",
        "state": _build_join_state(course_id, lab_key),
    }
    logger.info(f"Redirecting to GitHub OAuth for secret join {course_id}/{lab_key}")
    return RedirectResponse(
        url=f"https://github.com/login/oauth/authorize?{urlencode(params)}",
        headers=NO_REFERRER_HEADERS,
    )


@app.get("/join/{course_id}/{lab_id}")
@limiter.limit("30/minute")
def join_lab_info(request: Request, course_id: str, lab_id: str):
    """Публичная информация для лендинга страницы присоединения к лабе (без аутентификации)."""
    course_info, _lab_key, lab_config, org, team_config = _load_lab_for_join(course_id, lab_id)

    teams_count = None
    if team_config is not None:
        # Read from the cache only, never fetching: this endpoint is public
        # and unauthenticated, and the count is decorative - the authenticated
        # /teams endpoint below is what actually collects the teams (§8.1).
        cached = _team_registry().cached_teams(org, lab_config.get("github-prefix", ""))
        teams_count = len(cached) if cached is not None else None

    return {
        "course_id": course_id,
        "lab_id": lab_id,
        "course_name": course_info.get("name", "Unknown"),
        "lab_short_name": lab_config.get("short-name", lab_id),
        # Rosters are deliberately absent - this endpoint is public. Only the
        # fact that the lab is a team one, and its limits.
        "team": {
            "enabled": team_config is not None,
            "size_max": team_config.size_max if team_config else None,
            "size_min": team_config.size_min if team_config else None,
            "count_max": team_config.count_max if team_config else None,
            "teams_count": teams_count,
        },
    }


@app.get("/join/{course_id}/{lab_id}/start")
@limiter.limit("20/minute")
def join_lab_start(request: Request, course_id: str, lab_id: str):
    """Начинает GitHub OAuth Web Application Flow (см. §3 плана)."""
    _load_lab_for_join(course_id, lab_id)  # validate config before sending the student to GitHub

    if not GITHUB_OAUTH_CLIENT_ID or not GITHUB_OAUTH_CLIENT_SECRET:
        logger.error("GITHUB_OAUTH_CLIENT_ID/GITHUB_OAUTH_CLIENT_SECRET is not configured")
        raise HTTPException(status_code=503, detail="Вход через GitHub временно недоступен: OAuth App не настроен")

    state = _build_join_state(course_id, lab_id)
    params = {
        "client_id": GITHUB_OAUTH_CLIENT_ID,
        "redirect_uri": _oauth_redirect_uri(request),
        "scope": "read:user",
        "state": state,
    }
    logger.info(f"Redirecting to GitHub OAuth for join {course_id}/{lab_id}")
    return RedirectResponse(url=f"https://github.com/login/oauth/authorize?{urlencode(params)}")


@app.get("/join/callback")
@limiter.limit("20/minute")
def join_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """
    Обрабатывает колбэк GitHub OAuth: проверяет state, получает подтверждённый
    username, создаёт репозиторий из шаблона и чинит доступ студента (§4 плана).
    """
    # course_id/lab_id are unknown until state is decoded, so a missing/invalid/
    # expired state can't redirect to the (unknown) frontend course/lab page -
    # it goes to the course/lab-agnostic /join/error page instead.
    try:
        purpose, payload = _parse_oauth_state(state)
    except HTTPException:
        return RedirectResponse(url=_join_error_redirect("invalid_state"))

    if purpose == OAUTH_PURPOSE_ADMIN:
        return _admin_oauth_callback(request, code, error)
    if purpose == OAUTH_PURPOSE_STUDENT:
        return _student_oauth_callback(request, code, error, payload)

    course_id = payload["course_id"]
    lab_id = payload["lab_id"]

    if error:
        logger.info(f"Student declined GitHub OAuth for join {course_id}/{lab_id}: {error}")
        return RedirectResponse(url=_join_result_redirect(course_id, lab_id, "error", reason="access_denied"))

    if not code:
        return RedirectResponse(url=_join_result_redirect(course_id, lab_id, "error", reason="missing_code"))

    try:
        # public=False: for a secret lab the state is the proof that the
        # student came through the secret link, and the window is checked
        # right below instead.
        course_info, lab_key, lab_config, org, team_config = _load_lab_for_join(
            course_id, lab_id, public=False
        )
    except HTTPException:
        return RedirectResponse(url=_join_result_redirect(course_id, lab_id, "error", reason="config"))

    def result_url(status: str, **extra) -> str:
        return _result_redirect_for(course_id, lab_id, lab_key, lab_config, status, **extra)

    try:
        window = _lab_window(course_info, lab_config)
    except HTTPException:
        return RedirectResponse(url=result_url("error", reason="LAB_MISCONFIGURED"))

    if window.state() == STATE_NOT_OPEN:
        # Ссылка ещё не опубликована (или окно сдвинули, пока студент был на
        # github.com) - репозиторий не создаётся.
        logger.info(f"Join attempt before opens-at for {course_id}/{lab_key}")
        return RedirectResponse(url=result_url("error", reason="JOIN_NOT_OPEN"))

    if not GITHUB_OAUTH_CLIENT_ID or not GITHUB_OAUTH_CLIENT_SECRET:
        logger.error("GITHUB_OAUTH_CLIENT_ID/GITHUB_OAUTH_CLIENT_SECRET is not configured")
        return RedirectResponse(url=result_url("error", reason="oauth_not_configured"))

    username = _exchange_code_for_username(code, _oauth_redirect_uri(request))
    if username is None:
        return RedirectResponse(url=result_url("error", reason="oauth_exchange_failed"))

    logger.info(f"Confirmed GitHub username '{username}' for join {course_id}/{lab_id}")

    if team_config is not None:
        # A team lab creates nothing here: the student still has to pick or
        # create a team. The confirmed username is carried onward in the
        # signed join_session cookie (§8.1 of the team plan).
        response = RedirectResponse(
            url=_join_result_redirect(course_id, lab_id, "authenticated", username=username)
        )
        _set_join_session_cookie(response, username, course_id, lab_id)
        return response

    github_prefix = lab_config.get("github-prefix")
    template_repo = lab_config.get("template-repo")
    repo_provisioning = lab_config.get("repo-provisioning", "template")

    # После closes-at новый репозиторий не создаётся, но студент с уже
    # созданным чинит доступ по той же ссылке (§8 плана).
    create = window.accepts_new_repos()

    try:
        # Server-side token, never the student's OAuth token (see §3.2/§6 of the plan).
        github_client = GitHubClient(GITHUB_TOKEN)
        provisioner = RepoProvisioner(github_client)
        result = provisioner.provision(
            org, github_prefix, template_repo, username, repo_provisioning, create=create
        )
    except Exception:
        logger.exception(f"Unexpected error provisioning repo for {username} in {course_id}/{lab_id}")
        return RedirectResponse(url=result_url("error", reason="provision_failed"))

    if result.status != ProvisionStatus.OK:
        logger.warning(f"Provisioning failed for {username} in {course_id}/{lab_id}: {result.error_code}")
        return RedirectResponse(
            url=result_url("error", reason=result.error_code or "provision_failed")
        )

    logger.info(f"Provisioned {result.repo_url} for {username} ({course_id}/{lab_id})")
    return RedirectResponse(
        url=result_url("success", repo_url=result.repo_url, username=username)
    )


# ---------------------------------------------------------------------------
# Admin sign-in through GitHub (docs/MULTI_TEACHER_PLAN.md §4). Same OAuth App
# and callback as /join; the `purpose` in the signed state routes it here.
# ---------------------------------------------------------------------------


def _admin_login_redirect(error: str | None = None) -> str:
    base = f"{FRONTEND_URL.rstrip('/')}/admin"
    return f"{base}?{urlencode({'error': error})}" if error else base


def _is_teacher_of_any_course(login: str) -> bool:
    return any(is_course_teacher(course_info, login) for _course_id, course_info in iter_course_configs())


@app.get("/admin/login/github")
@limiter.limit("20/minute")
def admin_login_github(request: Request):
    """Start a teacher's sign-in through GitHub (§4.2 of the plan)."""
    if not GITHUB_OAUTH_CLIENT_ID or not GITHUB_OAUTH_CLIENT_SECRET:
        logger.error("GITHUB_OAUTH_CLIENT_ID/GITHUB_OAUTH_CLIENT_SECRET is not configured")
        raise HTTPException(status_code=503, detail="Вход через GitHub временно недоступен: OAuth App не настроен")

    params = {
        "client_id": GITHUB_OAUTH_CLIENT_ID,
        "redirect_uri": _oauth_redirect_uri(request),
        "scope": "read:user",
        "state": _build_oauth_state(OAUTH_PURPOSE_ADMIN),
    }
    logger.info("Redirecting to GitHub OAuth for admin sign-in")
    return RedirectResponse(url=f"https://github.com/login/oauth/authorize?{urlencode(params)}")


def _admin_oauth_callback(request: Request, code: str | None, error: str | None) -> RedirectResponse:
    """
    Finish a teacher's GitHub sign-in: confirmed login -> role -> admin_session.

    The login comes only from _exchange_code_for_username, never from the
    request. Membership in some course's `teachers` is checked here only to
    keep strangers out; access to a particular course is computed on every
    request (require_course_access), so editing `teachers` needs no re-sign-in.
    """
    if error or not code:
        logger.info(f"Admin GitHub sign-in not completed: {error or 'missing code'}")
        return RedirectResponse(url=_admin_login_redirect("oauth_failed"))

    if not GITHUB_OAUTH_CLIENT_ID or not GITHUB_OAUTH_CLIENT_SECRET:
        logger.error("GITHUB_OAUTH_CLIENT_ID/GITHUB_OAUTH_CLIENT_SECRET is not configured")
        return RedirectResponse(url=_admin_login_redirect("oauth_failed"))

    login = _exchange_code_for_username(code, _oauth_redirect_uri(request))
    if login is None:
        logger.warning("Admin GitHub sign-in refused: code exchange failed")
        return RedirectResponse(url=_admin_login_redirect("oauth_failed"))

    if _is_superadmin_login(login):
        role = ROLE_SUPERADMIN
    elif _is_teacher_of_any_course(login):
        role = ROLE_TEACHER
    else:
        logger.warning(f"Admin GitHub sign-in refused: '{login}' is not a teacher of any course")
        return RedirectResponse(url=_admin_login_redirect("not_a_teacher"))

    identity = AdminIdentity(login=login, role=role, via=VIA_GITHUB)
    logger.info(f"Admin sign-in: login='{identity.login}', role={identity.role}, via={identity.via}")
    response = RedirectResponse(url=f"{FRONTEND_URL.rstrip('/')}/admin/courses")
    _set_admin_session_cookie(response, identity)
    return response


# ---------------------------------------------------------------------------
# /join: team (group) lab assignments - one repository per team
# See docs/TEAM_ASSIGNMENTS_PLAN.md for the full design.
# ---------------------------------------------------------------------------


def _team_registry() -> TeamRegistry:
    """TeamRegistry on the server's token - never the student's OAuth token."""
    return TeamRegistry(GitHubClient(GITHUB_TOKEN))


def _course_teachers(course_info: dict) -> list[str]:
    """`course.github.teachers` - a mixed list of names and GitHub logins."""
    return _admin_course_teachers(course_info)


def _load_team_lab(course_id: str, lab_id: str) -> tuple[dict, str, dict, str, TeamConfig]:
    """
    Like _load_lab_for_join, but only for a lab that really is a team lab.

    Returns:
        (course_info, lab_key, lab_config, github_organization, team_config).
        `lab_key` is what the team mutations must lock on - see
        _load_lab_for_join.

    Raises:
        HTTPException(400): NOT_A_TEAM_LAB for an individual lab, or
        LAB_NOT_CONFIGURED when the lab has no github-prefix to build team
        repository names from
    """
    course_info, lab_key, lab_config, org, team_config = _load_lab_for_join(course_id, lab_id)
    if team_config is None:
        raise HTTPException(status_code=400, detail="NOT_A_TEAM_LAB")
    if not lab_config.get("github-prefix"):
        raise HTTPException(status_code=400, detail="LAB_NOT_CONFIGURED")
    return course_info, lab_key, lab_config, org, team_config


# Provisioning failures that a student can retry (GitHub-side or transient)
# answer 502; the rest are configuration mistakes and answer 400.
_TEAM_GATEWAY_ERROR_CODES = {
    "TEAMS_UNAVAILABLE",
    "RATE_LIMITED",
    "CREATE_FAILED",
    "FORK_TIMEOUT",
    "FORK_CHECK_FAILED",
    "ACTIONS_ENABLE_FAILED",
    "INVITATIONS_FETCH_FAILED",
    "REINVITE_DELETE_FAILED",
    "INVITE_FAILED",
    "PROVISION_FAILED",
}

# Codes with an HTTP status of their own (§8.3 of the plan).
_TEAM_ERROR_STATUS = {
    "NOT_A_TEAM_LAB": 400,
    "INVALID_TITLE": 400,
    "LAB_NOT_CONFIGURED": 400,
    "TEAM_LIMIT_REACHED": 403,
    "JOIN_CLOSED": 403,
    "TEACHER_NOT_IN_TEAMS": 403,
    "NOT_IN_ROSTER": 409,
    "TEAM_NOT_FOUND": 404,
    "ALREADY_IN_TEAM": 409,
    "TEAM_FULL": 409,
    "TITLE_TAKEN": 409,
    "SLUG_RACE": 409,
}


def _team_error_status(error_code: str | None) -> int:
    if error_code in _TEAM_ERROR_STATUS:
        return _TEAM_ERROR_STATUS[error_code]
    return 502 if error_code in _TEAM_GATEWAY_ERROR_CODES else 400


def _team_payload(team: TeamInfo, is_mine: bool, size_max: int | None) -> dict:
    """
    One team as the student's picker sees it.

    `repo_url` is only filled in for the student's own team: a link to a
    private repository they have no access to is useless and misleading.
    Member logins are shown - they are public GitHub identifiers, and they are
    how a student recognizes their groupmates' team. Full names are not: the
    /join flow does not know the student's group and never opens the
    spreadsheet.
    """
    return {
        "slug": team.slug,
        "title": team.title,
        "description": team.description,
        "members": list(team.members),
        "pending": list(team.pending),
        # Subset of `pending`: the invitation expired, yet the place stays held
        # (see TeamRegistry._read_roster).
        "expired": list(team.expired),
        "size": team.size,
        "is_full": size_max is not None and team.size >= size_max,
        "is_mine": is_mine,
        "members_unknown": team.members_unknown,
        "repo_url": team.repo_url if is_mine else None,
    }


@app.get("/join/{course_id}/{lab_id}/teams")
@limiter.limit("30/minute")
def join_lab_teams(request: Request, course_id: str, lab_id: str):
    """Список команд лабы, команда студента и лимиты (см. §8.2 плана)."""
    course_info, _lab_key, lab_config, org, team_config = _load_team_lab(course_id, lab_id)
    username = require_join_session(request, course_id, lab_id)

    registry = _team_registry()
    teams = registry.list_teams(
        org, lab_config["github-prefix"], _course_teachers(course_info)
    )
    if teams is None:
        raise HTTPException(status_code=502, detail="TEAMS_UNAVAILABLE")

    my_team = registry.find_member_team(teams, username)
    # After join.closes-at nobody creates or joins a team; a member still
    # repairs access to their own (same rule as an individual lab).
    closed = not _lab_window(course_info, lab_config).accepts_new_repos()
    is_staff = registry.is_course_staff(org, username, _course_teachers(course_info))

    return {
        "course_id": course_id,
        "lab_id": lab_id,
        "course_name": course_info.get("name", "Unknown"),
        "lab_short_name": lab_config.get("short-name", lab_id),
        "username": username,
        "size_max": team_config.size_max,
        "size_min": team_config.size_min,
        "count_max": team_config.count_max,
        "closed": closed,
        # Преподаватель и владелец организации видят список, но в команды не
        # входят: в составах их нет (TeamRegistry._read_roster).
        "is_staff": is_staff,
        "can_create": (
            my_team is None
            and not closed
            and not is_staff
            and (team_config.count_max is None or len(teams) < team_config.count_max)
        ),
        "my_team": my_team.slug if my_team else None,
        "teams": [
            _team_payload(
                team,
                is_mine=my_team is not None and team.slug == my_team.slug,
                size_max=team_config.size_max,
            )
            for team in teams
        ],
    }


class CreateTeamRequest(BaseModel):
    """
    Body of POST /join/{course_id}/{lab_id}/teams.

    There is deliberately no `username` field: the student's identity comes
    from the signed join_session cookie and nowhere else (§6 of the plan).
    Title validation is done by hand in grading/teams.py rather than by a
    pydantic validator - FastAPI would answer its own 422 with a list of
    errors instead of the stable INVALID_TITLE code the frontend translates.
    """
    title: str | None = None
    description: str | None = None


def _team_action_response(result, status_code: int = 200) -> JSONResponse | dict:
    """Turn a TeamActionResult into an HTTP response (§8.3)."""
    if result.status == TeamActionStatus.OK:
        return {
            "status": "ok",
            "slug": result.team.slug if result.team else None,
            "repo_url": result.repo_url,
            "message": result.message,
        }

    payload = {"detail": result.error_code or "PROVISION_FAILED"}
    if result.team is not None:
        # ALREADY_IN_TEAM is actionable only if the student is told which team
        # is theirs, so the slug and the link travel next to the stable code.
        payload["my_team"] = result.team.slug
        payload["repo_url"] = result.repo_url
    return JSONResponse(status_code=_team_error_status(result.error_code), content=payload)


@app.post("/join/{course_id}/{lab_id}/teams")
@limiter.limit("10/minute")
def create_join_team(request: Request, course_id: str, lab_id: str, body: CreateTeamRequest):
    """Создаёт команду и выдаёт доступ к её репозиторию создателю (§7.3 плана)."""
    course_info, lab_key, lab_config, org, team_config = _load_team_lab(course_id, lab_id)
    username = require_join_session(request, course_id, lab_id)

    result = _team_registry().create_team(
        course_id=course_id,
        lab_key=lab_key,
        org=org,
        github_prefix=lab_config["github-prefix"],
        template_repo=lab_config["template-repo"],
        username=username,
        title=body.title,
        description=body.description,
        mode=lab_config.get("repo-provisioning", "template"),
        teachers=_course_teachers(course_info),
        team_config=team_config,
        accept_new=_lab_window(course_info, lab_config).accepts_new_repos(),
    )
    return _team_action_response(result)


@app.post("/join/{course_id}/{lab_id}/teams/{slug}/join")
@limiter.limit("10/minute")
def join_join_team(request: Request, course_id: str, lab_id: str, slug: str):
    """
    Присоединяет студента к команде либо чинит его доступ, если он уже в ней.

    Имя репозитория собирается сервером из префикса лабы и slug'а, прошедшего
    TEAM_SLUG_RE; из запроса имя репозитория не принимается никогда (§7.4).
    """
    course_info, lab_key, lab_config, org, team_config = _load_team_lab(course_id, lab_id)
    username = require_join_session(request, course_id, lab_id)

    result = _team_registry().join_team(
        course_id=course_id,
        lab_key=lab_key,
        org=org,
        github_prefix=lab_config["github-prefix"],
        template_repo=lab_config["template-repo"],
        username=username,
        slug=slug,
        mode=lab_config.get("repo-provisioning", "template"),
        teachers=_course_teachers(course_info),
        team_config=team_config,
        accept_new=_lab_window(course_info, lab_config).accepts_new_repos(),
    )
    return _team_action_response(result)


# ---------------------------------------------------------------------------
# Admin: propagate template repository updates to student repos via fork PRs
# (issue #52). Only meaningful for labs with repo-provisioning: fork - a real
# fork network is what lets GitHub build the cross-repo PR.
# ---------------------------------------------------------------------------


def _public_base_url(request: Request) -> str:
    """
    Адрес сервиса, из которого собирается секретная ссылка.

    Порядок важен: за обратным прокси `request.base_url` содержит внутренний
    адрес контейнера, поэтому в продакшене задаётся PUBLIC_BASE_URL, а
    FRONTEND_URL - разумный запасной вариант (§9.1 плана).
    """
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL.rstrip("/")
    if FRONTEND_URL:
        return FRONTEND_URL.rstrip("/")
    return str(request.base_url).rstrip("/")


def _join_fields(
    request: Request,
    course_id: str,
    lab_key: str,
    lab_config: dict,
    timezone_str: str | None,
) -> dict:
    """
    Поля секции join для админского списка лаб: готовая ссылка целиком и
    состояние окна (§7.2, §9.1 плана).

    Ссылка отдаётся для любой лабы, у которой настроен `template-repo`:
    секретной - `/j/{token}`, обычной - `/join/{course_id}/{lab_key}`.
    Секретную собрать руками нельзя, поэтому админка вообще единственный
    способ её получить; обычную собрать можно, но раздавать ссылки удобнее
    из одного места, не помня формат.

    Ссылка доступна с момента появления лабы в конфиге, задолго до
    `opens-at`: преподавателю нужно подготовить рассылку заранее.

    Испорченная секция не роняет весь список: лаба приходит с текстом ошибки
    в `join_error`, чтобы преподаватель увидел её там же, где правит конфиг.
    """
    try:
        settings = parse_join_config(lab_config, timezone_str)
    except JoinConfigError as e:
        return {
            "join_link": None,
            "join_state": None,
            "join_secret": is_secret_lab(lab_config),
            "opens_at": None,
            "closes_at": None,
            "join_error": str(e),
        }

    window = JoinWindow(settings.opens_at, settings.closes_at, settings.secret)

    link = None
    if settings.secret:
        link = f"{_public_base_url(request)}/j/{lab_token(SECRET_KEY, course_id, lab_key, lab_config)}"
    elif lab_config.get("template-repo"):
        # Без template-repo ссылка /join/... отдаёт ошибку конфигурации,
        # показывать её в админке незачем.
        link = (
            f"{_public_base_url(request)}/join/"
            f"{quote(course_id, safe='')}/{quote(lab_key, safe='')}"
        )

    return {
        "join_link": link,
        "join_state": window.state(),
        "join_secret": settings.secret,
        "opens_at": _iso(settings.opens_at),
        "closes_at": _iso(settings.closes_at),
        "join_error": None,
    }


@app.get("/admin/courses/{course_id}/labs")
@limiter.limit("30/minute")
def admin_list_course_labs(request: Request, course_id: str, admin: AdminIdentity = Depends(require_course_access)):
    """Labs of a course with the fields the admin lab list page needs."""
    course_info = get_course_by_id(course_id)
    labs = course_info.get("labs", {})
    timezone_str = course_info.get("timezone")

    result = []
    for lab_number, lab_config in labs.items():
        repo_provisioning = lab_config.get("repo-provisioning", "template")
        template_repo = lab_config.get("template-repo")
        result.append({
            "id": lab_number,
            "short_name": lab_config.get("short-name", lab_number),
            "github_prefix": lab_config.get("github-prefix"),
            "template_repo": template_repo,
            "repo_provisioning": repo_provisioning,
            "can_propagate": bool(template_repo) and repo_provisioning == "fork",
            # Bulk grading: candidates for the file holding the student's full
            # name, and the one preselected via `student-name-file`.
            "files": lab_config.get("files", []),
            "name_file": lab_config.get("student-name-file"),
            **_join_fields(request, course_id, str(lab_number), lab_config, timezone_str),
        })

    # Порядок как у преподавателя в таблице: ЛР0, ЛР0.1, ЛР1... Сортировка по
    # одному числу ставила бы "01" и "1" вровень, а ЛР0.1 - после ЛР1.
    def _lab_sort_key(lab):
        digits = re.findall(r"\d+", lab["short_name"] or lab["id"])
        # Лабы без чисел в названии (например "Тест / КР") - в конец списка.
        return (0 if digits else 1, [int(d) for d in digits], lab["id"])

    result.sort(key=_lab_sort_key)
    return result


def _load_lab_for_propagate(course_id: str, lab_id: str) -> tuple[str, str, str]:
    """
    Load the config needed to propagate a template update for a lab.

    Returns:
        (org, github_prefix, template_repo)

    Raises:
        HTTPException: 404 for unknown course/lab, 400 if the lab isn't
        `repo-provisioning: fork` with a `template-repo` set, or the course
        has no GitHub organization / the lab has no github-prefix
    """
    course_info = get_course_by_id(course_id)  # raises 404 if course unknown

    labs = course_info.get("labs", {})
    resolved = find_lab_config(labs, lab_id)
    if not resolved:
        raise HTTPException(status_code=404, detail="Лабораторная работа не найдена")
    _lab_key, lab_config = resolved

    template_repo = lab_config.get("template-repo")
    repo_provisioning = lab_config.get("repo-provisioning", "template")
    if not template_repo or repo_provisioning != "fork":
        raise HTTPException(
            status_code=400,
            detail="Обновление шаблона доступно только для лаб с repo-provisioning: fork",
        )

    org = course_info.get("github", {}).get("organization")
    if not org:
        raise HTTPException(status_code=400, detail="Для курса не настроена GitHub организация")

    github_prefix = lab_config.get("github-prefix")
    if not github_prefix:
        raise HTTPException(status_code=400, detail="Для лабы не настроен github-prefix")

    return org, github_prefix, template_repo


class PropagateRequest(BaseModel):
    dry_run: bool = True
    # Кому именно рассылать: имена репозиториев из сводки dry-run. None -
    # всем найденным форкам лабы (прежнее поведение). Позволяет обновить
    # только часть репозиториев, например созданные после перехода на fork.
    repos: list[str] | None = None


@app.post("/admin/courses/{course_id}/labs/{lab_id}/propagate-template-update")
@limiter.limit("10/minute")
def propagate_template_update(
    request: Request,
    course_id: str,
    lab_id: str,
    body: PropagateRequest = PropagateRequest(),
    admin: AdminIdentity = Depends(require_course_access),
):
    """
    Preview (dry_run=true, default) or start (dry_run=false) sending PR
    proposals with the template's latest code to every student fork.

    dry_run runs synchronously (read-only) and returns 200 with the summary.
    A real run returns 202 with a job_id to poll via GET
    /admin/propagate-jobs/{job_id}; only one run per (course_id, lab_id) at
    a time - a second POST while one is in flight gets HTTP 409.
    """
    org, github_prefix, template_repo = _load_lab_for_propagate(course_id, lab_id)

    try:
        template_owner, template_name = template_repo.split("/", 1)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Некорректно настроен template-repo лабы (ожидается формат 'owner/repo')",
        )

    github_client = GitHubClient(GITHUB_TOKEN)

    if body.dry_run:
        try:
            summary = dry_run_propagation(github_client, org, github_prefix, template_owner, template_name)
        except PropagateSetupError as e:
            logger.error(f"Dry-run propagate failed for {course_id}/{lab_id}: {e}")
            raise HTTPException(status_code=502, detail=str(e))
        return summary

    job = try_start_propagate_job(course_id, lab_id)
    if job is None:
        raise HTTPException(
            status_code=409,
            detail="Рассылка обновлений для этой лабораторной уже выполняется",
        )

    logger.info(f"Starting propagate job {job.job_id} for {course_id}/{lab_id} (admin={admin.login})")
    _start_background_job(
        run_propagation,
        job, github_client, org, github_prefix, template_repo, body.repos,
        name=f"propagate-{job.job_id}",
    )
    return JSONResponse(status_code=202, content={"job_id": job.job_id})


@app.get("/admin/propagate-jobs/{job_id}")
@limiter.limit("60/minute")
def get_propagate_job_status(request: Request, job_id: str, admin: AdminIdentity = Depends(require_admin)):
    job = get_propagate_job(job_id)
    _require_job_access(admin, job, job_id)
    return job.to_dict()


# ---------------------------------------------------------------------------
# Admin: bulk grading of a whole group's submissions for one lab.
# Same job machinery as propagate above - a group takes minutes, so the run is
# backgrounded and polled. See docs/PROJECT_DESCRIPTION.md.
# ---------------------------------------------------------------------------


class BulkGradeRequest(BaseModel):
    # Файл, из первой строки которого берётся ФИО студента. Задан - обходятся
    # все репозитории лабы в организации и логины проставляются в таблицу;
    # пуст - проверяются только студенты с уже указанным логином.
    name_file: str | None = None
    # Прогнать все проверки и собрать отчёт, ничего не записывая в таблицу.
    dry_run: bool = False


def _open_group_worksheet(spreadsheet_id: str, group_id: str):
    """
    Open a group's worksheet, returning (spreadsheet, worksheet).

    Opened by the endpoint rather than inside the job, so that a wrong group
    fails the request with 404 instead of a job that dies immediately.
    """
    client = sheets_client()

    try:
        spreadsheet = client.open_by_key(spreadsheet_id)
        worksheet = spreadsheet.worksheet(group_id)
    except Exception as e:
        logger.error(f"Failed to open worksheet '{group_id}': {str(e)}")
        raise HTTPException(status_code=404, detail="Группа не найдена в Google Таблице")

    return spreadsheet, worksheet


@app.post("/admin/courses/{course_id}/groups/{group_id}/labs/{lab_id}/bulk-grade")
@limiter.limit("10/minute")
def start_bulk_grade(
    request: Request,
    course_id: str,
    group_id: str,
    lab_id: str,
    body: BulkGradeRequest = BulkGradeRequest(),
    admin: AdminIdentity = Depends(require_course_access),
):
    """
    Start grading a whole group for one lab in the background.

    Every student goes through the same checks as a self-submitted work
    (grading.bulk.evaluate_student). Unlike propagate's read-only dry run,
    dry_run here still runs the full CI checks, so it is a background job too;
    it just writes nothing to the spreadsheet.

    Returns 202 with a job_id to poll via GET /admin/bulk-grade-jobs/{job_id};
    only one run per (course_id, group_id, lab_id) at a time - a second POST
    while one is in flight gets HTTP 409 with that run's `job_id`, so the
    admin page can attach to it instead of leaving the teacher with nothing
    but an error.
    """
    name_file = (body.name_file or "").strip() or None
    mode = "by_file" if name_file else "by_sheet"

    course_info = get_course_by_id(course_id)
    org = course_info.get("github", {}).get("organization")
    spreadsheet_id = course_info.get("google", {}).get("spreadsheet")

    resolved = find_lab_config(course_info.get("labs", {}), lab_id)
    lab_key, lab_config_dict = resolved if resolved else (None, {})
    repo_prefix = lab_config_dict.get("github-prefix")

    if not all([org, spreadsheet_id, repo_prefix]):
        logger.error(
            f"Missing course configuration for {course_id}: org={org}, "
            f"spreadsheet={spreadsheet_id}, repo_prefix={repo_prefix}"
        )
        raise HTTPException(status_code=400, detail="Missing course configuration")

    if mode == "by_file" and is_team_lab(lab_config_dict):
        # One repository holds one name file for several students, so a name
        # cannot resolve a row for the whole team (§10.3 of the team plan).
        raise HTTPException(
            status_code=400,
            detail=(
                "Для командной лабораторной работы сопоставление по файлу с ФИО неприменимо: "
                "проверяются студенты с указанным в таблице логином GitHub"
            ),
        )

    spreadsheet, worksheet = _open_group_worksheet(spreadsheet_id, group_id)

    job = try_start_bulk_job(course_id, group_id, lab_id, mode, body.dry_run, name_file)
    if job is None:
        running = get_running_bulk_job(course_id, group_id, lab_id)
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Проверка этой лабораторной для этой группы уже выполняется",
                "job_id": running.job_id if running else None,
            },
        )

    logger.info(
        f"Starting bulk grading job {job.job_id} for {course_id}/{group_id}/{lab_id} "
        f"(mode={mode}, dry_run={body.dry_run}, admin={admin.login})"
    )
    try:
        github_client = GitHubClient(GITHUB_TOKEN)
        _start_background_job(
            run_bulk_grading,
            job,
            LabGrader(github_client),
            github_client,
            worksheet,
            spreadsheet,
            course_info,
            lab_config_dict,
            # Номер берём из ключа конфига, и его отсутствие не повод
            # отказывать: он нужен только лабе без short-name.
            optional_lab_number(lab_key or lab_id),
            name=bulk_worker_thread_name(job.job_id),
        )
    except BaseException:
        # Работа уже зарегистрирована и держит группу с лабораторной занятыми:
        # если запустить её не удалось, отпускаем сразу.
        logger.exception(f"Bulk grading job {job.job_id} could not be started")
        fail_bulk_job(job, "Не удалось запустить проверку. Загляните в логи бэкенда")
        raise
    return JSONResponse(status_code=202, content={"job_id": job.job_id})


@app.get("/admin/bulk-grade-jobs/{job_id}")
@limiter.limit("120/minute")
def get_bulk_grade_job_status(request: Request, job_id: str, admin: AdminIdentity = Depends(require_admin)):
    job = get_bulk_job(job_id)
    _require_job_access(admin, job, job_id)
    return job.to_dict()


@app.post("/admin/bulk-grade-jobs/{job_id}/cancel")
@limiter.limit("30/minute")
def cancel_bulk_grade_job(request: Request, job_id: str, admin: AdminIdentity = Depends(require_admin)):
    """
    Ask a running bulk grading job to stop.

    It finishes the student it is on, flushes the grades buffered so far and
    ends with status "cancelled".
    """
    # Access is checked before anything is touched: someone else's job must
    # neither be stopped nor confirmed to exist.
    _require_job_access(admin, get_bulk_job(job_id), job_id)
    job = request_bulk_job_cancel(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Работа не найдена")
    return job.to_dict()


@app.post("/courses/upload")
@limiter.limit("10/minute")
async def upload_course(request: Request, file: UploadFile = File(...), admin: AdminIdentity = Depends(require_admin)):
    """
    Upload a new course file and add it to index

    The course will be added with status='active', priority=0 by default
    The ID will be generated from filename (e.g., 'os-2025.yaml' -> 'os-2025')
    """
    filename = file.filename or ""
    if not filename.endswith(".yaml") and not filename.endswith(".yml"):
        raise HTTPException(status_code=400, detail="Только YAML файлы разрешены")
    # A bare file name at the top of the store: no directories, no hidden
    # files, never the index itself.
    if "/" in filename or "\\" in filename or filename.startswith(".") or filename == INDEX_FILENAME:
        raise HTTPException(status_code=400, detail="Недопустимое имя файла")

    store = get_course_store()
    if store.read(filename) is not None:
        raise HTTPException(status_code=400, detail="Файл с таким именем уже существует")

    content = await file.read()
    try:
        course_data = yaml.safe_load(content)
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail="Некорректный YAML файл")

    # Validate course structure
    if not isinstance(course_data, dict) or not isinstance(course_data.get("course"), dict):
        raise HTTPException(status_code=400, detail="Некорректная структура курса: отсутствует ключ 'course'")

    # A teacher can only upload a course they will be able to manage
    # (docs/MULTI_TEACHER_PLAN.md §7.2).
    if not admin.is_superadmin and not is_teacher_in_upload(course_data, admin.login):
        raise HTTPException(status_code=400, detail=TEACHER_NOT_LISTED_DETAIL)

    validate_course_change(None, content, None, admin)

    # Generate course ID from filename (e.g., 'operating-systems-2025.yaml' -> 'operating-systems-2025')
    course_id = filename.replace(".yaml", "").replace(".yml", "")

    index_file = store.read(INDEX_FILENAME)
    index_data = parse_course_index(index_file)

    # Check if ID already exists
    existing_ids = {entry.get("id") for entry in index_data.get("courses", [])}
    if course_id in existing_ids:
        # If ID exists, try appending a number
        counter = 2
        while f"{course_id}-{counter}" in existing_ids:
            counter += 1
        course_id = f"{course_id}-{counter}"

    # Add new course to index
    index_data["courses"].append({
        "id": course_id,
        "file": filename,
        "status": "active",
        "priority": 0
    })
    errors = index_errors(index_data, course_files(store) | {filename})
    if errors:
        raise HTTPException(status_code=400, detail="; ".join(errors))

    # The course file and its index entry - one write, one commit.
    _store_write(
        {filename: content, INDEX_FILENAME: _dump_index(index_data)},
        {filename: None, INDEX_FILENAME: index_file.version},
        f"{course_id}: новый курс",
        admin,
    )

    return {
        "detail": "Курс успешно загружен и добавлен в индекс",
        "course_id": course_id,
        "filename": filename
    }

# ===========================================================================
# Lecture quizzes (docs/QUIZ_PLAN.md)
#
# Quiz files live in the config store (quizzes/{course_id}/{quiz_id}.md); runs
# live in memory (grading/quiz_runs.py, single backend process). Every quiz
# endpoint is `async def` and touches only memory: Sheets and the store are
# called in threads, so 200 phones answering within 20 seconds never wait for
# the sync endpoints' thread pool.
# ===========================================================================

from fastapi import Form  # noqa: E402
from fastapi.responses import StreamingResponse  # noqa: E402

from grading.quiz import (  # noqa: E402
    QuizFormatError,
    build_quiz_file,
    format_points,
    parse_quiz,
    quiz_id_from_filename,
)
from grading.quiz_results import find_run_log, list_runs, load_run, results_csv  # noqa: E402
from grading.quiz_runs import (  # noqa: E402
    QuizRunError,
    QuizRunManager,
    read_roster,
    write_scores,
)

STUDENT_SESSION_COOKIE = "student_session"
STUDENT_SESSION_MAX_AGE = int(os.getenv("STUDENT_SESSION_MAX_AGE", str(180 * 24 * 3600)))
QUIZ_CODE_RE = re.compile(r"^[a-z0-9]{6}$")
QUIZ_ID_RE = re.compile(r"^[a-z0-9-]{1,64}$")
QUIZ_NOT_FOUND_DETAIL = "Квиз не найден или уже завершён"
SSE_PING_SECONDS = 15.0


def _quiz_path(course_id: str, quiz_id: str) -> str:
    return f"quizzes/{course_id}/{quiz_id}.md"


def _read_quiz_roster(course_info: dict, short_name: str):
    """Blocking: every group sheet of the course, once (runs in a thread)."""
    google = course_info.get("google", {})
    spreadsheet = sheets_client().open_by_key(google.get("spreadsheet"))
    return read_roster(
        spreadsheet, google.get("info-sheet"), int(google.get("student-name-column", 1)), short_name, time.time()
    )


def _write_quiz_scores(course_info: dict, short_name: str, scores: dict, comments: dict | None = None):
    """Blocking: write scores (and teacher-only cell comments) into the group sheets (runs in a thread)."""
    spreadsheet = sheets_client().open_by_key(course_info.get("google", {}).get("spreadsheet"))
    return write_scores(spreadsheet, short_name, scores, get_decimal_separator(spreadsheet), comments)


QUIZ_RUNS = QuizRunManager(roster_reader=_read_quiz_roster, score_writer=_write_quiz_scores, log_dir=LOG_DIR)


async def recover_quiz_runs():
    """
    A restart during a quiz loses only seconds: runs are rebuilt from their
    answer logs (`{LOG_DIR}/quiz/...`), phones and the projector reconnect.
    """
    try:
        recovered = await QUIZ_RUNS.recover(get_course_by_id)
    except Exception:
        logger.exception("Quiz recovery failed")
        return
    if recovered:
        logger.warning(f"Recovered {len(recovered)} quiz run(s) after restart")


def _quiz_error(e: QuizRunError) -> JSONResponse:
    return JSONResponse(status_code=e.status, content={"detail": e.code, "message": e.detail, **e.extra})


def _quiz_format_error(e: QuizFormatError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": "; ".join(e.errors), "errors": e.errors})


# -- student session ---------------------------------------------------------


def _build_student_session(login: str) -> str:
    payload_b64 = base64.urlsafe_b64encode(json.dumps({"login": login}).encode("utf-8")).decode("ascii")
    return signer.sign(payload_b64.encode("ascii")).decode("ascii")


def student_login(request: Request) -> str | None:
    """
    The GitHub login from the `student_session` cookie - the only source of a
    student's identity in a quiz, as in /join (never the body or the query).
    """
    cookie = request.cookies.get(STUDENT_SESSION_COOKIE)
    if not cookie:
        return None
    try:
        payload_b64 = signer.unsign(cookie, max_age=STUDENT_SESSION_MAX_AGE).decode("ascii")
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")))
    except (BadSignature, ValueError, TypeError, UnicodeDecodeError):
        return None
    login = payload.get("login") if isinstance(payload, dict) else None
    return login if isinstance(login, str) and login else None


def student_rate_key(request: Request) -> str:
    """
    Rate-limit key for quiz actions: the student, not the address - a whole
    lecture hall reaches the server through one NAT (§9.4).
    """
    login = student_login(request)
    return f"student:{login.casefold()}" if login else get_remote_address(request)


def _quiz_frontend_url(code: str, **params) -> str:
    query = f"?{urlencode(params)}" if params else ""
    return f"{FRONTEND_URL.rstrip('/')}/q/{code}{query}"


@app.get("/quiz/login/start")
@limiter.limit("60/minute")
async def quiz_login_start(request: Request, code: str = ""):
    """Sign the student in through GitHub once a semester (§6.1)."""
    code = code.lower()
    if not QUIZ_CODE_RE.match(code):
        raise HTTPException(status_code=404, detail=QUIZ_NOT_FOUND_DETAIL)
    if not GITHUB_OAUTH_CLIENT_ID or not GITHUB_OAUTH_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="Вход через GitHub временно недоступен: OAuth App не настроен")
    params = {
        "client_id": GITHUB_OAUTH_CLIENT_ID,
        "redirect_uri": _oauth_redirect_uri(request),
        "scope": "read:user",
        "state": _build_oauth_state(OAUTH_PURPOSE_STUDENT, code=code),
    }
    return RedirectResponse(url=f"https://github.com/login/oauth/authorize?{urlencode(params)}")


def _student_oauth_callback(request: Request, code: str | None, error: str | None, payload: dict):
    quiz_code = str(payload.get("code", ""))
    if not QUIZ_CODE_RE.match(quiz_code):
        return RedirectResponse(url=_join_error_redirect("invalid_state"))
    if error or not code or not GITHUB_OAUTH_CLIENT_ID or not GITHUB_OAUTH_CLIENT_SECRET:
        return RedirectResponse(url=_quiz_frontend_url(quiz_code, error="oauth_failed"))

    login = _exchange_code_for_username(code, _oauth_redirect_uri(request))
    if login is None:
        return RedirectResponse(url=_quiz_frontend_url(quiz_code, error="oauth_failed"))

    logger.info(f"Quiz student sign-in: '{login}'")
    response = RedirectResponse(url=_quiz_frontend_url(quiz_code))
    response.set_cookie(
        key=STUDENT_SESSION_COOKIE,
        value=_build_student_session(login),
        httponly=True,
        samesite="lax",
        max_age=STUDENT_SESSION_MAX_AGE,
        path="/",
        secure=_cookie_secure(),
    )
    return response


# -- SSE -----------------------------------------------------------------------


def _sse_response(run, make) -> StreamingResponse:
    async def stream():
        async for snapshot in QUIZ_RUNS.snapshots(run, make, ping_seconds=SSE_PING_SECONDS):
            if snapshot is None:
                yield ": ping\n\n"
            else:
                yield f"id: {snapshot['version']}\ndata: {json.dumps(snapshot, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# -- admin: quiz files (§9.1) --------------------------------------------------


def _load_quiz(course_id: str, quiz_id: str):
    if not QUIZ_ID_RE.match(quiz_id):
        raise HTTPException(status_code=404, detail="Квиз не найден")
    stored = get_course_store().read(_quiz_path(course_id, quiz_id))
    if stored is None:
        raise HTTPException(status_code=404, detail="Квиз не найден")
    return stored


def _quiz_summary(quiz_id: str, quiz, version: str | None = None) -> dict:
    s = quiz.settings
    return {
        "version": version,
        "reveal_seconds": s.reveal_seconds,
        "id": quiz_id,
        "title": s.title,
        "short_name": s.short_name,
        "questions": len(quiz.questions),
        "max_points": format_points(s.max_points),
        "seconds_per_question": s.seconds_per_question,
        "variants_per_student": s.variants_per_student,
        # The most variants any question has - per-student variants need > 1
        "max_variants": max((len(q.variants) for q in quiz.questions), default=0),
        # Not blocking the upload (§9.4 of docs/QUIZ_QUESTION_TYPES_PLAN.md)
        "warnings": list(quiz.warnings),
    }


@app.get("/admin/courses/{course_id}/quizzes")
@limiter.limit("60/minute")
async def admin_list_quizzes(request: Request, course_id: str, admin: AdminIdentity = Depends(require_course_access)):
    store = get_course_store()
    prefix = f"quizzes/{course_id}/"
    result = []
    for path in await asyncio.to_thread(store.list, prefix):
        if not path.endswith(".md") or "/" in path[len(prefix):]:
            continue
        quiz_id = path[len(prefix):-3]
        stored = await asyncio.to_thread(store.read, path)
        try:
            result.append(_quiz_summary(quiz_id, parse_quiz(stored.text), stored.version))
        except QuizFormatError as e:
            result.append({"id": quiz_id, "error": "; ".join(e.errors)})
    return result


@app.post("/admin/courses/{course_id}/quizzes", status_code=201)
@limiter.limit("20/minute")
async def admin_upload_quiz(
    request: Request,
    course_id: str,
    file: UploadFile = File(...),
    title: str = Form(""),
    short_name: str = Form("", alias="short-name"),
    max_points: str = Form("", alias="max-points"),
    seconds_per_question: str = Form("", alias="seconds-per-question"),
    reveal_seconds: str = Form("", alias="reveal-seconds"),
    variants_per_student: str = Form("", alias="variants-per-student"),
    admin: AdminIdentity = Depends(require_course_access),
):
    """Parse and check the bank (§3.1), write it with the parameters in its front matter."""
    try:
        quiz_id = quiz_id_from_filename(file.filename or "")
        try:
            text = (await file.read()).decode("utf-8")
        except UnicodeDecodeError:
            raise QuizFormatError(["Файл должен быть в кодировке UTF-8"])
        overrides = {
            key: value for key, value in {
                "title": title, "short-name": short_name, "max-points": max_points,
                "seconds-per-question": seconds_per_question,
                "reveal-seconds": reveal_seconds,
                "variants-per-student": variants_per_student,
            }.items() if str(value).strip()
        }
        quiz = parse_quiz(text, overrides)
    except QuizFormatError as e:
        return _quiz_format_error(e)

    path = _quiz_path(course_id, quiz_id)
    store = get_course_store()
    if await asyncio.to_thread(store.read, path) is not None:
        raise HTTPException(status_code=409, detail=f"Квиз «{quiz_id}» уже есть: удалите его или переименуйте файл")

    content = build_quiz_file(quiz.settings, quiz.body).encode("utf-8")
    await asyncio.to_thread(
        _store_write, {path: content}, {path: None}, f"{course_id}: квиз {quiz_id}", admin
    )
    stored = await asyncio.to_thread(store.read, path)
    return _quiz_summary(quiz_id, quiz, stored.version if stored else None)


@app.get("/admin/courses/{course_id}/quizzes/{quiz_id}")
@limiter.limit("60/minute")
async def admin_get_quiz(
    request: Request, course_id: str, quiz_id: str, admin: AdminIdentity = Depends(require_course_access)
):
    """Questions with the correct answers - the teacher's preview."""
    stored = await asyncio.to_thread(_load_quiz, course_id, quiz_id)
    try:
        quiz = parse_quiz(stored.text)
    except QuizFormatError as e:
        return _quiz_format_error(e)
    points = quiz.question_points()
    return {
        **_quiz_summary(quiz_id, quiz),
        # A pool `×K` is shown once
        "items": [
            {**q.to_dict(), "points": format_points(p)}
            for q, p in zip(quiz.questions, points) if q.slot == 0
        ],
    }


class QuizSettingsUpdate(BaseModel):
    """Quiz parameters from the admin edit form; the questions stay as they are."""
    model_config = {"populate_by_name": True}

    title: str
    short_name: str = Field(alias="short-name")
    max_points: str | float = Field(alias="max-points")
    seconds_per_question: int | str = Field(alias="seconds-per-question")
    reveal_seconds: int | str = Field(10, alias="reveal-seconds")
    variants_per_student: bool = Field(False, alias="variants-per-student")
    # Version of the file the form was filled from - a concurrent change is a 409
    version: str


@app.put("/admin/courses/{course_id}/quizzes/{quiz_id}")
@limiter.limit("20/minute")
async def admin_update_quiz(
    request: Request,
    course_id: str,
    quiz_id: str,
    body: QuizSettingsUpdate,
    admin: AdminIdentity = Depends(require_course_access),
):
    """
    Change a quiz's parameters (title, spreadsheet column, points, timings,
    variants). A run already open keeps the parameters it was opened with.
    """
    stored = await asyncio.to_thread(_load_quiz, course_id, quiz_id)
    try:
        quiz = parse_quiz(stored.text, body.model_dump(by_alias=True, exclude={"version"}))
    except QuizFormatError as e:
        return _quiz_format_error(e)
    path = _quiz_path(course_id, quiz_id)
    content = build_quiz_file(quiz.settings, quiz.body).encode("utf-8")
    await asyncio.to_thread(
        _store_write, {path: content}, {path: body.version}, f"{course_id}: квиз {quiz_id} - параметры", admin
    )
    updated = await asyncio.to_thread(_load_quiz, course_id, quiz_id)
    return _quiz_summary(quiz_id, quiz, updated.version)


@app.delete("/admin/courses/{course_id}/quizzes/{quiz_id}")
@limiter.limit("20/minute")
async def admin_delete_quiz(
    request: Request, course_id: str, quiz_id: str, admin: AdminIdentity = Depends(require_course_access)
):
    stored = await asyncio.to_thread(_load_quiz, course_id, quiz_id)
    path = _quiz_path(course_id, quiz_id)
    await asyncio.to_thread(
        _store_write, {path: None}, {path: stored.version}, f"{course_id}: квиз {quiz_id} удалён", admin
    )
    return {"message": "Квиз удалён"}


# -- admin: runs ---------------------------------------------------------------


class OpenRunRequest(BaseModel):
    # "In the room only": question on the projector only, a changing QR code,
    # joining until the first question ends.
    in_room: bool = False
    # Leaderboard after each question and at the end, places on the phones
    leaderboard: bool = True


def _run_link(request: Request, run) -> str:
    """The QR link; in the room only it carries the current, short-lived entry token."""
    link = f"{_public_base_url(request)}/q/{run.code}"
    if run.in_room and run.join_open():
        link += f"?t={run.current_entry_token(QUIZ_RUNS.clock())}"
    return link


@app.post("/admin/courses/{course_id}/quizzes/{quiz_id}/runs", status_code=201)
@limiter.limit("20/minute")
async def admin_open_quiz_run(
    request: Request,
    course_id: str,
    quiz_id: str,
    body: OpenRunRequest | None = None,
    admin: AdminIdentity = Depends(require_course_access),
):
    """Open a run (lobby): roster, variants, code. 409 with `run_id` if one is going."""
    stored = await asyncio.to_thread(_load_quiz, course_id, quiz_id)
    try:
        quiz = parse_quiz(stored.text)
    except QuizFormatError as e:
        return _quiz_format_error(e)
    course_info = await asyncio.to_thread(get_course_by_id, course_id)
    try:
        run = await QUIZ_RUNS.open(
            course_id, course_info, quiz_id, quiz,
            in_room=bool(body and body.in_room), leaderboard=body.leaderboard if body else True,
        )
    except QuizRunError as e:
        return _quiz_error(e)
    except Exception:
        logger.exception(f"Quiz run for {course_id}/{quiz_id}: reading the roster failed")
        raise HTTPException(status_code=502, detail="Не удалось прочитать состав курса из Google-таблицы")
    logger.info(f"Quiz run {run.run_id} ({course_id}/{quiz_id}) opened by '{admin.login}', code {run.code}")
    return {**run.summary(), "in_room": run.in_room, "link": _run_link(request, run)}


def _require_run(run_id: str, admin: AdminIdentity):
    """A run of a course the user can't manage looks like an unknown run_id."""
    run = QUIZ_RUNS.get(run_id)
    if run is None or not can_access_course(admin, run.course_id):
        raise HTTPException(status_code=404, detail="Запуск квиза не найден")
    return run


@app.get("/admin/quiz-runs/{run_id}")
@limiter.limit("120/minute")
async def admin_quiz_run(request: Request, run_id: str, admin: AdminIdentity = Depends(require_admin)):
    run = await asyncio.to_thread(_require_run, run_id, admin)
    await QUIZ_RUNS.reveal_if_due(run)
    return {**run.projector_snapshot(QUIZ_RUNS.clock()), "link": _run_link(request, run)}


@app.get("/admin/courses/{course_id}/quizzes/{quiz_id}/runs")
@limiter.limit("60/minute")
async def admin_quiz_runs(
    request: Request, course_id: str, quiz_id: str, admin: AdminIdentity = Depends(require_course_access)
):
    """Past runs of the quiz, from their logs - for downloading the results."""
    return {"runs": await asyncio.to_thread(list_runs, QUIZ_RUNS.log_dir, course_id, quiz_id)}


def _run_for_results(run_id: str, admin: AdminIdentity):
    """The run in memory or, for a past one, rebuilt from its log; another course's - 404."""
    run = QUIZ_RUNS.get(run_id)
    if run is None:
        found = find_run_log(QUIZ_RUNS.log_dir, run_id)
        if found is not None and can_access_course(admin, found[0]):
            run = load_run(found[1])
    if run is None or not can_access_course(admin, run.course_id):
        raise HTTPException(status_code=404, detail="Запуск квиза не найден")
    return run


@app.get("/admin/quiz-runs/{run_id}/results.csv")
@limiter.limit("30/minute")
async def admin_quiz_run_results(request: Request, run_id: str, admin: AdminIdentity = Depends(require_admin)):
    """Teacher-only results: points, answer times, leaving the page (never on the projector)."""
    run = await asyncio.to_thread(_run_for_results, run_id, admin)
    async with QUIZ_RUNS.lock:
        text = results_csv(run)
    stamp = datetime.fromtimestamp(run.created_at).strftime("%Y-%m-%d_%H-%M")
    filename = f"{run.quiz_id or 'quiz'}_{stamp}.csv"
    return Response(
        content=text.encode("utf-8"), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/admin/quiz-runs/{run_id}/events")
async def admin_quiz_run_events(request: Request, run_id: str, admin: AdminIdentity = Depends(require_admin)):
    run = await asyncio.to_thread(_require_run, run_id, admin)
    return _sse_response(run, run.projector_snapshot)


async def _run_action(run_id: str, admin: AdminIdentity, action: str):
    run = await asyncio.to_thread(_require_run, run_id, admin)
    try:
        await getattr(QUIZ_RUNS, action)(run)
    except QuizRunError as e:
        return _quiz_error(e)
    logger.info(f"Quiz run {run_id}: {action} by '{admin.login}'")
    return run.projector_snapshot(QUIZ_RUNS.clock())


@app.post("/admin/quiz-runs/{run_id}/start")
@limiter.limit("60/minute")
async def admin_quiz_start(request: Request, run_id: str, admin: AdminIdentity = Depends(require_admin)):
    return await _run_action(run_id, admin, "start")


@app.post("/admin/quiz-runs/{run_id}/next")
@limiter.limit("120/minute")
async def admin_quiz_next(request: Request, run_id: str, admin: AdminIdentity = Depends(require_admin)):
    return await _run_action(run_id, admin, "next")


@app.post("/admin/quiz-runs/{run_id}/end-question")
@limiter.limit("120/minute")
async def admin_quiz_end_question(request: Request, run_id: str, admin: AdminIdentity = Depends(require_admin)):
    """End the current question before its time is up and show the answer."""
    return await _run_action(run_id, admin, "end_question")


@app.post("/admin/quiz-runs/{run_id}/hold")
@limiter.limit("120/minute")
async def admin_quiz_hold(request: Request, run_id: str, admin: AdminIdentity = Depends(require_admin)):
    """Stay on the answer: no auto-advance to the next question."""
    return await _run_action(run_id, admin, "hold")


@app.post("/admin/quiz-runs/{run_id}/finish")
@limiter.limit("60/minute")
async def admin_quiz_finish(request: Request, run_id: str, admin: AdminIdentity = Depends(require_admin)):
    return await _run_action(run_id, admin, "finish")


@app.post("/admin/quiz-runs/{run_id}/cancel")
@limiter.limit("60/minute")
async def admin_quiz_cancel(request: Request, run_id: str, admin: AdminIdentity = Depends(require_admin)):
    return await _run_action(run_id, admin, "cancel")


@app.post("/admin/quiz-runs/{run_id}/write-results")
@limiter.limit("20/minute")
async def admin_quiz_write(request: Request, run_id: str, admin: AdminIdentity = Depends(require_admin)):
    return await _run_action(run_id, admin, "retry_write")


# -- students (§9.2) ---------------------------------------------------------------


def _student_run(code: str):
    run = QUIZ_RUNS.by_student_code(code) if QUIZ_CODE_RE.match(code.lower()) else None
    if run is None:
        raise HTTPException(status_code=404, detail=QUIZ_NOT_FOUND_DETAIL)
    return run


QUIZ_PASS_COOKIE = "quiz_pass"
QUIZ_PASS_MAX_AGE = 600


def _has_quiz_pass(request: Request, run_id: str) -> bool:
    """
    The student opened the QR code currently on the projector. The pass outlives
    the 15-30 s token, so the GitHub sign-in round trip does not lose it.
    """
    cookie = request.cookies.get(QUIZ_PASS_COOKIE)
    if not cookie:
        return False
    try:
        return signer.unsign(cookie, max_age=QUIZ_PASS_MAX_AGE).decode("ascii") == run_id
    except (BadSignature, UnicodeDecodeError):
        return False


@app.get("/quiz/{code}")
@limiter.limit("1000/minute")
async def quiz_info(request: Request, code: str, t: str = ""):
    run = _student_run(code)
    await QUIZ_RUNS.reveal_if_due(run)
    login = student_login(request)
    now = QUIZ_RUNS.clock()
    granted = run.in_room and run.check_entry_token(t, now)
    entry_ok = not run.in_room or granted or _has_quiz_pass(request, run.run_id)
    response = JSONResponse({
        **run.student_snapshot(login, now),
        "logged_in": login is not None,
        "login": login,
        "entry_ok": entry_ok,
        "join_open": run.join_open(),
    })
    if granted:
        response.set_cookie(
            key=QUIZ_PASS_COOKIE,
            value=signer.sign(run.run_id.encode("ascii")).decode("ascii"),
            httponly=True,
            samesite="lax",
            max_age=QUIZ_PASS_MAX_AGE,
            path="/",
            secure=_cookie_secure(),
        )
    return response


class QuizJoinRequest(BaseModel):
    # "Не показывать меня в рейтинге" - remembered on the phone, sent on joining
    hidden: bool = False


@app.post("/quiz/{code}/join")
@limiter.limit("30/minute", key_func=student_rate_key)
async def quiz_join(request: Request, code: str, body: QuizJoinRequest | None = None):
    run = _student_run(code)
    login = student_login(request)
    if login is None:
        raise HTTPException(status_code=401, detail="SESSION_REQUIRED")
    try:
        participant = await QUIZ_RUNS.join(
            run, login, entry_ok=_has_quiz_pass(request, run.run_id), hidden=bool(body and body.hidden)
        )
    except QuizRunError as e:
        return _quiz_error(e)
    return {"joined": True, "group": participant.entry.group, "name": participant.entry.name}


@app.get("/quiz/{code}/events")
async def quiz_events(request: Request, code: str):
    run = _student_run(code)
    login = student_login(request)
    return _sse_response(run, lambda now: run.student_snapshot(login, now))


@app.post("/quiz/{code}/visibility")
@limiter.limit("30/minute", key_func=student_rate_key)
async def quiz_visibility(request: Request, code: str, body: QuizJoinRequest):
    """Show or hide the student's login on the projector's leaderboard."""
    run = _student_run(code)
    login = student_login(request)
    if login is None:
        raise HTTPException(status_code=401, detail="SESSION_REQUIRED")
    try:
        await QUIZ_RUNS.set_hidden(run, login, body.hidden)
    except QuizRunError as e:
        return _quiz_error(e)
    return {"hidden": body.hidden}


class QuizFocus(BaseModel):
    away: bool


@app.post("/quiz/{code}/focus")
@limiter.limit("120/minute", key_func=student_rate_key)
async def quiz_focus(request: Request, code: str, body: QuizFocus):
    """The quiz page went to the background or came back (teacher-only results)."""
    run = _student_run(code)
    login = student_login(request)
    if login is None:
        raise HTTPException(status_code=401, detail="SESSION_REQUIRED")
    try:
        await QUIZ_RUNS.focus(run, login, body.away)
    except QuizRunError as e:
        return _quiz_error(e)
    return {"ok": True}


class QuizAnswer(BaseModel):
    """One of `option` (single choice), `options` (multiple choice), `value` (number, text)."""
    question: int
    option: int | None = None
    options: list[int] | None = Field(default=None, max_length=8)
    value: str | None = Field(default=None, max_length=200)


@app.post("/quiz/{code}/answer")
@limiter.limit("30/minute", key_func=student_rate_key)
async def quiz_answer(request: Request, code: str, body: QuizAnswer):
    run = _student_run(code)
    login = student_login(request)
    if login is None:
        raise HTTPException(status_code=401, detail="SESSION_REQUIRED")
    try:
        await QUIZ_RUNS.answer(run, login, body.question, body.option, options=body.options, value=body.value)
    except QuizRunError as e:
        return _quiz_error(e)
    return {"accepted": True}


# ---------------------------------------------------------------------------
# Scores from a file (docs/SCORE_IMPORT_PLAN.md)
# ---------------------------------------------------------------------------

from grading.score_import import (  # noqa: E402
    KEYS as SCORE_IMPORT_KEYS,
    MAX_FILE_BYTES as MAX_SCORE_IMPORT_BYTES,
    ScoreImportError,
    append_journal,
    detect_key,
    list_columns,
    parse_text,
    parse_upload,
    plan_import,
    read_sheets,
    rows_from_pairs,
    write_plan,
)

SCORE_IMPORT_ERROR_STATUS = {"SHEETS_UNAVAILABLE": 503, "NO_SPREADSHEET": 400}


def _open_score_import_spreadsheet(course_info: dict):
    """Blocking; tests replace it with a fake spreadsheet."""
    spreadsheet_id = course_info.get("google", {}).get("spreadsheet")
    if not spreadsheet_id:
        raise ScoreImportError("NO_SPREADSHEET", "У курса не задана Google-таблица")
    return sheets_client().open_by_key(spreadsheet_id)


def _score_import_sheets(course_info: dict):
    """Blocking: the spreadsheet, its group sheets and its decimal separator."""
    try:
        spreadsheet = _open_score_import_spreadsheet(course_info)
        sheets = read_sheets(spreadsheet, course_info.get("google", {}).get("info-sheet"))
        separator = get_decimal_separator(spreadsheet)
    except ScoreImportError:
        raise
    except Exception as e:
        logger.exception("Score import: the spreadsheet is unavailable")
        raise ScoreImportError("SHEETS_UNAVAILABLE", "Не удалось прочитать Google-таблицу курса") from e
    return sheets, separator


def _score_import_error(e: ScoreImportError):
    raise HTTPException(status_code=SCORE_IMPORT_ERROR_STATUS.get(e.code, 400), detail=e.code)


def _score_import_name_column(course_info: dict) -> int:
    return int(course_info.get("google", {}).get("student-name-column", 1))


def _flag(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@app.get("/admin/courses/{course_id}/sheet-columns")
@limiter.limit("30/minute")
async def admin_sheet_columns(request: Request, course_id: str, admin: AdminIdentity = Depends(require_course_access)):
    """Headers a score can be written under (§5 of the plan)."""
    course_info = get_course_by_id(course_id)
    try:
        sheets, _ = await asyncio.to_thread(_score_import_sheets, course_info)
    except ScoreImportError as e:
        _score_import_error(e)
    return {"columns": list_columns(sheets), "sheets": len(sheets)}


@app.post("/admin/courses/{course_id}/score-import/preview")
@limiter.limit("30/minute")
async def admin_score_import_preview(
    request: Request,
    course_id: str,
    file: UploadFile | None = File(None),
    text: str = Form(""),
    column: str = Form(""),
    key: str = Form(""),
    partial: str = Form(""),
    admin: AdminIdentity = Depends(require_course_access),
):
    """Parse the file, match every row, write nothing."""
    course_info = get_course_by_id(course_id)
    try:
        if file is not None and file.filename:
            data = await file.read(MAX_SCORE_IMPORT_BYTES + 1)
            rows = parse_upload(file.filename, data)
        else:
            rows = parse_text(text)
        if key and key not in SCORE_IMPORT_KEYS:
            raise ScoreImportError("BAD_KEY", "Неизвестный ключ сопоставления")
        detected = detect_key(rows)
        key = key or detected
        sheets, separator = await asyncio.to_thread(_score_import_sheets, course_info)
        plan = plan_import(rows, sheets, _score_import_name_column(course_info), column.strip(), key,
                           _flag(partial), separator)
    except ScoreImportError as e:
        _score_import_error(e)
    return {
        "rows": [{"line": r["line"], "key": r["key"], "value": r["value"]} for r in rows],
        "key": key,
        "detected_key": detected,
        **plan,
    }


class ScoreImportRow(BaseModel):
    line: int
    key: str
    value: str


class ScoreImportApply(BaseModel):
    rows: list[ScoreImportRow]
    column: str
    key: str
    partial: bool = False
    file_name: str = ""


def _apply_score_import(course_info: dict, rows: list[dict], body: ScoreImportApply):
    """Blocking: re-read, re-match, write the rows that are `ok` now."""
    sheets, separator = _score_import_sheets(course_info)
    plan = plan_import(rows, sheets, _score_import_name_column(course_info), body.column.strip(), body.key,
                       body.partial, separator)
    plan["sheets"] = write_plan(plan, sheets, rows)
    return plan


@app.post("/admin/courses/{course_id}/score-import/apply")
@limiter.limit("10/minute")
async def admin_score_import_apply(
    request: Request, course_id: str, body: ScoreImportApply, admin: AdminIdentity = Depends(require_course_access)
):
    """Write; the request's rows are checked again like a file (§8)."""
    course_info = get_course_by_id(course_id)
    try:
        rows = rows_from_pairs((r.line, r.key, r.value) for r in body.rows)
        plan = await asyncio.to_thread(_apply_score_import, course_info, rows, body)
    except ScoreImportError as e:
        _score_import_error(e)
    written = [
        {"sheet": r["sheet"], "cell": r["cell"], "name": r.get("name", ""), "login": r.get("login", ""),
         "value": r["display"]}
        for r in plan["results"] if r["status"] == "ok"
    ]
    append_journal(LOG_DIR, course_id, {
        "time": datetime.now().isoformat(timespec="seconds"),
        "admin": admin.login,
        "column": body.column,
        "file": body.file_name,
        "key": body.key,
        "partial": body.partial,
        "summary": plan["summary"],
        "written": written,
    })
    logger.info(
        f"Score import: course='{course_id}', column='{body.column}', admin='{admin.login}', "
        f"written={len(written)}, summary={plan['summary']}"
    )
    return plan
