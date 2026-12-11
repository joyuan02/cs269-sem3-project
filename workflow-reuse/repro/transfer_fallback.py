"""Run or replay the pilot's two-attempt SQL fallback, without reading credentials.

The caller supplies an already selected same-report history and an inspected
session. Live receipts contain public requests, sanitized model text/metadata,
and actual executed reports. Replay reads those receipts without modifying them,
rebuilds every request, and executes/verifies every saved candidate again.
"""

from copy import deepcopy
import json
from pathlib import Path

from dynamic_sql import build_request, invoke, parse_query
from engine import BudgetExceeded
from isolated_sql import IsolatedSqlError
from run_dynamic_pilot import ATTEMPT_LIMIT, EFFORT, MAX_TOKENS, MODEL, REQUEST_LIMIT


CONFIG = {"model": MODEL, "effort": EFFORT, "max_output_tokens": MAX_TOKENS,
          "max_attempts": ATTEMPT_LIMIT, "request_limit_seconds": REQUEST_LIMIT,
          "automatic_transport_retries": 0}
REPAIR = {"invalid_output": "invalid_output", "sql_execution_failed": "sql_error",
          "verifier_rejected": "verifier_rejected"}


class FallbackAborted(RuntimeError):
    """An API, infrastructure, or deadline failure that must stop the trial."""

    def __init__(self, status, attempts):
        super().__init__(f"SQL fallback stopped: {status}; inspect its saved receipts")
        self.status = status
        self.attempts = attempts


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path, value, key=None):
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    if key and key in text:
        raise ValueError("credential text is excluded from fallback receipts")
    with path.open("x", encoding="utf-8", newline="\n") as output:
        output.write(text)


def _returned(records, replay):
    # call_count counts the historical logical requests in either mode. Only
    # live_call_count counts requests made during this particular invocation.
    return [dict(deepcopy(record), live_call_count=0 if replay else record["call_count"])
            for record in records]


def _evaluate(session, observation, text):
    record = {"execution_status": "not_run"}
    try:
        query = parse_query(observation, text)
    except ValueError:
        return None, dict(record, status="invalid_output"), None
    record["query"] = {"sql": query.sql, "parameters": query.parameters}
    try:
        report = session.execute(query)
        record["execution_status"] = "executed"
        passed = session.verify(report)
    except IsolatedSqlError as error:
        status = "infrastructure_failed" if error.kind == "infrastructure" else "sql_execution_failed"
        return query, dict(record, status=status, execution_status="failed",
                           execution_error=error.kind), None
    except BudgetExceeded:
        return query, dict(record, status="task_deadline_exceeded"), None
    record.update(status="verified" if passed else "verifier_rejected", verified=passed)
    return query, record, {"columns": list(report.columns), "rows": [list(row) for row in report.rows]}


def solve_fallback(session, observation, history, directory, *, key=None, replay=False):
    """Return (verified Query or None, attempts); raise FallbackAborted on fatal failures.

    Live mode requires a new receipt directory and a key supplied by the caller.
    Replay mode reads that same directory and never calls invoke or writes files.
    Every returned attempt has status, call_count, and live_call_count. A failed
    parse, SQL execution, or Boolean verification allows one repair, as in the
    original pilot. Any provider/transport failure stops immediately.
    """
    directory = Path(directory)
    history = list(history)
    if replay:
        if _read(directory / "config.json") != CONFIG:
            raise ValueError("fallback replay configuration differs")
        if _read(directory / "observation.json") != observation:
            raise ValueError("fallback replay public observation differs")
        archived = _read(directory / "summary.json")
        expected = archived["attempts"]
        if not 0 <= len(expected) <= ATTEMPT_LIMIT:
            raise ValueError("fallback receipt has an invalid attempt count")
        if not expected:
            if archived != {"verified": False, "fatal": "task_deadline_exceeded", "attempts": []}:
                raise ValueError("fallback receipt has no requests or valid pre-call deadline")
            raise FallbackAborted("task_deadline_exceeded", [])
    else:
        if not isinstance(key, str) or not key:
            raise ValueError("live fallback requires a caller-supplied key")
        directory.mkdir(parents=True, exist_ok=False)
        _write(directory / "config.json", CONFIG, key)
        _write(directory / "observation.json", observation, key)
        expected = None

    records = []
    repair_reason = previous_sql = None
    verified = None
    fatal = None
    for attempt in range(1, ATTEMPT_LIMIT + 1):
        if replay and attempt > len(expected):
            if archived["fatal"] != "task_deadline_exceeded":
                raise ValueError("fallback receipt ended before its repair request")
            fatal = "task_deadline_exceeded"
            break
        body = build_request(observation, model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS,
                             history=history, repair_reason=repair_reason, previous_sql=previous_sql)
        prefix = directory / f"attempt-{attempt}"
        if replay:
            if _read(prefix.with_suffix(".request.json")) != body:
                raise ValueError("fallback replay request differs from its receipt")
            saved = _read(prefix.with_suffix(".result.json"))
            if saved != expected[attempt - 1] or saved.get("attempt") != attempt or saved.get("call_count") != 1:
                raise ValueError("fallback replay result receipt is inconsistent")
            text = prefix.with_suffix(".response.txt").read_text(encoding="utf-8")
            record = {name: deepcopy(saved[name]) for name in
                      ("attempt", "call_count", "invocation_status", "transport", "metadata", "usage")}
        else:
            try:
                remaining = session._remaining()
            except BudgetExceeded:
                fatal = "task_deadline_exceeded"
                break
            _write(prefix.with_suffix(".request.json"), body, key)
            record = {"attempt": attempt, "call_count": 1}
            try:
                result = invoke(body, key, min(REQUEST_LIMIT, remaining))
            except Exception as error:
                # Never persist an arbitrary exception message or traceback:
                # only invoke's successful return guarantees sanitization.
                record.update(invocation_status="transport_exception", status="transport_exception",
                              transport={"exception_type": type(error).__name__}, metadata={}, usage=None,
                              execution_status="not_run")
                text = ""
            else:
                record.update(invocation_status=result.status, transport=result.transport,
                              metadata=result.metadata, usage=result.usage)
                text = result.text
            if key in text:
                raise ValueError("credential text is excluded from fallback receipts")
            with prefix.with_suffix(".response.txt").open("x", encoding="utf-8", newline="\n") as output:
                output.write(text)

        if record["invocation_status"] == "completed":
            query, evaluated, report = _evaluate(session, observation, text)
            record.update(evaluated)
            if report is not None:
                if replay:
                    if _read(prefix.with_suffix(".report.json")) != report:
                        raise ValueError("fallback replay executed report differs")
                else:
                    _write(prefix.with_suffix(".report.json"), report, key)
            if record["status"] == "verified":
                verified = query
            previous_sql = query.sql if query is not None else None
        else:
            record.update(status=record["invocation_status"], execution_status="not_run")

        records.append(record)
        if replay:
            if record != saved:
                raise ValueError("fallback replay query or verification status differs")
        else:
            _write(prefix.with_suffix(".result.json"), record, key)
        if verified is not None:
            break
        repair_reason = REPAIR.get(record["status"])
        if repair_reason is None:
            fatal = record["status"]
            break

    summary = {"verified": verified is not None, "fatal": fatal, "attempts": records}
    if replay:
        if summary != archived:
            raise ValueError("fallback replay outcome or attempt count differs")
    else:
        _write(directory / "summary.json", summary, key)
    returned = _returned(records, replay)
    if fatal is not None:
        raise FallbackAborted(fatal, returned)
    return verified, returned
