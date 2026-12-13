"""Trim GitHub's large payloads to what is useful to a model, and clean up logs."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def seconds_between(start: str | None, end: str | None) -> int | None:
    s, e = _parse(start), _parse(end)
    if s is None or e is None:
        return None
    secs = int((e - s).total_seconds())
    return secs if secs >= 0 else None


def fmt_seconds(secs: int | None) -> str | None:
    if secs is None:
        return None
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    return f"{m}m {s}s" if m else f"{s}s"


def duration(start: str | None, end: str | None) -> str | None:
    if not start:
        return None
    if end:
        return fmt_seconds(seconds_between(start, end))
    now = datetime.now(timezone.utc).isoformat()
    text = fmt_seconds(seconds_between(start, now))
    return f"{text} (running)" if text else None


def workflow_summary(w: dict[str, Any]) -> dict[str, Any]:
    return {"id": w["id"], "name": w["name"], "file": w["path"], "state": w["state"], "url": w["html_url"]}


def run_summary(r: dict[str, Any]) -> dict[str, Any]:
    started = r.get("run_started_at") or r.get("created_at")
    actor = (r.get("triggering_actor") or r.get("actor") or {}).get("login")
    return {
        "id": r["id"],
        "workflow": r.get("name"),
        "title": r.get("display_title"),
        "run_number": r.get("run_number"),
        "attempt": r.get("run_attempt"),
        "event": r.get("event"),
        "status": r.get("status"),
        "conclusion": r.get("conclusion"),
        "branch": r.get("head_branch"),
        "sha": (r.get("head_sha") or "")[:7],
        "actor": actor,
        "started_at": started,
        "duration": duration(started, r.get("updated_at") if r.get("status") == "completed" else None),
        "url": r.get("html_url"),
    }


def job_summary(j: dict[str, Any], include_steps: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": j["id"],
        "name": j["name"],
        "status": j.get("status"),
        "conclusion": j.get("conclusion"),
        "runner": j.get("runner_name"),
        "labels": j.get("labels", []),
        "duration": duration(j.get("started_at"), j.get("completed_at")),
        "url": j.get("html_url"),
    }
    if include_steps and j.get("steps"):
        out["steps"] = [
            {"number": s["number"], "name": s["name"], "status": s.get("status"), "conclusion": s.get("conclusion")}
            for s in j["steps"]
        ]
    return out


def _human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def artifact_summary(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": a["id"],
        "name": a["name"],
        "size": _human_bytes(a.get("size_in_bytes", 0)),
        "expired": a.get("expired"),
        "created_at": a.get("created_at"),
        "expires_at": a.get("expires_at"),
    }


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z\s?")
_ERROR = re.compile(
    r"(##\[error\]|\berror\b|\bfailed\b|\bfailure\b|exception|traceback|exit code [1-9]|panic:|\bFAIL\b|✕|✗)",
    re.IGNORECASE,
)


def _clean_lines(raw: str) -> list[str]:
    return [_TIMESTAMP.sub("", line) for line in _ANSI.sub("", raw).splitlines()]


def tail_log(raw: str, tail: int) -> str:
    """Clean a raw job log and keep only its last `tail` lines."""
    lines = _clean_lines(raw)
    while lines and not lines[-1].strip():
        lines.pop()
    header = f"[showing last {tail} of {len(lines)} lines]\n" if len(lines) > tail else ""
    return header + "\n".join(lines[-tail:])


def error_highlights(raw: str, limit: int = 25) -> list[str]:
    """Lines that look like errors, to spot the root cause quickly."""
    out: list[str] = []
    for line in _clean_lines(raw):
        if line.strip() and _ERROR.search(line):
            out.append(line.strip()[:400])
            if len(out) >= limit:
                break
    return out
