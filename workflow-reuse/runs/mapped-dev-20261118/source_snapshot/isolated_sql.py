"""Execute generated SQL in a bounded local container, verify on the host."""
from __future__ import annotations

import base64
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import time
from uuid import uuid4

from engine import Query, Report, ToolSession


IMAGE_ID = "sha256:beb1087c938540d469543218cd47ce157bb49c6f6198fcb3821e675a5cd24b8d"
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_REQUEST_BYTES = 24 * 1024 * 1024
MAX_RESULT_BYTES = 1024 * 1024
HERE = Path(__file__).resolve().parent


class IsolatedSqlError(RuntimeError):
    def __init__(self, kind: str, message: str, *, metrics: dict | None = None):
        super().__init__(message)
        self.kind = kind
        self.metrics = metrics or {}


def _docker_command():
    docker = shutil.which("docker")
    if not docker:
        raise IsolatedSqlError("infrastructure", "Docker CLI is unavailable")
    # An explicit local endpoint avoids sending database bytes to a remote
    # Docker daemon selected by DOCKER_HOST or the caller's active context.
    endpoint = ("npipe:////./pipe/dockerDesktopLinuxEngine" if os.name == "nt"
                else "unix:///var/run/docker.sock")
    return [docker, "--host", endpoint]


def _docker_environment():
    # Keep the platform variables Docker's CLI needs, not model credentials.
    allowed = {"path", "systemroot", "systemdrive", "windir", "temp", "tmp",
               "home", "userprofile", "localappdata", "appdata"}
    return {key: value for key, value in os.environ.items() if key.lower() in allowed}


def preflight_image() -> str:
    """Return the pinned local Linux image ID, or raise an infrastructure error."""
    try:
        process = subprocess.run(
            _docker_command() + ["image", "inspect", "--format={{.Id}} {{.Os}}", IMAGE_ID],
            capture_output=True, timeout=15, env=_docker_environment(), check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise IsolatedSqlError("infrastructure", "could not inspect the local Docker image") from error
    if process.returncode != 0 or process.stdout.decode("ascii", errors="replace").strip() != IMAGE_ID + " linux":
        raise IsolatedSqlError("infrastructure", "pinned Linux image is unavailable from the local Docker daemon")
    return IMAGE_ID


def _read_snapshot(path: Path) -> bytes:
    try:
        with path.open("rb") as file:
            data = file.read(MAX_SNAPSHOT_BYTES + 1)
    except OSError as error:
        raise IsolatedSqlError("infrastructure", "could not read the task snapshot") from error
    if len(data) > MAX_SNAPSHOT_BYTES or not data.startswith(b"SQLite format 3\0"):
        raise IsolatedSqlError("infrastructure", "invalid SQLite snapshot or snapshot exceeds size limit")
    return data


def _remove_timed_out_container(command: list[str], name: str, env: dict[str, str]) -> bool:
    try:
        process = subprocess.run(
            command + ["rm", "--force", name], capture_output=True, timeout=10, env=env, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return process.returncode == 0 or b"No such container" in process.stderr


def execute_isolated(
    db_path: Path, query: str, parameters: dict, *, timeout_seconds: float,
    sql_timeout_seconds: float = 2.0,
) -> dict:
    """Return report and timings, or raise IsolatedSqlError.

    The outer deadline includes Docker startup and transport. The SQL deadline
    starts inside the worker after staging the immutable fixture. An outer
    timeout is a tool infrastructure failure, distinct from a SQL timeout.
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive and finite")
    if not math.isfinite(sql_timeout_seconds) or sql_timeout_seconds <= 0:
        raise ValueError("sql_timeout_seconds must be positive and finite")
    try:
        query_length = len(query.encode("utf-8")) if isinstance(query, str) else 0
    except UnicodeError as error:
        raise IsolatedSqlError("query", "SQL text is not valid UTF-8") from error
    if not 0 < query_length <= 100_000:
        raise IsolatedSqlError("query", "expected SQL text within the 100000-byte limit")
    if not isinstance(parameters, dict):
        raise IsolatedSqlError("query", "expected named bound parameters")

    started = time.perf_counter()
    snapshot = _read_snapshot(Path(db_path))
    try:
        wire = json.dumps({
            "snapshot": base64.b64encode(snapshot).decode("ascii"),
            "sql": query,
            "parameters": parameters,
            "sql_timeout_seconds": sql_timeout_seconds,
        }, ensure_ascii=True, allow_nan=False).encode("ascii")
    except (TypeError, ValueError) as error:
        raise IsolatedSqlError("query", "parameters are not JSON serializable") from error
    if len(wire) > MAX_REQUEST_BYTES:
        raise IsolatedSqlError("query", "worker request exceeds size limit")

    docker = _docker_command()
    env = _docker_environment()
    name = "workflow-sql-" + uuid4().hex
    command = docker + [
        "run", "--rm", "--pull=never", "--name", name,
        "--network", "none", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--pids-limit", "32",
        "--memory", "128m", "--memory-swap", "128m", "--cpus", "1",
        "--user", "65534:65534", "--ulimit", "core=0",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=32m,mode=1777",
        "--workdir", "/tmp", "--entrypoint", "python", "-i", IMAGE_ID,
        "-I", "-B", "-c", (HERE / "sqlite_worker.py").read_text(encoding="utf-8"),
        (HERE / "engine.py").read_text(encoding="utf-8"),
    ]
    remaining = timeout_seconds - (time.perf_counter() - started)
    if remaining <= 0:
        raise IsolatedSqlError("infrastructure", "worker deadline expired during preparation")
    try:
        process = subprocess.run(
            command, input=wire, capture_output=True, timeout=remaining, env=env, check=False,
        )
    except subprocess.TimeoutExpired as error:
        cleaned = _remove_timed_out_container(docker, name, env)
        message = "Docker worker exceeded its outer deadline"
        if not cleaned:
            message += "; container cleanup could not be confirmed"
        raise IsolatedSqlError("infrastructure", message) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise IsolatedSqlError("infrastructure", "could not start the Docker worker") from error
    elapsed = time.perf_counter() - started
    if process.returncode != 0 or len(process.stdout) > MAX_RESULT_BYTES:
        raise IsolatedSqlError(
            "infrastructure", f"Docker worker did not return a report (exit {process.returncode})",
            metrics={"elapsed_seconds": elapsed},
        )
    try:
        result = json.loads(process.stdout)
        if not isinstance(result, dict) or result.get("kind") not in {"ok", "query", "deadline", "infrastructure"}:
            raise ValueError("invalid worker result kind")
        for key in ("sql_statements", "connections_opened"):
            if type(result.get(key)) is not int or result[key] < 0:
                raise ValueError("invalid worker counters")
        duration = result.get("sql_elapsed_seconds")
        if type(duration) not in (float, int) or not math.isfinite(duration) or duration < 0:
            raise ValueError("invalid worker duration")
        if result["kind"] == "ok":
            columns, rows = result.get("columns"), result.get("rows")
            if (not isinstance(columns, list) or not all(isinstance(c, str) for c in columns)
                    or not isinstance(rows, list)
                    or not all(isinstance(row, list) and len(row) == len(columns) for row in rows)):
                raise ValueError("invalid worker report")
        elif not isinstance(result.get("message"), str):
            raise ValueError("invalid worker error")
    except (ValueError, TypeError) as error:
        raise IsolatedSqlError("infrastructure", "invalid Docker worker response") from error

    result["elapsed_seconds"] = elapsed
    if result["kind"] != "ok":
        metrics = {name: result[name] for name in (
            "sql_elapsed_seconds", "sql_statements", "connections_opened", "elapsed_seconds",
        )}
        raise IsolatedSqlError(result["kind"], result["message"], metrics=metrics)
    return result


class IsolatedToolSession(ToolSession):
    """Keep inspection and verification on the host; execute only SQL in Docker."""

    def execute(self, query: Query) -> Report:
        worker_metrics = {}

        def action():
            if not isinstance(query, Query):
                raise TypeError("expected a SQL Query")
            try:
                result = execute_isolated(
                    self._task.db_path, query.sql, query.parameters,
                    timeout_seconds=min(20.0, self._remaining()),
                )
            except IsolatedSqlError as error:
                worker_metrics.update(error.metrics)
                worker_metrics["worker_status"] = error.kind
                raise
            worker_metrics.update({
                key: result[key] for key in ("sql_elapsed_seconds", "sql_statements", "connections_opened",
                                             "elapsed_seconds")
            })
            worker_metrics["worker_status"] = "ok"
            report = Report(tuple(result["columns"]), tuple(tuple(row) for row in result["rows"]))
            self._reports.append(report)
            return report

        prior_events = len(self.events)
        try:
            return self._measure("execute", action)
        finally:
            self.sqlite_statements += worker_metrics.get("sql_statements", 0)
            self.connections_opened += worker_metrics.get("connections_opened", 0)
            if len(self.events) > prior_events and worker_metrics:
                self.events[-1]["worker"] = worker_metrics
