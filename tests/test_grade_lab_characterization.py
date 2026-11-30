"""
Characterization tests for grade_lab endpoint.

These tests capture the CURRENT behavior of the grade_lab function.
They serve as a safety net during refactoring - if behavior changes,
these tests will fail, alerting us to unintended changes.

NOTE: These tests mock all external services (GitHub API, Google Sheets).
"""
import re
import json
import pytest
import responses
from unittest.mock import Mock, MagicMock, patch
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _add_workflow_runs(url):
    """The workflow run behind check suite 1: CI times are taken from it."""
    responses.add(
        responses.GET,
        url,
        json={"workflow_runs": [{
            "id": 10, "check_suite_id": 1, "path": ".github/workflows/test.yml",
            "run_started_at": "2024-01-15T10:00:00Z", "head_branch": "main", "run_attempt": 1,
        }]},
        status=200,
    )



def _register_team_repos(repos, org="test-org", prefix="test-task1", status=None):
    """
    Answer GET /repos/{org}/{prefix}-team-N the way GitHub does: the repository
    for a known name, 404 otherwise (teams are found by name, not by listing
    the organization). With `status`, every such request fails with it.
    """
    by_name = {repo["name"].casefold(): repo for repo in repos}

    def callback(request):
        if status is not None:
            return (status, {}, json.dumps({"message": "error"}))
        name = request.url.split("?", 1)[0].rsplit("/", 1)[-1]
        repo = by_name.get(name.casefold())
        if repo is None:
            return (404, {}, json.dumps({"message": "Not Found"}))
        return (200, {}, json.dumps(repo))

    responses.add_callback(
        responses.GET,
        re.compile(rf"^https://api\.github\.com/repos/{re.escape(org)}/{re.escape(prefix)}-team-\d+$"),
        callback=callback,
        content_type="application/json",
    )


class TestGradeLabCharacterization:
    """Characterization tests for grade_lab endpoint."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_env_vars):
        """Setup for each test."""
        pass

    @pytest.fixture
    def mock_get_course_by_id(self, sample_course_config):
        """Mock the get_course_by_id function."""
        with patch('main.get_course_by_id') as mock:
            mock.return_value = sample_course_config
            yield mock

    @responses.activate
    def test_success_all_checks_pass(
        self,
        mock_get_course_by_id,
        mock_gspread,
        mock_service_account_creds,
        sample_course_config,
        mock_request
    ):
        """Test successful grading when all CI checks pass."""
        org = sample_course_config["github"]["organization"]
        repo_name = "test-task1-testuser"

        # Mock GitHub API calls
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py",
            json={"name": "test_main.py"},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/.github/workflows",
            json=[{"name": "test.yml"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits",
            json=[{"sha": "abc123"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123",
            json={"sha": "abc123", "files": []},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123/check-runs",
            json={
                "check_runs": [
                    {"name": "test", "conclusion": "success", "html_url": "http://test", "check_suite": {"id": 1}}
                ]
            },
            status=200
        )
        _add_workflow_runs(f"https://api.github.com/repos/{org}/{repo_name}/actions/runs")

        # Setup worksheet mock
        mock_gspread['worksheet'].row_values.return_value = ["№", "ФИО", "GitHub", "ЛР1"]
        mock_gspread['worksheet'].col_values.return_value = ["", "", "testuser"]

        # Import and call
        from main import grade_lab, GradeRequest
        grade_request = GradeRequest(github="testuser")
        result = grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

        assert result["status"] == "updated"
        assert result["result"] == "v"
        assert "1/1" in result["passed"]
        mock_gspread['worksheet'].update_cell.assert_called_once()

    @responses.activate
    def test_failure_some_checks_fail(
        self,
        mock_get_course_by_id,
        mock_gspread,
        mock_service_account_creds,
        sample_course_config,
        mock_request
    ):
        """Test grading when some CI checks fail."""
        org = sample_course_config["github"]["organization"]
        repo_name = "test-task1-testuser"

        # Mock GitHub API calls
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py",
            json={"name": "test_main.py"},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/.github/workflows",
            json=[{"name": "test.yml"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits",
            json=[{"sha": "abc123"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123",
            json={"sha": "abc123", "files": []},
            status=200
        )
        # Note: "build" is in DEFAULT_JOB_NAMES, so it will be checked along with "test"
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123/check-runs",
            json={
                "check_runs": [
                    {"name": "test", "conclusion": "success", "html_url": "http://test", "check_suite": {"id": 1}},
                    {"name": "build", "conclusion": "failure", "html_url": "http://build", "check_suite": {"id": 1}}
                ]
            },
            status=200
        )
        _add_workflow_runs(f"https://api.github.com/repos/{org}/{repo_name}/actions/runs")

        mock_gspread['worksheet'].row_values.return_value = ["№", "ФИО", "GitHub", "ЛР1"]
        mock_gspread['worksheet'].col_values.return_value = ["", "", "testuser"]

        from main import grade_lab, GradeRequest
        grade_request = GradeRequest(github="testuser")
        result = grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

        assert result["status"] == "updated"
        assert result["result"] == "x"
        assert "1/2" in result["passed"]

    @responses.activate
    def test_missing_test_main_py(
        self,
        mock_get_course_by_id,
        sample_course_config,
        mock_request
    ):
        """Test error when test_main.py is missing."""
        org = sample_course_config["github"]["organization"]
        repo_name = "test-task1-testuser"

        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py",
            json={"message": "Not Found"},
            status=404
        )

        # Репозиторий существует: проверка существования нужна, чтобы
        # отличить "нет репозитория" от "в репозитории нет файла"
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}",
            json={"name": repo_name},
            status=200
        )

        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        grade_request = GradeRequest(github="testuser")
        with pytest.raises(HTTPException) as exc_info:
            grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

        assert exc_info.value.status_code == 400
        assert "test_main.py" in exc_info.value.detail

    @responses.activate
    def test_missing_workflows(
        self,
        mock_get_course_by_id,
        sample_course_config,
        mock_request
    ):
        """Test error when .github/workflows is missing."""
        org = sample_course_config["github"]["organization"]
        repo_name = "test-task1-testuser"

        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py",
            json={"name": "test_main.py"},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/.github/workflows",
            json={"message": "Not Found"},
            status=404
        )

        # Репозиторий существует: проверка существования нужна, чтобы
        # отличить "нет репозитория" от "в репозитории нет файла"
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}",
            json={"name": repo_name},
            status=200
        )

        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        grade_request = GradeRequest(github="testuser")
        with pytest.raises(HTTPException) as exc_info:
            grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

        assert exc_info.value.status_code == 400
        assert "workflows" in exc_info.value.detail.lower()

    @responses.activate
    def test_no_commits(
        self,
        mock_get_course_by_id,
        sample_course_config,
        mock_request
    ):
        """Test error when repository has no commits."""
        org = sample_course_config["github"]["organization"]
        repo_name = "test-task1-testuser"

        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py",
            json={"name": "test_main.py"},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/.github/workflows",
            json=[{"name": "test.yml"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits",
            json=[],
            status=200
        )

        # Репозиторий существует: проверка существования нужна, чтобы
        # отличить "нет репозитория" от "в репозитории нет файла"
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}",
            json={"name": repo_name},
            status=200
        )

        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        grade_request = GradeRequest(github="testuser")
        with pytest.raises(HTTPException) as exc_info:
            grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

        assert exc_info.value.status_code == 404
        assert "коммит" in exc_info.value.detail.lower()

    @responses.activate
    def test_forbidden_test_file_modification(
        self,
        mock_get_course_by_id,
        sample_course_config,
        mock_request
    ):
        """Test error when student modifies test_main.py."""
        org = sample_course_config["github"]["organization"]
        repo_name = "test-task1-testuser"

        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py",
            json={"name": "test_main.py"},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/.github/workflows",
            json=[{"name": "test.yml"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits",
            json=[{"sha": "abc123"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123",
            json={
                "sha": "abc123",
                "files": [{"filename": "test_main.py", "status": "modified"}]
            },
            status=200
        )

        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        grade_request = GradeRequest(github="testuser")
        with pytest.raises(HTTPException) as exc_info:
            grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

        assert exc_info.value.status_code == 403
        assert "test_main.py" in exc_info.value.detail

    @responses.activate
    def test_forbidden_tests_folder_modification(
        self,
        mock_get_course_by_id,
        sample_course_config,
        mock_request
    ):
        """Test error when student modifies tests/ folder."""
        org = sample_course_config["github"]["organization"]
        repo_name = "test-task1-testuser"

        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py",
            json={"name": "test_main.py"},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/.github/workflows",
            json=[{"name": "test.yml"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits",
            json=[{"sha": "abc123"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123",
            json={
                "sha": "abc123",
                "files": [{"filename": "tests/test_example.py", "status": "modified"}]
            },
            status=200
        )

        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        grade_request = GradeRequest(github="testuser")
        with pytest.raises(HTTPException) as exc_info:
            grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

        assert exc_info.value.status_code == 403
        assert "tests" in exc_info.value.detail.lower()

    @responses.activate
    def test_no_ci_checks_pending(
        self,
        mock_get_course_by_id,
        sample_course_config,
        mock_request
    ):
        """Test that empty check_runs returns pending status."""
        org = sample_course_config["github"]["organization"]
        repo_name = "test-task1-testuser"

        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py",
            json={"name": "test_main.py"},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/.github/workflows",
            json=[{"name": "test.yml"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits",
            json=[{"sha": "abc123"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123",
            json={"sha": "abc123", "files": []},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123/check-runs",
            json={"check_runs": []},
            status=200
        )
        _add_workflow_runs(f"https://api.github.com/repos/{org}/{repo_name}/actions/runs")

        from main import grade_lab, GradeRequest
        grade_request = GradeRequest(github="testuser")
        result = grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

        assert result["status"] == "pending"
        assert "⏳" in result["message"]

    @responses.activate
    def test_github_user_not_in_spreadsheet(
        self,
        mock_get_course_by_id,
        mock_gspread,
        mock_service_account_creds,
        sample_course_config,
        mock_request
    ):
        """Test error when GitHub user not found in spreadsheet."""
        org = sample_course_config["github"]["organization"]
        repo_name = "test-task1-unknownuser"

        # Mock all GitHub calls to succeed
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py",
            json={"name": "test_main.py"},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/.github/workflows",
            json=[{"name": "test.yml"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits",
            json=[{"sha": "abc123"}],
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123",
            json={"sha": "abc123", "files": []},
            status=200
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123/check-runs",
            json={"check_runs": [{"name": "test", "conclusion": "success", "html_url": "x", "check_suite": {"id": 1}}]},
            status=200
        )
        _add_workflow_runs(f"https://api.github.com/repos/{org}/{repo_name}/actions/runs")

        # User not in spreadsheet
        mock_gspread['worksheet'].row_values.return_value = ["№", "ФИО", "GitHub", "ЛР1"]
        mock_gspread['worksheet'].col_values.return_value = ["", "", "other_user"]

        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        grade_request = GradeRequest(github="unknownuser")
        with pytest.raises(HTTPException) as exc_info:
            grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

        assert exc_info.value.status_code == 404
        assert "не найден" in exc_info.value.detail.lower()

    def test_missing_course_configuration(self, mock_request):
        """Test error when course configuration is incomplete."""
        with patch('main.get_course_by_id') as mock:
            mock.return_value = {
                "github": {},  # Missing organization
                "google": {"spreadsheet": "test"},
                "labs": {"1": {"short-name": "ЛР1", "github-prefix": "test-task1"}},
                "_meta": {"id": "test"}
            }

            from main import grade_lab, GradeRequest
            from fastapi import HTTPException

            grade_request = GradeRequest(github="testuser")
            with pytest.raises(HTTPException) as exc_info:
                grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

            assert exc_info.value.status_code == 400

    def test_unknown_lab_is_not_found(self, mock_request):
        """
        Несуществующая лаба отвечает 404, а не 400 "Missing course
        configuration": ровно тем же ответом отвечает и лаба, не достигшая
        join.opens-at, иначе публичная проверка подтверждала бы существование
        контрольной (docs/SECRET_JOIN_LINKS_PLAN.md §5).
        """
        with patch('main.get_course_by_id') as mock:
            mock.return_value = {
                "github": {"organization": "test-org"},
                "google": {"spreadsheet": "test"},
                "labs": {"1": {"short-name": "ЛР1", "github-prefix": "test-task1"}},
                "_meta": {"id": "test"}
            }

            from main import grade_lab, GradeRequest
            from fastapi import HTTPException

            grade_request = GradeRequest(github="testuser")
            with pytest.raises(HTTPException) as exc_info:
                grade_lab(mock_request, "test-course", "group1", "ЛР99", grade_request)

            assert exc_info.value.status_code == 404
            assert exc_info.value.detail == "Лабораторная работа не найдена"


class TestGradeLabResponseFormat:
    """Tests for response format consistency."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_env_vars):
        pass

    @responses.activate
    def test_success_response_format(
        self,
        mock_gspread,
        mock_service_account_creds,
        sample_course_config,
        mock_request
    ):
        """Verify success response has all expected fields."""
        with patch('main.get_course_by_id', return_value=sample_course_config):
            org = sample_course_config["github"]["organization"]
            repo_name = "test-task1-testuser"

            # Setup all mocks
            responses.add(responses.GET, f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py", json={}, status=200)
            responses.add(responses.GET, f"https://api.github.com/repos/{org}/{repo_name}/contents/.github/workflows", json=[], status=200)
            responses.add(responses.GET, f"https://api.github.com/repos/{org}/{repo_name}/commits", json=[{"sha": "abc"}], status=200)
            responses.add(responses.GET, f"https://api.github.com/repos/{org}/{repo_name}/commits/abc", json={"files": []}, status=200)
            responses.add(responses.GET, f"https://api.github.com/repos/{org}/{repo_name}/commits/abc/check-runs",
                         json={"check_runs": [{"name": "t", "conclusion": "success", "html_url": "x", "check_suite": {"id": 1}}]}, status=200)
            _add_workflow_runs(f"https://api.github.com/repos/{org}/{repo_name}/actions/runs")

            mock_gspread['worksheet'].row_values.return_value = ["", "", "GitHub"]
            mock_gspread['worksheet'].col_values.return_value = ["", "", "testuser"]

            from main import grade_lab, GradeRequest
            grade_request = GradeRequest(github="testuser")
            result = grade_lab(mock_request, "test-course", "group1", "ЛР1", grade_request)

            # Verify response structure
            assert "status" in result
            assert "result" in result
            assert "message" in result
            assert "passed" in result
            assert "checks" in result
            assert isinstance(result["checks"], list)


class TestParseLabId:
    """Tests for lab ID parsing function."""

    def test_parse_cyrillic_lab_id(self, mock_env_vars):
        """Test parsing Cyrillic lab IDs."""
        from main import parse_lab_id

        assert parse_lab_id("ЛР1") == 1
        assert parse_lab_id("ЛР2") == 2
        assert parse_lab_id("ЛР10") == 10

    def test_parse_latin_lab_id(self, mock_env_vars):
        """Test parsing Latin lab IDs."""
        from main import parse_lab_id

        assert parse_lab_id("lab1") == 1
        assert parse_lab_id("Lab2") == 2

    def test_parse_numeric_only(self, mock_env_vars):
        """Test parsing numeric-only lab IDs."""
        from main import parse_lab_id

        assert parse_lab_id("1") == 1
        assert parse_lab_id("123") == 123

    def test_parse_invalid_lab_id(self, mock_env_vars):
        """Test error on invalid lab ID."""
        from main import parse_lab_id
        from fastapi import HTTPException

        with pytest.raises(HTTPException):
            parse_lab_id("abc")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestGradeLabTeamLab:
    """
    Single grading of a team lab: the team's repository is graded, and the
    result goes into the requesting student's own row only
    (docs/TEAM_ASSIGNMENTS_PLAN.md §10.2).
    """

    @pytest.fixture(autouse=True)
    def setup(self, mock_env_vars):
        from grading.teams import reset_teams_state

        reset_teams_state()
        yield
        reset_teams_state()

    @pytest.fixture
    def team_course_config(self, sample_course_config):
        sample_course_config["labs"]["1"]["team"] = {"size-max": 4}
        return sample_course_config

    def _team_responses(self, org, repo_name, members=("testuser", "mate")):
        prefix = repo_name.rsplit("-team-", 1)[0]
        _register_team_repos(
            [{"name": repo_name, "description": "Пингвины"}], org=org, prefix=prefix,
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/collaborators",
            json=[
                {"login": login, "permissions": {"push": True, "admin": False}}
                for login in members
            ],
            status=200,
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/invitations",
            json=[], status=200,
        )

    def _passing_repo_responses(self, org, repo_name):
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/test_main.py",
            json={"name": "test_main.py"}, status=200,
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/contents/.github/workflows",
            json=[{"name": "test.yml"}], status=200,
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits",
            json=[{"sha": "abc123"}], status=200,
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123",
            json={"sha": "abc123", "files": []}, status=200,
        )
        responses.add(
            responses.GET,
            f"https://api.github.com/repos/{org}/{repo_name}/commits/abc123/check-runs",
            json={"check_runs": [
                {"name": "test", "conclusion": "success", "html_url": "http://test", "check_suite": {"id": 1}}
            ]},
            status=200,
        )
        _add_workflow_runs(f"https://api.github.com/repos/{org}/{repo_name}/actions/runs")

    @responses.activate
    def test_grades_the_team_repository_into_the_students_row(
        self, team_course_config, mock_gspread, mock_service_account_creds, mock_request
    ):
        org = team_course_config["github"]["organization"]
        repo_name = "test-task1-team-1"
        self._team_responses(org, repo_name)
        self._passing_repo_responses(org, repo_name)

        mock_gspread['worksheet'].row_values.return_value = ["№", "ФИО", "GitHub", "ЛР1"]
        mock_gspread['worksheet'].col_values.return_value = ["", "", "testuser"]

        from main import grade_lab, GradeRequest
        with patch("main.get_course_by_id", return_value=team_course_config):
            result = grade_lab(
                mock_request, "test-course", "group1", "ЛР1", GradeRequest(github="testuser"),
            )

        assert result["status"] == "updated"
        assert result["result"] == "v"
        # Only the requesting student's row is written - the endpoint is
        # public and never writes into a groupmate's row.
        mock_gspread['worksheet'].update_cell.assert_called_once()
        # The individual repository name was never requested
        assert not any("test-task1-testuser" in call.request.url for call in responses.calls)

    @responses.activate
    def test_student_without_a_team_gets_a_clear_message(
        self, team_course_config, mock_gspread, mock_service_account_creds, mock_request
    ):
        org = team_course_config["github"]["organization"]
        self._team_responses(org, "test-task1-team-1", members=("mate",))

        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        with patch("main.get_course_by_id", return_value=team_course_config):
            with pytest.raises(HTTPException) as exc_info:
                grade_lab(
                    mock_request, "test-course", "group1", "ЛР1",
                    GradeRequest(github="testuser"),
                )

        assert exc_info.value.status_code == 404
        assert "команде" in exc_info.value.detail
        mock_gspread['worksheet'].update_cell.assert_not_called()

    @responses.activate
    def test_team_below_size_min_is_not_graded(
        self, team_course_config, mock_gspread, mock_service_account_creds, mock_request
    ):
        team_course_config["labs"]["1"]["team"]["size-min"] = 3
        org = team_course_config["github"]["organization"]
        self._team_responses(org, "test-task1-team-1")  # testuser and mate

        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        with patch("main.get_course_by_id", return_value=team_course_config):
            with pytest.raises(HTTPException) as exc_info:
                grade_lab(
                    mock_request, "test-course", "group1", "ЛР1",
                    GradeRequest(github="testuser"),
                )

        assert exc_info.value.status_code == 400
        assert "не меньше 3" in exc_info.value.detail
        mock_gspread['worksheet'].update_cell.assert_not_called()
        assert not any("/commits" in call.request.url for call in responses.calls)

    @responses.activate
    def test_unavailable_teams_return_502(
        self, team_course_config, mock_gspread, mock_service_account_creds, mock_request
    ):
        org = team_course_config["github"]["organization"]
        _register_team_repos([], org=org, prefix=team_course_config["labs"]["1"]["github-prefix"], status=500)

        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        with patch("main.get_course_by_id", return_value=team_course_config):
            with pytest.raises(HTTPException) as exc_info:
                grade_lab(
                    mock_request, "test-course", "group1", "ЛР1",
                    GradeRequest(github="testuser"),
                )

        assert exc_info.value.status_code == 502


class TestLabVisibilityWindow:
    """
    Окно доступности на публичных путях (docs/SECRET_JOIN_LINKS_PLAN.md §5,
    этап 4 чек-листа): до opens-at работы нет ни в списке, ни в проверке, а
    после открытия - есть, включая лабу за секретной ссылкой.
    """

    PAST = "2000-01-01 10:00"
    FUTURE = "2099-01-01 10:00"

    @pytest.fixture(autouse=True)
    def setup(self, mock_env_vars):
        pass

    def course(self, join_section):
        return {
            "name": "Test Course",
            "timezone": "UTC+3",
            "github": {"organization": "test-org"},
            "google": {"spreadsheet": "test"},
            "labs": {
                "1": {"short-name": "ЛР1", "github-prefix": "test-task1"},
                "7": {
                    "short-name": "Тест / КР",
                    "github-prefix": "kr1",
                    "join": join_section,
                },
            },
            "_meta": {"id": "test"},
        }

    def grade(self, mock_request, course, lab_id):
        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        with patch("main.get_course_by_id", return_value=course):
            with pytest.raises(HTTPException) as exc_info:
                grade_lab(mock_request, "test-course", "group1", lab_id, GradeRequest(github="testuser"))
        return exc_info.value

    def test_lab_before_opens_at_answers_like_a_missing_lab(self, mock_request):
        course = self.course({"link": "secret", "opens-at": self.FUTURE})
        hidden = self.grade(mock_request, course, "7")
        missing = self.grade(mock_request, course, "ЛР99")
        assert (hidden.status_code, hidden.detail) == (missing.status_code, missing.detail)
        assert hidden.status_code == 404

    def test_lab_addressed_by_short_name_is_hidden_too(self, mock_request):
        course = self.course({"link": "secret", "opens-at": self.FUTURE})
        hidden = self.grade(mock_request, course, "Тест / КР")
        assert hidden.status_code == 404

    def test_open_secret_lab_is_graded_normally(self, mock_request, mock_gspread, mock_service_account_creds):
        """
        После открытия студент проверяет контрольную сам: резолв лабы
        проходит, и дальше работает обычный сценарий (здесь - до первого
        обращения к GitHub).
        """
        from main import grade_lab, GradeRequest
        from fastapi import HTTPException

        course = self.course({"link": "secret", "opens-at": self.PAST})
        with patch("main.get_course_by_id", return_value=course):
            with patch("main.evaluate_student") as evaluate:
                evaluate.return_value = MagicMock(
                    status="pending", message="ждём CI", passed=False, checks=[]
                )
                result = grade_lab(
                    mock_request, "test-course", "group1", "7", GradeRequest(github="testuser")
                )
        assert result["status"] == "pending"
        assert evaluate.called

    def test_lab_list_hides_a_lab_before_opens_at(self, mock_request, mock_gspread, mock_service_account_creds):
        from main import get_course_labs

        course = self.course({"link": "secret", "opens-at": self.FUTURE})
        mock_gspread["worksheet"].row_values.return_value = ["№", "ФИО", "ЛР1", "Тест / КР"]
        with patch("main.get_course_by_id", return_value=course):
            labs = get_course_labs(mock_request, "test-course", "group1")
        assert labs == ["ЛР1"]

    def test_lab_list_shows_an_open_secret_lab(self, mock_request, mock_gspread, mock_service_account_creds):
        """Секретность прячет ссылку, а не сданную работу."""
        from main import get_course_labs

        course = self.course({"link": "secret", "opens-at": self.PAST})
        mock_gspread["worksheet"].row_values.return_value = ["№", "ФИО", "ЛР1", "Тест / КР"]
        with patch("main.get_course_by_id", return_value=course):
            labs = get_course_labs(mock_request, "test-course", "group1")
        assert labs == ["ЛР1", "Тест / КР"]

    def test_lab_list_still_shows_labs_without_join_section(self, mock_request, mock_gspread, mock_service_account_creds):
        from main import get_course_labs

        course = self.course({"link": "public"})
        mock_gspread["worksheet"].row_values.return_value = ["№", "ФИО", "ЛР1", "Тест / КР"]
        with patch("main.get_course_by_id", return_value=course):
            labs = get_course_labs(mock_request, "test-course", "group1")
        assert labs == ["ЛР1", "Тест / КР"]
