"""End-to-end tests: a real MCP client talks to the server in-process, and GitHub is mocked."""

import json
from typing import Any

import httpx2 as httpx
import pytest
from mcp import Client

from github_cicd_mcp import GitHubClient, create_server

pytestmark = pytest.mark.anyio

BASE = "/repos/acme/shop"

RUN_FAILED = {
    "id": 101, "name": "CI", "display_title": "Fix checkout", "run_number": 7, "run_attempt": 1,
    "event": "push", "status": "completed", "conclusion": "failure", "head_branch": "main",
    "head_sha": "abcdef1234567", "workflow_id": 1, "html_url": "https://github.com/acme/shop/actions/runs/101",
    "created_at": "2026-12-01T10:00:00Z", "run_started_at": "2026-12-01T10:00:00Z",
    "updated_at": "2026-12-01T10:03:30Z", "actor": {"login": "dev"},
}
RUN_OK = {**RUN_FAILED, "id": 100, "conclusion": "success", "updated_at": "2026-12-01T10:01:30Z"}

JOBS = {
    "jobs": [
        {
            "id": 555, "run_id": 101, "name": "test", "status": "completed", "conclusion": "failure",
            "started_at": "2026-12-01T10:00:05Z", "completed_at": "2026-12-01T10:03:00Z",
            "html_url": "https://github.com/acme/shop/actions/runs/101/job/555", "runner_name": "gh-1",
            "labels": ["ubuntu-latest"],
            "steps": [
                {"name": "Checkout", "number": 1, "status": "completed", "conclusion": "success"},
                {"name": "Run pytest", "number": 2, "status": "completed", "conclusion": "failure"},
            ],
        },
        {
            "id": 556, "run_id": 101, "name": "lint", "status": "completed", "conclusion": "success",
            "started_at": "2026-12-01T10:00:05Z", "completed_at": "2026-12-01T10:00:50Z",
            "html_url": None, "runner_name": "gh-2", "labels": [], "steps": [],
        },
    ]
}

LOG = (
    "2026-12-01T10:00:06.0000000Z \x1b[36mcollecting tests\x1b[0m\n"
    "2026-12-01T10:02:59.0000000Z FAILED tests/test_cart.py::test_total - AssertionError: 10 != 12\n"
    "2026-12-01T10:03:00.0000000Z ##[error]Process completed with exit code 1.\n"
)


class FakeGitHub:
    """Routes requests to canned responses and records POSTs."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, Any]] = []
        self.dispatched = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if request.url.host == "logs.example.com":
            # The token must never be sent to the log storage host.
            assert "Authorization" not in request.headers
            return httpx.Response(200, text=LOG)
        assert request.headers["Authorization"] == "Bearer test-token"

        if method == "POST":
            body = json.loads(request.content) if request.content else None
            self.posts.append((path, body))
            if path.endswith("/dispatches"):
                self.dispatched = True
            return httpx.Response(204) if path.endswith("/dispatches") else httpx.Response(201, json={})

        if path == f"{BASE}/actions/workflows":
            return httpx.Response(200, json={"total_count": 1, "workflows": [
                {"id": 1, "name": "CI", "path": ".github/workflows/ci.yml", "state": "active",
                 "html_url": "https://github.com/acme/shop/actions/workflows/ci.yml"}]})
        if path == f"{BASE}/actions/runs":
            if request.url.params.get("status") == "failure":
                return httpx.Response(200, json={"total_count": 1, "workflow_runs": [RUN_FAILED]})
            return httpx.Response(200, json={"total_count": 2, "workflow_runs": [RUN_FAILED, RUN_OK]})
        if path == f"{BASE}/actions/workflows/deploy.yml/runs":
            runs = [{**RUN_OK, "id": 900, "name": "Deploy", "event": "workflow_dispatch", "status": "queued"}] if self.dispatched else []
            return httpx.Response(200, json={"total_count": len(runs), "workflow_runs": runs})
        if path == f"{BASE}/actions/runs/101":
            return httpx.Response(200, json=RUN_FAILED)
        if path == f"{BASE}/actions/runs/101/jobs":
            return httpx.Response(200, json=JOBS)
        if path == f"{BASE}/actions/jobs/555/logs":
            # Real GitHub redirects to signed storage; follow_redirects must handle it.
            return httpx.Response(302, headers={"Location": "https://logs.example.com/555.txt"})
        if path == f"{BASE}/actions/runs/999":
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(500, json={"message": f"unexpected {method} {path}"})


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


def make_server(github: FakeGitHub, read_only: bool = False):
    client = GitHubClient("test-token", transport=httpx.MockTransport(github.handler))
    return create_server(client, default_owner="acme", default_repo="shop", read_only=read_only, poll_interval=0)


def payload(result) -> Any:
    assert not result.is_error, result.content
    if result.structured_content is not None:
        return result.structured_content
    return result.content[0].text


async def test_lists_all_tools(github):
    async with Client(make_server(github)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert names == {
        "list_workflows", "list_workflow_runs", "get_workflow_run", "get_job_logs", "diagnose_failed_run",
        "list_run_artifacts", "get_pipeline_health", "trigger_workflow", "rerun_workflow", "rerun_job",
        "cancel_workflow_run",
    }


async def test_read_only_mode_hides_write_tools(github):
    async with Client(make_server(github, read_only=True)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert "trigger_workflow" not in names and "cancel_workflow_run" not in names
    assert "diagnose_failed_run" in names


async def test_list_workflows_uses_default_repo(github):
    async with Client(make_server(github)) as client:
        data = payload(await client.call_tool("list_workflows", {}))
    assert data["workflows"][0]["file"] == ".github/workflows/ci.yml"


async def test_list_runs_summarises(github):
    async with Client(make_server(github)) as client:
        data = payload(await client.call_tool("list_workflow_runs", {"branch": "main"}))
    run = data["runs"][0]
    assert run["sha"] == "abcdef1" and run["duration"] == "3m 30s" and run["actor"] == "dev"


async def test_job_logs_follow_redirect_and_clean(github):
    async with Client(make_server(github)) as client:
        text = payload(await client.call_tool("get_job_logs", {"job_id": 555}))
    assert "AssertionError: 10 != 12" in text
    assert "\x1b[" not in text and "2026-12-01T" not in text


async def test_diagnose_latest_failure(github):
    async with Client(make_server(github)) as client:
        data = payload(await client.call_tool("diagnose_failed_run", {}))
    assert data["run"]["id"] == 101
    failure = data["failures"][0]
    assert failure["job"] == "test" and failure["failed_steps"] == ["#2 Run pytest"]
    assert any("exit code 1" in line for line in failure["error_lines"])


async def test_pipeline_health(github):
    async with Client(make_server(github)) as client:
        data = payload(await client.call_tool("get_pipeline_health", {"branch": "main"}))
    ci = data["workflows"][0]
    assert ci["success_rate"] == "50%" and ci["recent_failures"][0]["id"] == 101


async def test_trigger_workflow_finds_new_run(github):
    async with Client(make_server(github)) as client:
        data = payload(await client.call_tool(
            "trigger_workflow", {"workflow_id": "deploy.yml", "ref": "main", "inputs": {"environment": "staging"}}
        ))
    assert data["run"]["id"] == 900
    assert github.posts == [(f"{BASE}/actions/workflows/deploy.yml/dispatches",
                             {"ref": "main", "inputs": {"environment": "staging"}})]


async def test_rerun_failed_only(github):
    async with Client(make_server(github)) as client:
        payload(await client.call_tool("rerun_workflow", {"run_id": 101, "failed_only": True}))
    assert github.posts[0][0] == f"{BASE}/actions/runs/101/rerun-failed-jobs"


async def test_github_errors_reach_the_model(github):
    async with Client(make_server(github)) as client:
        result = await client.call_tool("get_workflow_run", {"run_id": 999})
    assert result.is_error
    assert "404" in result.content[0].text and "token can see this repository" in result.content[0].text


async def test_missing_repo_is_a_clear_error(github):
    client = GitHubClient("test-token", transport=httpx.MockTransport(github.handler))
    async with Client(create_server(client)) as mcp_client:
        result = await mcp_client.call_tool("list_workflows", {})
    assert result.is_error and "owner and repo are required" in result.content[0].text


async def test_prompt(github):
    async with Client(make_server(github)) as client:
        prompt = await client.get_prompt("fix_failing_ci", {"branch": "main"})
    assert 'branch "main"' in prompt.messages[0].content.text
