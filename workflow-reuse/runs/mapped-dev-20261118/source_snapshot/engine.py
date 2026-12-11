"""Read-only reporting tools and measurements shared by every future policy.

This module executes SQL, never generated Python. No model calls occur here.
The public projection is explicit: Task's oracle and experiment labels are not
serialized. The verifier returns a Boolean, without the expected report.
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import closing
import copy
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable


@dataclass(frozen=True)
class Query:
    sql: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class Report:
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]


class BudgetExceeded(RuntimeError):
    pass


class ToolSession:
    """One task's tools. Each invocation records its real inclusive duration.

    Dataset creation is excluded. Opening the read-only connection, inspection,
    guard/policy work, SQL, verification and failures are included once a session
    starts. End-to-end duration is measured separately; event sums are not used
    as a substitute. This in-process offline harness is not a Python sandbox.
    """

    def __init__(self, task, budget_seconds: float = 30.0):
        if budget_seconds <= 0:
            raise ValueError("budget_seconds must be positive")
        self._task = task
        self.started = time.perf_counter()
        self.deadline = self.started + budget_seconds
        self.budget_seconds = budget_seconds
        self.events: list[dict[str, Any]] = []
        self._reports: list[Report] = []
        self.sqlite_statements = 0
        self.connections_opened = 0
        self.witness_time: float | None = None

    def _remaining(self):
        remaining = self.deadline - time.perf_counter()
        if remaining <= 0:
            raise BudgetExceeded("task deadline reached")
        return remaining

    def _measure(self, operation: str, action: Callable):
        self._remaining()
        start = time.perf_counter()
        event: dict[str, Any] = {"operation": operation, "status": "error"}
        try:
            result = action()
            ended = time.perf_counter()
            if ended >= self.deadline:
                raise BudgetExceeded("task deadline reached")
            if operation == "verify" and result is True and self.witness_time is None:
                self.witness_time = ended - self.started
            event["status"] = "ok"
            return result
        except Exception as error:
            # No traceback or private expected rows in policy-visible feedback.
            event["error_type"] = type(error).__name__
            raise
        finally:
            event["started_seconds"] = start - self.started
            event["elapsed_seconds"] = time.perf_counter() - start
            self.events.append(event)

    def _connect(self):
        path = Path(self._task.db_path).resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(path, uri=True, timeout=min(1, self._remaining()))
        self.connections_opened += 1
        connection.execute("PRAGMA query_only = ON")
        connection.enable_load_extension(False)
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)
        connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 100_000)
        connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 100)
        connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        connection.set_progress_handler(
            lambda: int(time.perf_counter() >= self.deadline), 1000
        )
        def count_statement(sql):
            self.sqlite_statements += 1
        connection.set_trace_callback(count_statement)
        return connection

    def inspect(self) -> dict[str, Any]:
        def action():
            with closing(self._connect()) as connection:
                tables = []
                for name, ddl in connection.execute(
                    "SELECT name, sql FROM sqlite_schema "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ):
                    quoted = '"' + name.replace('"', '""') + '"'
                    columns = [
                        {"name": r[1], "type": r[2], "not_null": bool(r[3]),
                         "primary_key_position": r[5]}
                        for r in connection.execute("PRAGMA table_info(" + quoted + ")")
                    ]
                    tables.append({"name": name, "ddl": ddl, "columns": columns})
                return {
                    "request": copy.deepcopy(self._task.request),
                    "documentation": self._task.documentation,
                    "schema": tables,
                    "output_columns": list(self._task.expected_columns),
                }
        return self._measure("inspect", action)

    def execute(self, query: Query) -> Report:
        def action():
            if not isinstance(query, Query) or not isinstance(query.sql, str):
                raise TypeError("expected a SQL Query")
            if not isinstance(query.parameters, dict):
                raise TypeError("use named bound parameters")
            allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ,
                       sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
            functions = {"sum", "count", "min", "max", "coalesce", "ifnull",
                         "round", "abs", "row_number", "rank", "dense_rank",
                         "length", "substr", "substring", "lower", "upper", "replace",
                         "total", "typeof", "nullif", "printf", "date",
                         "datetime", "julianday", "strftime", "unixepoch"}

            def authorize(code, first, second, database, origin):
                if code not in allowed:
                    return sqlite3.SQLITE_DENY
                if code == sqlite3.SQLITE_FUNCTION and (second or "").lower() not in functions:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            with closing(self._connect()) as connection:
                connection.set_authorizer(authorize)
                cursor = connection.execute(query.sql, query.parameters)
                if cursor.description is None:
                    raise ValueError("a report must return rows")
                rows = cursor.fetchmany(10001)
                if len(rows) > 10000:
                    raise ValueError("report exceeds the 10000-row pilot limit")
                result = Report(tuple(c[0] for c in cursor.description),
                                tuple(tuple(row) for row in rows))
                self._reports.append(result)
                return result
        return self._measure("execute", action)

    def verify(self, report: Report) -> bool:
        def action():
            if not any(known is report for known in self._reports):
                raise ValueError("verify a report returned by this task's execute tool")
            expected_rows = tuple(tuple(row) for row in self._task.expected_rows)
            # SQLite TEXT identifiers stay text; integer money/quantity stay int.
            # Python equality alone would accept e.g. 1.0 as integer 1.
            passed = (
                report.columns == tuple(self._task.expected_columns)
                and report.rows == expected_rows
                and tuple(tuple(type(v).__name__ for v in r) for r in report.rows)
                == tuple(tuple(type(v).__name__ for v in r) for r in expected_rows)
            )
            return passed
        return self._measure("verify", action)

    def summary(self):
        elapsed = time.perf_counter() - self.started
        return {
            "witness_found": self.witness_time is not None,
            "time_to_witness_seconds": self.witness_time,
            "elapsed_seconds": elapsed,
            "budget_seconds": self.budget_seconds,
            # Failure does not earn a short solve time by stopping early.
            "capped_solve_seconds": min(self.witness_time, self.budget_seconds)
            if self.witness_time is not None else self.budget_seconds,
            "primitive_counts": {
                name: sum(e["operation"] == name for e in self.events)
                for name in ("inspect", "execute", "verify")
            },
            "sqlite_statements": self.sqlite_statements,
            "connections_opened": self.connections_opened,
            "events": copy.deepcopy(self.events),
        }


def context_key(observation: dict[str, Any]) -> str:
    """Exact executable cache: contract/schema match; values remain bindable.

    Parameter names are structural. Dates and other current parameter values
    are not in the key. DDL, docs, report kind and every rule are included.
    No private family/variant label or database path is used.
    """
    request = observation["request"]
    identity = {
        "schema": observation["schema"],
        "documentation": observation["documentation"],
        "output_columns": observation["output_columns"],
        "request_contract": {k: v for k, v in request.items() if k != "parameters"},
        "parameter_names": sorted(request["parameters"]),
    }
    wire = json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(wire.encode("utf-8")).hexdigest()


class ExactCodeCache:
    def __init__(self):
        self._queries: dict[str, str] = {}

    def remember_verified(self, observation, query: Query):
        # The caller must establish a witness before invoking this method.
        validate_parameter_contract(observation, query)
        self._queries[context_key(observation)] = query.sql

    def lookup(self, observation) -> Query | None:
        sql = self._queries.get(context_key(observation))
        return None if sql is None else Query(
            sql, copy.deepcopy(observation["request"]["parameters"])
        )

    def forget(self, observation):
        self._queries.pop(context_key(observation), None)


def validate_parameter_contract(observation, query: Query):
    """Necessary binding checks, not a proof of semantic transfer.

    The pilot accepts :name bindings only. Strip quoted SQL tokens/comments
    before finding bindings, so literal timestamps aren't parsed as placeholders.
    Fresh-value verification is still needed: a query can pass one task and
    overfit in other ways even when these mechanical checks pass.
    """
    current = observation["request"]["parameters"]
    if query.parameters != current:
        raise ValueError("query must bind exactly the current public parameter mapping")
    tokens = re.sub(
        r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|\[[^\]]*\]|--[^\r\n]*|/\*[\s\S]*?\*/",
        " ", query.sql,
    )
    names = set(re.findall(r":([A-Za-z_][A-Za-z0-9_]*)", tokens))
    if names != set(current) or re.search(r"[?@$]", tokens):
        raise ValueError("use every public parameter as a named :parameter binding")
    for value in current.values():
        if isinstance(value, str) and len(value) >= 8 and value in query.sql:
            raise ValueError("public date/string values must be bound, not inlined")
