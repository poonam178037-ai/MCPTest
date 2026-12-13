"""MCP server exposing GitHub Actions (CI/CD) to AI assistants."""

# No `from __future__ import annotations` here: tool signatures use type aliases
# defined inside create_server, and the SDK must see them as real objects.
import logging
import os
import sys
from collections import defaultdict
from typing import Annotated, Any, Literal
from urllib.parse import quote

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .formatting import (
    artifact_summary,
    error_highlights,
    fmt_seconds,
    job_summary,
    run_summary,
    seconds_between,
    tail_log,
    workflow_summary,
)
from .github import GitHubClient

log = logging.getLogger("github_cicd_mcp")

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)

RunStatus = Literal[
    "completed", "action_required", "cancelled", "failure", "neutral", "skipped", "stale",
    "success", "timed_out", "in_progress", "queued", "requested", "waiting", "pending",
]

FAILED = {"failure", "timed_out", "startup_failure"}


def create_server(
    client: GitHubClient,
    *,
    default_owner: str | None = None,
    default_repo: str | None = None,
    read_only: bool = False,
    poll_interval: float = 2.0,
) -> MCPServer:
    """Build the MCP server. The client is injected so tests can mock GitHub."""

    instructions = "Tools for inspecting and operating GitHub Actions CI/CD pipelines."
    if default_owner and default_repo:
        instructions += f" When owner/repo are omitted, {default_owner}/{default_repo} is used."
    if read_only:
        instructions += " This server is read-only."

    mcp = MCPServer(name="github-cicd-mcp", version="1.0.0", instructions=instructions)

    # Parameter types shared by many tools
    Owner = Annotated[
        str | None,
        Field(description="Repository owner (user or org)." + (f' Defaults to "{default_owner}".' if default_owner else "")),
    ]
    Repo = Annotated[
        str | None,
        Field(description="Repository name." + (f' Defaults to "{default_repo}".' if default_repo else "")),
    ]
    WorkflowId = Annotated[int | str, Field(description='Workflow ID or file name, e.g. "ci.yml".')]
    RunId = Annotated[int, Field(description="Workflow run ID.")]

    def repo_path(owner: str | None, repo: str | None) -> str:
        owner = owner or default_owner
        repo = repo or default_repo
        if not owner or not repo:
            raise ToolError("owner and repo are required (or set GITHUB_OWNER and GITHUB_REPO for the server).")
        return f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"

    def runs_path(base: str, workflow_id: int | str | None) -> str:
        if workflow_id is None:
            return f"{base}/actions/runs"
        return f"{base}/actions/workflows/{quote(str(workflow_id), safe='')}/runs"

    # ------------------------------------------------------------------
    # Read-only tools
    # ------------------------------------------------------------------

    @mcp.tool(annotations=READ)
    async def list_workflows(owner: Owner = None, repo: Repo = None) -> dict[str, Any]:
        """List the GitHub Actions workflows defined in a repository."""
        data = await client.get(f"{repo_path(owner, repo)}/actions/workflows", per_page=100)
        return {"total": data["total_count"], "workflows": [workflow_summary(w) for w in data["workflows"]]}

    @mcp.tool(annotations=READ)
    async def list_workflow_runs(
        owner: Owner = None,
        repo: Repo = None,
        workflow_id: Annotated[int | str | None, Field(description='Only runs of this workflow (ID or file name, e.g. "ci.yml").')] = None,
        branch: Annotated[str | None, Field(description="Only runs for this branch.")] = None,
        status: Annotated[RunStatus | None, Field(description="Filter by status or conclusion.")] = None,
        event: Annotated[str | None, Field(description='Triggering event, e.g. "push", "pull_request".')] = None,
        actor: Annotated[str | None, Field(description="Login of the user who triggered the run.")] = None,
        per_page: Annotated[int, Field(ge=1, le=100)] = 15,
        page: Annotated[int, Field(ge=1)] = 1,
    ) -> dict[str, Any]:
        """List recent CI/CD runs, optionally for one workflow, filtered by branch, status, event or actor."""
        data = await client.get(
            runs_path(repo_path(owner, repo), workflow_id),
            branch=branch, status=status, event=event, actor=actor, per_page=per_page, page=page,
        )
        return {"total": data["total_count"], "runs": [run_summary(r) for r in data["workflow_runs"]]}

    @mcp.tool(annotations=READ)
    async def get_workflow_run(run_id: RunId, owner: Owner = None, repo: Repo = None) -> dict[str, Any]:
        """Get one workflow run with all of its jobs and their steps."""
        base = repo_path(owner, repo)
        run = await client.get(f"{base}/actions/runs/{run_id}")
        jobs = await client.get(f"{base}/actions/runs/{run_id}/jobs", filter="latest", per_page=100)
        return {**run_summary(run), "jobs": [job_summary(j) for j in jobs["jobs"]]}

    @mcp.tool(annotations=READ, structured_output=False)
    async def get_job_logs(
        job_id: Annotated[int, Field(description="Job ID (from get_workflow_run).")],
        owner: Owner = None,
        repo: Repo = None,
        tail_lines: Annotated[int, Field(ge=10, le=3000, description="Lines from the end of the log to return.")] = 300,
    ) -> str:
        """Download one job's log. Returns error-like lines plus the last N lines, cleaned of colour codes."""
        raw = await client.get_text(f"{repo_path(owner, repo)}/actions/jobs/{job_id}/logs")
        parts = []
        highlights = error_highlights(raw)
        if highlights:
            parts.append("Error-like lines:\n" + "\n".join(f"  • {line}" for line in highlights) + "\n")
        parts.append("Log tail:\n" + tail_log(raw, tail_lines))
        return "\n".join(parts)

    @mcp.tool(annotations=READ)
    async def diagnose_failed_run(
        owner: Owner = None,
        repo: Repo = None,
        run_id: Annotated[int | None, Field(description="Run to diagnose. Omit to use the latest failed run.")] = None,
        workflow_id: Annotated[int | str | None, Field(description="Limit the 'latest failed run' search to this workflow.")] = None,
        branch: Annotated[str | None, Field(description="Limit the 'latest failed run' search to this branch.")] = None,
        tail_lines: Annotated[int, Field(ge=20, le=1000, description="Log lines to include per failed job.")] = 120,
        max_jobs: Annotated[int, Field(ge=1, le=10)] = 3,
    ) -> dict[str, Any]:
        """Explain why a run failed: the failed jobs and steps, error lines and log excerpts, in one call.

        Without run_id, uses the most recent failed run (optionally on a branch or workflow)."""
        base = repo_path(owner, repo)
        if run_id is None:
            recent = await client.get(runs_path(base, workflow_id), status="failure", branch=branch, per_page=1)
            if not recent["workflow_runs"]:
                return {"message": "No failed runs found for that filter."}
            run_id = recent["workflow_runs"][0]["id"]

        run = await client.get(f"{base}/actions/runs/{run_id}")
        jobs = (await client.get(f"{base}/actions/runs/{run_id}/jobs", filter="latest", per_page=100))["jobs"]
        failed = [j for j in jobs if j.get("conclusion") in FAILED]

        if not failed:
            return {
                "run": run_summary(run),
                "note": f"No failed jobs in this run (conclusion: {run.get('conclusion') or run.get('status')}).",
                "jobs": [job_summary(j, include_steps=False) for j in jobs],
            }

        failures = []
        for job in failed[:max_jobs]:
            steps = [f"#{s['number']} {s['name']}" for s in job.get("steps") or [] if s.get("conclusion") in FAILED]
            try:
                raw = await client.get_text(f"{base}/actions/jobs/{job['id']}/logs")
                errors, log_tail = error_highlights(raw, 15), tail_log(raw, tail_lines)
            except ToolError as exc:
                errors, log_tail = [], f"(could not fetch log: {exc})"
            failures.append({
                "job": job["name"],
                "job_id": job["id"],
                "url": job.get("html_url"),
                "failed_steps": steps,
                "error_lines": errors,
                "log_tail": log_tail,
            })

        result: dict[str, Any] = {"run": run_summary(run), "failed_job_count": len(failed), "failures": failures}
        if len(failed) > max_jobs:
            result["note"] = f"Showing {max_jobs} of {len(failed)} failed jobs."
        return result

    @mcp.tool(annotations=READ)
    async def list_run_artifacts(run_id: RunId, owner: Owner = None, repo: Repo = None) -> dict[str, Any]:
        """List build artifacts uploaded by a workflow run."""
        data = await client.get(f"{repo_path(owner, repo)}/actions/runs/{run_id}/artifacts", per_page=100)
        return {"total": data["total_count"], "artifacts": [artifact_summary(a) for a in data["artifacts"]]}

    @mcp.tool(annotations=READ)
    async def get_pipeline_health(
        owner: Owner = None,
        repo: Repo = None,
        branch: Annotated[str | None, Field(description='Branch to analyse, e.g. "main".')] = None,
        sample: Annotated[int, Field(ge=5, le=100, description="Number of recent completed runs to analyse.")] = 30,
    ) -> dict[str, Any]:
        """Summarise CI health per workflow: success rate, average duration and recent failures."""
        data = await client.get(
            f"{repo_path(owner, repo)}/actions/runs", status="completed", branch=branch, per_page=sample
        )
        by_workflow: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in data["workflow_runs"]:
            by_workflow[r.get("name") or str(r["workflow_id"])].append(r)

        workflows = []
        for name, runs in by_workflow.items():
            counted = [r for r in runs if r.get("conclusion") not in ("cancelled", "skipped")]
            successes = sum(1 for r in counted if r.get("conclusion") == "success")
            secs = [
                s for r in runs
                if (s := seconds_between(r.get("run_started_at") or r.get("created_at"), r.get("updated_at")))
            ]
            workflows.append({
                "workflow": name,
                "runs": len(runs),
                "success_rate": f"{round(successes / len(counted) * 100)}%" if counted else "n/a",
                "last_conclusion": runs[0].get("conclusion"),
                "last_run_url": runs[0].get("html_url"),
                "avg_duration": fmt_seconds(sum(secs) // len(secs)) if secs else None,
                "recent_failures": [
                    {"id": r["id"], "title": r.get("display_title"), "branch": r.get("head_branch"), "url": r.get("html_url")}
                    for r in runs if r.get("conclusion") == "failure"
                ][:3],
            })
        return {"branch": branch or "(all)", "analysed_runs": len(data["workflow_runs"]), "workflows": workflows}

    # ------------------------------------------------------------------
    # Write tools (not registered in read-only mode)
    # ------------------------------------------------------------------

    if not read_only:

        @mcp.tool(annotations=WRITE)
        async def trigger_workflow(
            workflow_id: WorkflowId,
            ref: Annotated[str, Field(description='Branch or tag to run on, e.g. "main".')],
            owner: Owner = None,
            repo: Repo = None,
            inputs: Annotated[
                dict[str, str] | None, Field(description="Values for the workflow's workflow_dispatch inputs.")
            ] = None,
        ) -> dict[str, Any]:
            """Start a workflow manually (workflow_dispatch). The workflow must declare `on: workflow_dispatch`."""
            base = repo_path(owner, repo)
            wf_runs = runs_path(base, workflow_id)
            before = await client.get(wf_runs, event="workflow_dispatch", branch=ref, per_page=5)
            seen = {r["id"] for r in before["workflow_runs"]}

            await client.post(
                f"{base}/actions/workflows/{quote(str(workflow_id), safe='')}/dispatches",
                json={"ref": ref, "inputs": inputs or {}},
            )

            # The dispatch API returns no run ID, so look for the new run briefly.
            for _ in range(5):
                await anyio.sleep(poll_interval)
                after = await client.get(wf_runs, event="workflow_dispatch", branch=ref, per_page=5)
                new = [r for r in after["workflow_runs"] if r["id"] not in seen]
                if new:
                    return {"message": "Workflow triggered.", "run": run_summary(new[0])}
            return {"message": f'Workflow dispatched on "{ref}". The run has not appeared yet; check list_workflow_runs shortly.'}

        @mcp.tool(annotations=WRITE, structured_output=False)
        async def rerun_workflow(
            run_id: RunId,
            owner: Owner = None,
            repo: Repo = None,
            failed_only: Annotated[bool, Field(description="Re-run only the failed jobs and their dependents.")] = False,
            enable_debug_logging: bool = False,
        ) -> str:
            """Re-run a workflow run, or only its failed jobs."""
            endpoint = "rerun-failed-jobs" if failed_only else "rerun"
            await client.post(
                f"{repo_path(owner, repo)}/actions/runs/{run_id}/{endpoint}",
                json={"enable_debug_logging": enable_debug_logging},
            )
            return f"Re-run requested for run {run_id}{' (failed jobs only)' if failed_only else ''}."

        @mcp.tool(annotations=WRITE, structured_output=False)
        async def rerun_job(
            job_id: Annotated[int, Field(description="Job ID to re-run.")],
            owner: Owner = None,
            repo: Repo = None,
            enable_debug_logging: bool = False,
        ) -> str:
            """Re-run a single job (and any jobs that depend on it)."""
            await client.post(
                f"{repo_path(owner, repo)}/actions/jobs/{job_id}/rerun",
                json={"enable_debug_logging": enable_debug_logging},
            )
            return f"Re-run requested for job {job_id}."

        @mcp.tool(annotations=DESTRUCTIVE, structured_output=False)
        async def cancel_workflow_run(
            run_id: RunId,
            owner: Owner = None,
            repo: Repo = None,
            force: Annotated[bool, Field(description="Force-cancel a run that ignores a normal cancel.")] = False,
        ) -> str:
            """Cancel a queued or in-progress workflow run."""
            endpoint = "force-cancel" if force else "cancel"
            await client.post(f"{repo_path(owner, repo)}/actions/runs/{run_id}/{endpoint}")
            return f"Cancellation requested for run {run_id}{' (forced)' if force else ''}."

    # ------------------------------------------------------------------
    # Prompt
    # ------------------------------------------------------------------

    @mcp.prompt(title="Fix failing CI")
    def fix_failing_ci(owner: str | None = None, repo: str | None = None, branch: str | None = None) -> str:
        """Investigate the latest failed CI run and propose a fix."""
        target = ", ".join(f'{k} "{v}"' for k, v in (("owner", owner), ("repo", repo), ("branch", branch)) if v)
        return (
            f"Use diagnose_failed_run{' with ' + target if target else ''} to find the latest CI failure. "
            "Identify the root cause from the failed steps and log lines, say whether it looks like a real bug, "
            "a flaky test, or an infrastructure/config problem, and propose a concrete fix. "
            "Only re-run the workflow if the failure looks flaky, and ask me first."
        )

    return mcp


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def main() -> None:
    # stdout carries the MCP protocol over stdio, so logs go to stderr.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN")
    if not token:
        print("github-cicd-mcp: set GITHUB_TOKEN (a GitHub personal access token) before starting.", file=sys.stderr)
        sys.exit(1)

    read_only = _truthy(os.environ.get("GITHUB_MCP_READ_ONLY"))
    server = create_server(
        GitHubClient(token, os.environ.get("GITHUB_API_URL")),
        default_owner=os.environ.get("GITHUB_OWNER"),
        default_repo=os.environ.get("GITHUB_REPO"),
        read_only=read_only,
    )

    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    log.info("github-cicd-mcp starting (%s%s)", transport, ", read-only" if read_only else "")
    if transport == "streamable-http":
        server.run(
            "streamable-http",
            host=os.environ.get("MCP_HOST", "127.0.0.1"),
            port=int(os.environ.get("MCP_PORT", "8000")),
        )
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
