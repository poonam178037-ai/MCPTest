"""MCP server for GitHub Actions CI/CD pipelines."""

from .github import GitHubClient, GitHubError
from .server import create_server, main

__all__ = ["GitHubClient", "GitHubError", "create_server", "main"]
__version__ = "1.0.0"
