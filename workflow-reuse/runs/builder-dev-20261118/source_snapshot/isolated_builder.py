"""Run generated report builders with public observations as their only input."""
from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import time
from uuid import uuid4

from engine import Query, validate_parameter_contract
from isolated_sql import (
    IMAGE_ID, IsolatedSqlError, _docker_command, _docker_environment, _remove_timed_out_container,
)


WORKER = Path(__file__).with_name("builder_worker.py")
MAX_INPUT_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 256 * 1024
PUBLIC_FIELDS = {"request", "schema", "documentation", "output_columns"}
REQUEST_FIELDS = {"report_kind", "parameters", "rules", "description"}


class IsolatedBuilderError(RuntimeError):
    """Classify a rejected candidate, a deadline, or a worker failure."""

    def __init__(self, kind: str, message: str, *, metrics: dict | None = None):
        super().__init__(message)
        self.kind = kind
        self.metrics = metrics or {}


def _serialize_request(source, observation, candidate_timeout_seconds):
    try:
        source_size = len(source.encode("utf-8")) if isinstance(source, str) else 0
    except UnicodeError as error:
        raise IsolatedBuilderError("candidate", "source must be valid UTF-8") from error
    if not 0 < source_size <= 64 * 1024:
        raise IsolatedBuilderError("candidate", "source must fit within 64 KiB")
    if not isinstance(observation, dict) or set(observation) != PUBLIC_FIELDS:
        raise IsolatedBuilderError("infrastructure", "expected the four public observation fields")
    request = observation["request"]
    if not isinstance(request, dict) or set(request) != REQUEST_FIELDS or (
        not isinstance(request["parameters"], dict)
    ):
        raise IsolatedBuilderError("infrastructure", "expected the public request format")
    try:
        wire = json.dumps({
            "source": source, "observation": observation,
            "candidate_timeout_seconds": candidate_timeout_seconds,
        }, ensure_ascii=True, allow_nan=False).encode("ascii")
    except (TypeError, ValueError, RecursionError) as error:
        raise IsolatedBuilderError("infrastructure", "builder input is not JSON serializable") from error
    if len(wire) > MAX_INPUT_BYTES:
        raise IsolatedBuilderError("infrastructure", "builder input exceeds 256 KiB")
    return wire


def _validated_response(process, observation, elapsed):
    metrics = {"elapsed_seconds": elapsed}
    if process.returncode or len(process.stdout) > MAX_OUTPUT_BYTES:
        raise IsolatedBuilderError(
            "infrastructure", f"builder worker returned no usable result (exit {process.returncode})", metrics=metrics,
        )
    valid_kinds = {"ok", "decline", "candidate", "deadline"}
    try:
        result = json.loads(process.stdout)
        if not isinstance(result, dict) or result.get("kind") not in valid_kinds:
            raise ValueError("invalid worker status")
        kind = result["kind"]
        expected = {"kind", "candidate_elapsed_seconds"}
        if kind == "ok":
            expected |= {"sql", "parameters"}
        elif kind in {"candidate", "deadline"}:
            expected.add("issue")
            if not isinstance(result.get("issue"), str) or len(result["issue"]) > 100:
                raise ValueError("invalid worker error")
        if set(result) != expected:
            raise ValueError("invalid worker fields")
        inner = result["candidate_elapsed_seconds"]
        if type(inner) not in (int, float) or not math.isfinite(inner) or inner < 0:
            raise ValueError("invalid worker timing")
        metrics["candidate_elapsed_seconds"] = inner
    except (TypeError, ValueError, RecursionError) as error:
        raise IsolatedBuilderError("infrastructure", "invalid builder worker response", metrics=metrics) from error
    if kind in {"candidate", "deadline"}:
        raise IsolatedBuilderError(kind, result["issue"], metrics=metrics)
    if kind == "ok":
        sql, parameters = result["sql"], result["parameters"]
        try:
            if not isinstance(sql, str) or not 0 < len(sql.strip().encode("utf-8")) <= 100_000 or "\0" in sql:
                raise ValueError("invalid SQL text")
            current = observation["request"]["parameters"]
            if not isinstance(parameters, dict) or parameters.keys() != current.keys() or any(
                type(parameters[key]) is not type(current[key]) for key in current
            ):
                raise ValueError("parameter names or types do not match the request")
            validate_parameter_contract(observation, Query(sql, parameters))
        except (TypeError, ValueError) as error:
            raise IsolatedBuilderError("candidate", str(error), metrics=metrics) from error
    return {**result, **metrics}


def execute_builder(source: str, observation: dict, *, timeout_seconds: float = 20.0,
                    candidate_timeout_seconds: float = 2.0) -> dict:
    """Return verified shape and timing, leaving actual SQL verification to the caller."""
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("builder timeout must be positive and finite")
    if not math.isfinite(candidate_timeout_seconds) or not 0 < candidate_timeout_seconds <= 2.0:
        raise ValueError("candidate timeout must be up to two seconds")

    started = time.perf_counter()
    wire = _serialize_request(source, observation, candidate_timeout_seconds)
    try:
        docker = _docker_command()
        wrapper = WORKER.read_text(encoding="utf-8")
    except (IsolatedSqlError, OSError) as error:
        raise IsolatedBuilderError("infrastructure", "builder execution environment is unavailable") from error
    env = _docker_environment()
    name = "workflow-builder-" + uuid4().hex
    command = docker + [
        "run", "--rm", "--pull=never", "--name", name,
        "--network", "none", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--pids-limit", "32",
        "--memory", "128m", "--memory-swap", "128m", "--cpus", "1",
        "--user", "65534:65534", "--ulimit", "core=0",
        "--workdir", "/tmp", "--entrypoint", "python", "-i", IMAGE_ID, "-I", "-B", "-c", wrapper,
    ]
    remaining = timeout_seconds - (time.perf_counter() - started)
    if remaining <= 0:
        raise IsolatedBuilderError("infrastructure", "builder worker deadline expired before startup")
    try:
        process = subprocess.run(command, input=wire, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=remaining, env=env, check=False)
    except subprocess.TimeoutExpired as error:
        cleaned = _remove_timed_out_container(docker, name, env)
        message = "builder worker exceeded its outer deadline"
        if not cleaned:
            message += " and container cleanup could not be confirmed"
        raise IsolatedBuilderError("infrastructure", message,
                                   metrics={"elapsed_seconds": time.perf_counter() - started}) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise IsolatedBuilderError("infrastructure", "could not start builder worker") from error
    return _validated_response(process, observation, time.perf_counter() - started)
