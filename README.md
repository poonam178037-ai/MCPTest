# github-cicd-mcp (Python)

An MCP (Model Context Protocol) server that connects Claude, or any MCP client, to your **GitHub Actions CI/CD pipelines**. It's built on the official [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (v2).

Ask things like:

- "Why did CI fail on main?"
- "Show me the last 10 runs of the deploy workflow."
- "How healthy is our pipeline this week?"
- "Re-run only the failed jobs of run 123456789."
- "Trigger deploy.yml on main with environment=staging."

## Tools

| Tool | What it does | Writes? |
|---|---|---|
| `list_workflows` | Lists the workflows in a repo | — |
| `list_workflow_runs` | Lists recent runs, filtered by workflow, branch, status, event or actor | — |
| `get_workflow_run` | Run details plus every job and step | — |
| `get_job_logs` | Log tail for one job, with error lines pulled out | — |
| `diagnose_failed_run` | Failed jobs and steps with log excerpts in one call (defaults to the latest failure) | — |
| `list_run_artifacts` | Build artifacts uploaded by a run | — |
| `get_pipeline_health` | Success rate, average duration and recent failures per workflow | — |
| `trigger_workflow` | Starts a `workflow_dispatch` workflow with inputs and returns the new run | ✅ |
| `rerun_workflow` | Re-runs a whole run, or only its failed jobs | ✅ |
| `rerun_job` | Re-runs one job | ✅ |
| `cancel_workflow_run` | Cancels a run (normal or forced) | ✅ |

There is also one prompt, `fix_failing_ci`, which tells the model to diagnose the latest failure and propose a fix.

## Install

Requires Python 3.10 or later.

```bash
# with uv (recommended)
uv sync

# or with pip
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

## GitHub token

**Fine-grained token (recommended):** GitHub → Settings → Developer settings → Fine-grained tokens. Choose your repositories, then set **Actions** to *Read-only*, or to *Read and write* if you want to trigger, re-run and cancel.

**Classic token:** the `repo` scope, plus `workflow` to trigger workflows.

## Connect it to your MCP client

**Claude Desktop**: edit `claude_desktop_config.json`:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "github-cicd": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/github-cicd-mcp-python", "run", "github-cicd-mcp"],
      "env": {
        "GITHUB_TOKEN": "github_pat_xxx",
        "GITHUB_OWNER": "your-org",
        "GITHUB_REPO": "your-repo"
      }
    }
  }
}
```

If you installed with pip instead, use `"command": "/absolute/path/to/.venv/bin/github-cicd-mcp"` and drop `args`.

**Claude Code:**

```bash
claude mcp add github-cicd \
  -e GITHUB_TOKEN=github_pat_xxx -e GITHUB_OWNER=your-org -e GITHUB_REPO=your-repo \
  -- uv --directory /absolute/path/to/github-cicd-mcp-python run github-cicd-mcp
```

**Run it as an HTTP service** (for example, next to your application):

```bash
MCP_TRANSPORT=streamable-http MCP_HOST=0.0.0.0 MCP_PORT=8000 GITHUB_TOKEN=... github-cicd-mcp
# MCP endpoint: http://<host>:8000/mcp
```

If you expose it beyond localhost, put it behind authentication (a reverse proxy, VPN, etc.), because anyone who can reach it can act with your token.

## Configuration

| Variable | Required | Description |
|---|---|---|
| `GITHUB_TOKEN` | yes | GitHub token (`GITHUB_PERSONAL_ACCESS_TOKEN` also works) |
| `GITHUB_OWNER` / `GITHUB_REPO` | no | Default repository, so you don't have to name it every time |
| `GITHUB_MCP_READ_ONLY` | no | `true` turns off trigger, re-run and cancel |
| `GITHUB_API_URL` | no | GitHub Enterprise Server, e.g. `https://ghe.example.com/api/v3` |
| `MCP_TRANSPORT` | no | `stdio` (default) or `streamable-http` |
| `MCP_HOST` / `MCP_PORT` | no | Bind address for HTTP mode (default `127.0.0.1:8000`) |

Every tool also takes `owner` and `repo` arguments, so one server can work across many repositories.

## Use it from your own Python code

The server is a library too, so your application can embed it or test against it:

```python
from github_cicd_mcp import GitHubClient, create_server

server = create_server(GitHubClient(token), default_owner="acme", default_repo="shop", read_only=True)
server.run("stdio")
```

## Development

```bash
pytest                                                     # tests use a mocked GitHub API
npx @modelcontextprotocol/inspector uv run github-cicd-mcp # try each tool by hand
```

## Project layout

```
src/github_cicd_mcp/
  server.py      MCP server: tools, prompt, entry point
  github.py      Async GitHub REST client (httpx2)
  formatting.py  Trims API payloads and cleans up logs for the model
tests/
  test_server.py End-to-end tests: real MCP client, mocked GitHub
```

## Triggering workflows

`trigger_workflow` only works on workflows that declare `workflow_dispatch`:

```yaml
on:
  workflow_dispatch:
    inputs:
      environment:
        description: Target environment
        required: true
        default: staging
```

## Security notes

- Keep the token in your MCP client config or environment. Never commit it.
- Use a fine-grained token limited to the repos you need, and read-only mode where nobody needs to change runs.
- The token is never forwarded to GitHub's log-storage redirect, and a test checks this.
- Write tools carry MCP annotations (`destructive_hint` on cancel), so clients can ask for confirmation before running them.
