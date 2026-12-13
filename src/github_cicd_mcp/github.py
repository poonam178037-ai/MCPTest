"""Small async client for the GitHub Actions REST API."""

from __future__ import annotations

from typing import Any

import httpx2 as httpx
from mcp.server.mcpserver.exceptions import ToolError

DEFAULT_API_URL = "https://api.github.com"


class GitHubError(ToolError):
    """A GitHub API failure. Subclasses ToolError so the model sees the message as a tool error."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


_HINTS = {
    401: " Check that GITHUB_TOKEN is valid.",
    403: " The token may lack the 'Actions' permission, or a rate limit was hit.",
    404: " Check owner, repo and IDs, and that the token can see this repository.",
}


class GitHubClient:
    def __init__(
        self,
        token: str,
        base_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token = token
        self._base_url = (base_url or DEFAULT_API_URL).rstrip("/")
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        # Created lazily so it binds to the event loop that is actually running.
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "github-cicd-mcp",
                },
                # Log downloads answer with a 302 to a signed storage URL. The
                # Authorization header is dropped on that cross-origin hop.
                follow_redirects=True,
                timeout=httpx.Timeout(30.0),
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        text: bool = False,
    ) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        accept = "application/vnd.github.raw" if text else "application/vnd.github+json"
        try:
            res = await self._http().request(
                method, path, params=clean, json=json, headers={"Accept": accept}
            )
        except httpx.HTTPError as exc:
            raise GitHubError(0, f"Could not reach GitHub ({method} {path}): {exc}") from exc

        if res.status_code >= 400:
            detail = res.reason_phrase
            try:
                detail = res.json().get("message", detail)
            except ValueError:
                pass
            raise GitHubError(
                res.status_code,
                f"GitHub API {method} {path} failed ({res.status_code}): {detail}."
                + _HINTS.get(res.status_code, ""),
            )

        if res.status_code == 204 or not res.content:
            return None
        return res.text if text else res.json()

    async def get(self, path: str, **params: Any) -> Any:
        return await self.request("GET", path, params=params)

    async def post(self, path: str, json: Any = None) -> Any:
        return await self.request("POST", path, json=json)

    async def get_text(self, path: str) -> str:
        return await self.request("GET", path, text=True)
