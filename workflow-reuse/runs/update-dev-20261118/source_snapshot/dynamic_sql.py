"""Prepare and process one model request for a SQLite report query."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
import json
import math
from pathlib import Path
from time import monotonic
from typing import Any

from engine import Query, validate_parameter_contract


_TRANSPORT_PATH = Path(__file__).resolve().parents[1] / "skill-reuse" / "scripts" / "run_solver_once.py"
_spec = spec_from_file_location("_workflow_openai_transport", _TRANSPORT_PATH)
if _spec is None or _spec.loader is None:
    raise ImportError("The workflow requires the existing Responses transport")
_api = module_from_spec(_spec)
_spec.loader.exec_module(_api)
parse_api_key = _api.parse_api_key
ENDPOINT = _api.ENDPOINT
TRANSPORT_PATH = _TRANSPORT_PATH

INSTRUCTIONS = (
    "Write exactly one read-only SQLite SELECT query for the supplied report request. "
    "CTEs are allowed. The database offers only the documented tables and columns. "
    "Return a JSON object with exactly one string field named sql. Do not add Markdown or commentary. "
    "Use every request parameter as a named :name placeholder and no other placeholders. "
    "The runner binds current parameter values. Use the requested names, order, sorting, and types "
    "for report columns and rows. A prior verified query may be an example. Use the current "
    "request and schema to determine the result."
)
OBSERVATION_FIELDS = {"request", "schema", "documentation", "output_columns"}
REQUEST_FIELDS = {"report_kind", "parameters", "rules", "description"}
REPAIR_FEEDBACK = {
    "invalid_output": "The previous reply did not yield a query with the required output and parameter format.",
    "sql_error": "The previous query failed to execute under the read-only SQLite interface.",
    "verifier_rejected": "The previous query executed but the report was rejected by the verifier.",
}
MAX_SQL_BYTES = 100_000


def _public_observation(observation: dict) -> dict:
    if not isinstance(observation, dict) or set(observation) != OBSERVATION_FIELDS:
        raise ValueError("expected the public task observation")
    request = observation["request"]
    if not isinstance(request, dict) or set(request) != REQUEST_FIELDS:
        raise ValueError("expected the public report request")
    if not isinstance(request["parameters"], dict):
        raise ValueError("expected named public parameters")
    return {field: observation[field] for field in ("request", "schema", "documentation", "output_columns")}


def build_request(
    observation: dict,
    *,
    model: str,
    effort: str,
    max_tokens: int,
    history=(),
    repair_reason: str | None = None,
    previous_sql: str | None = None,
) -> dict:
    """Give the model the current public observation and selected verified query examples."""
    if not isinstance(model, str) or not model.strip() or not isinstance(effort, str) or not effort.strip():
        raise ValueError("model and effort must be nonempty strings")
    if type(max_tokens) is not int or not 1 <= max_tokens <= 8192:
        raise ValueError("max_tokens must be an integer between 1 and 8192")
    current = _public_observation(observation)
    payload = {"observation": current}
    records = list(history)
    if len(records) > 4:
        raise ValueError("at most four verified contexts per report type")
    if records:
        contexts = []
        for record in records:
            if not isinstance(record, dict) or set(record) != {"observation", "sql"}:
                raise ValueError("expected a public observation and SQL for each verified context")
            prior = _public_observation(record["observation"])
            if prior["request"]["report_kind"] != current["request"]["report_kind"]:
                raise ValueError("history must match the current report type")
            sql = _validated_sql(prior, record["sql"]).sql
            contexts.append({"observation": prior, "sql": sql})
        payload["verified_examples"] = contexts
    if repair_reason is not None:
        if repair_reason not in REPAIR_FEEDBACK:
            raise ValueError("unknown repair feedback category")
        repair = {"feedback": REPAIR_FEEDBACK[repair_reason]}
        if previous_sql is not None:
            if not isinstance(previous_sql, str) or len(previous_sql.encode("utf-8")) > MAX_SQL_BYTES:
                raise ValueError("previous SQL must be a bounded string")
            repair["attempted_sql"] = previous_sql
        payload["repair"] = repair
    elif previous_sql is not None:
        raise ValueError("previous SQL requires a repair feedback category")

    return {
        "model": model,
        "instructions": INSTRUCTIONS,
        "input": [{"role": "user", "content": json.dumps(payload, ensure_ascii=False, allow_nan=False)}],
        "reasoning": {"effort": effort},
        "max_output_tokens": max_tokens,
        "store": False,
        "stream": False,
        "tools": [],
        "tool_choice": "none",
    }


def _distinct_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate fields in model output")
    return obj


def _validated_sql(observation: dict, sql: str) -> Query:
    if not isinstance(sql, str) or not sql.strip() or "\0" in sql or len(sql.encode("utf-8")) > MAX_SQL_BYTES:
        raise ValueError("expected a nonempty, bounded SQL string")
    query = Query(sql.strip(), deepcopy(observation["request"]["parameters"]))
    validate_parameter_contract(observation, query)
    return query


def parse_query(observation: dict, text: str) -> Query:
    """Bind a strict JSON reply to the current public parameters. The executor checks SQL."""
    if not isinstance(text, str) or len(text) > MAX_SQL_BYTES * 2:
        raise ValueError("expected a bounded JSON reply")
    try:
        reply = json.loads(text, object_pairs_hook=_distinct_fields)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("expected a JSON object with exactly one sql field") from exc
    if not isinstance(reply, dict) or set(reply) != {"sql"}:
        raise ValueError("expected a JSON object with exactly one sql field")
    return _validated_sql(_public_observation(observation), reply["sql"])


@dataclass(frozen=True)
class Invocation:
    status: str
    text: str
    metadata: dict[str, Any]
    transport: dict[str, Any]

    @property
    def usage(self):
        return self.metadata.get("usage")


def invoke(body: dict, key: str, budget: float, *, transport=None) -> Invocation:
    """Send one request. Preserve usage and elapsed time, and reject any late result."""
    if not math.isfinite(budget) or budget <= 0:
        raise ValueError("request budget must be positive and finite")
    if not key or body.get("store") is not False or body.get("stream") is not False:
        raise ValueError("expected credentials and a non-streaming request with store disabled")
    started = monotonic()
    request_once = transport if transport is not None else _api.request_once
    response, details = request_once(body, key, budget)
    elapsed = monotonic() - started
    transport_metadata = _api.safe_object(details, key)
    transport_metadata["call_elapsed_seconds"] = elapsed
    transport_metadata["requested_timeout_seconds"] = budget
    if response is None:
        status = "deadline_exceeded" if elapsed > budget else "transport_failed"
        return Invocation(status, "", {}, transport_metadata)

    output, refusals = _api.output_text(response)
    metadata = _api.safe_object({
        field: response.get(field)
        for field in ("id", "model", "status", "usage", "incomplete_details", "error", "created_at")
    }, key)
    metadata["refusals"] = _api.safe_object(refusals, key)
    safe_output = _api.redact(output, key)
    if elapsed > budget:
        status = "deadline_exceeded"
    elif response.get("status") != "completed" or refusals or response.get("error") or safe_output != output:
        status = "response_not_usable"
    else:
        status = "completed"
    return Invocation(status, safe_output, metadata, transport_metadata)
