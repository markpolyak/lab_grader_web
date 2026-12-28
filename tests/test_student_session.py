"""
One GitHub sign-in for every student page: /student/login and the shared
student_session, /join without a second trip to GitHub, and the grading form
that a signed-in, registered student does not have to fill in.

Courses, the spreadsheet fake and the clock are those of the queue tests.
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
import responses
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main as main_module
from main import app
from tests.test_queue_endpoints import (  # noqa: F401 - fixtures
    COURSE,
    FRONT,
    WritableSheet,
    browser,
    clock,
    courses_dir,
    github_oauth,
    queue_env,
    sheets,
    student,
)


def qs(location):
    return parse_qs(urlparse(location).query)


def set_cookies(response):
    return response.headers.get_list("set-cookie")


class TestStudentLogin:
    def test_redirects_to_github_with_the_return_page(self):
        response = browser().get("/student/login", params={"next": "/q/abc234"}, follow_redirects=False)
        assert urlparse(response.headers["location"]).netloc == "github.com"
        purpose, payload = main_module._parse_oauth_state(qs(response.headers["location"])["state"][0])
        assert (purpose, payload["next"]) == ("student", "/q/abc234")
        assert response.cookies.get("oauth_nonce") == payload["nonce"]

    @pytest.mark.parametrize("next_path", [
        "https://evil.example/", "//evil.example/x", "/\\evil.example", "evil", "/x\nSet-Cookie: a=b", "/" + "a" * 600,
    ])
    def test_return_page_is_only_a_local_path(self, next_path):
        response = browser().get("/student/login", params={"next": next_path}, follow_redirects=False)
        _purpose, payload = main_module._parse_oauth_state(qs(response.headers["location"])["state"][0])
        assert payload["next"] == "/"

    def test_signed_in_student_goes_straight_back(self):
        response = student("alice").get("/student/login", params={"next": "/q/abc234"}, follow_redirects=False)
        assert response.headers["location"] == f"{FRONT}/q/abc234"

    def test_full_sign_in(self):
        client = browser()
        start = client.get("/student/login", params={"next": "/course/os/groups"}, follow_redirects=False)
        state = qs(start.headers["location"])["state"][0]
        with responses.RequestsMock() as rsps:
            github_oauth(rsps, "Alice")
            response = client.get("/join/callback", params={"code": "c", "state": state}, follow_redirects=False)
        assert response.headers["location"] == f"{FRONT}/course/os/groups"
        assert client.get("/student/session").json() == {"login": "Alice"}

    def test_code_of_another_browser_signs_nobody_in(self):
        """Login CSRF: a link with someone else's code and state must not sign the victim in."""
        start = browser().get("/student/login", params={"next": "/q/abc234"}, follow_redirects=False)
        state = qs(start.headers["location"])["state"][0]
        victim = browser()
        with responses.RequestsMock():                       # GitHub не спрашивают
            response = victim.get("/join/callback", params={"code": "c", "state": state}, follow_redirects=False)
        assert qs(response.headers["location"])["login_error"] == ["access_denied"]
        assert not any(c.startswith("student_session=") for c in set_cookies(response))
        assert victim.get("/student/session").json() == {"login": None}

    def test_without_oauth_app(self, monkeypatch):
        monkeypatch.setattr(main_module, "GITHUB_OAUTH_CLIENT_ID", None)
        assert browser().get("/student/login", follow_redirects=False).status_code == 503


class TestSessionAndLogout:
    def test_anonymous(self):
        assert TestClient(app).get("/student/session").json() == {"login": None}

    def test_logout(self):
        client = browser()
        client.cookies.set("student_session", main_module._build_student_session("alice"), domain="testserver.local")
        response = client.post("/student/logout")
        assert response.status_code == 200
        cookie = next(c for c in set_cookies(response) if c.startswith("student_session="))
        assert "Max-Age=0" in cookie and "Path=/" in cookie

    def test_logout_from_another_site_is_refused(self):
        response = student("alice").post("/student/logout", headers={"Origin": "https://evil.example"})
        assert response.status_code == 403


class TestJoinWithSession:
    """/join/.../start of a signed-in student creates the repository without GitHub OAuth."""

    @pytest.fixture
    def join_lab(self, courses_dir, monkeypatch):
        course = main_module.get_course_by_id(COURSE)
        course["labs"]["1"]["template-repo"] = "os-task1-template"
        monkeypatch.setattr(main_module, "get_course_by_id", lambda course_id: course)
        return course

    def test_individual_lab(self, join_lab):
        with patch.object(main_module.RepoProvisioner, "provision") as provision:
            provision.return_value = SimpleNamespace(
                status=main_module.ProvisionStatus.OK, repo_url="https://github.com/suai-os/os-task1-alice",
                error_code=None,
            )
            response = student("alice").get(f"/join/{COURSE}/1/start", follow_redirects=False)
        params = qs(response.headers["location"])
        assert urlparse(response.headers["location"]).netloc == "front.example.com"
        assert params["status"] == ["success"] and params["username"] == ["alice"]
        assert provision.call_args.args[3] == "alice"

    def test_anonymous_still_goes_to_github(self, join_lab):
        response = browser().get(f"/join/{COURSE}/1/start", follow_redirects=False)
        assert urlparse(response.headers["location"]).netloc == "github.com"
        purpose, payload = main_module._parse_oauth_state(qs(response.headers["location"])["state"][0])
        assert purpose == "join" and payload["course_id"] == COURSE

    def test_join_sign_in_signs_the_student_in_everywhere(self, join_lab):
        client = browser()
        start = client.get(f"/join/{COURSE}/1/start", follow_redirects=False)
        state = qs(start.headers["location"])["state"][0]
        with patch.object(main_module.RepoProvisioner, "provision") as provision, responses.RequestsMock() as rsps:
            provision.return_value = SimpleNamespace(
                status=main_module.ProvisionStatus.OK, repo_url="https://github.com/x/y", error_code=None
            )
            github_oauth(rsps, "alice")
            client.get("/join/callback", params={"code": "c", "state": state}, follow_redirects=False)
        assert client.get("/student/session").json() == {"login": "alice"}


class TestOneClickGrading:
    """GET /courses/{c}/groups/{g}/me and grading without the form."""

    def me(self, client, group="4431"):
        return client.get(f"/courses/{COURSE}/groups/{group}/me").json()

    def test_anonymous(self):
        assert self.me(TestClient(app)) == {"login": None}

    def test_registered_in_this_group(self):
        assert self.me(student("alice")) == {"login": "alice", "registered": True, "name": "Алексеева Анна"}

    def test_login_case_does_not_matter(self):
        assert self.me(student("Alice"))["registered"] is True

    def test_registered_in_another_group(self):
        assert self.me(student("dave")) == {"login": "dave", "registered": False, "group": "4432"}

    def test_not_registered(self):
        assert self.me(student("zhora")) == {"login": "zhora", "registered": False}

    def test_spreadsheet_down(self, sheets):
        sheets.fail = True
        assert self.me(student("alice")) == {"login": "alice", "registered": None, "error": "SHEETS_UNAVAILABLE"}

    def grade(self, client, body):
        outcome = SimpleNamespace(status="pending", message="CI ещё идёт", passed=None, checks=[])
        with patch.object(main_module, "evaluate_student", return_value=outcome) as evaluate:
            response = client.post(f"/courses/{COURSE}/groups/4431/labs/ЛР1/grade", json=body)
        return response, evaluate

    def test_grading_takes_the_login_of_the_session(self):
        response, evaluate = self.grade(student("alice"), {})
        assert response.status_code == 200, response.text
        assert evaluate.call_args.args[2] == "alice"

    def test_grading_without_session_and_login_is_refused(self):
        response, evaluate = self.grade(TestClient(app), {})
        assert response.status_code == 401
        evaluate.assert_not_called()

    def test_form_without_sign_in_works_as_before(self):
        response, evaluate = self.grade(TestClient(app), {"github": "bob"})
        assert response.status_code == 200
        assert evaluate.call_args.args[2] == "bob"


class TestRegistrationWithSession:
    @pytest.fixture
    def register(self, sheets, monkeypatch):
        sheets.sheets["4432"].append(["2", "Жуков Жора", "", "", "", ""])
        monkeypatch.setattr(main_module, "sheets_client", lambda: WritableSheet(sheets.sheets))

        def run(client, **body):
            form = {"surname": "Жуков", "name": "Жора", "patronymic": "", **body}
            return client.post(f"/courses/{COURSE}/groups/4432/register", json=form)

        return run

    def test_login_comes_from_the_session_not_from_the_form(self, register, sheets):
        """A signed-in student registers only their own confirmed login - GitHub is not even asked."""
        with responses.RequestsMock():
            response = register(student("zhora"), github="somebody-else")
        assert response.json()["status"] == "registered"
        assert sheets.sheets["4432"][-1][2] == "zhora"

    def test_registered_student_is_seen_at_once(self, register):
        client = student("zhora")
        assert TestOneClickGrading().me(client, "4432")["registered"] is False
        register(client)
        assert TestOneClickGrading().me(client, "4432")["registered"] is True

    def test_queue_sees_the_registration_at_once(self, register):
        client = student("zhora")
        assert client.get(f"/courses/{COURSE}/queue").json()["viewer_error"] == "STUDENT_NOT_FOUND"
        register(client)
        assert client.get(f"/courses/{COURSE}/queue").json()["viewer"]["group"] == "4432"

    def test_anonymous_form_needs_a_login(self, register):
        response = register(TestClient(app))
        assert response.status_code == 422
