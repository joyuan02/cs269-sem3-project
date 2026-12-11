"""Prepare a builder update using only verified development history."""

from __future__ import annotations

import json

from dynamic_sql import _public_observation, _validated_sql
from synthesize_builder import INSTRUCTIONS, RECORD_COUNT, REGRESSION_CODES, _validate_source, parse_source


__all__ = ["build_request", "parse_source"]

UPDATE_INSTRUCTIONS = (
    INSTRUCTIONS + " Extend the supplied incumbent program using the new verified examples. "
    "Preserve its working report logic, including supported variations in public rules. "
    "Use the examples and documentation to support additional table representations. "
    "Infer the representation from the current observation rather than an example index. "
    "Revision record indices address the initial examples followed by the new examples, starting at zero."
)
MAX_PAYLOAD_BYTES = 128 * 1024
UPDATE_REGRESSION_CODES = REGRESSION_CODES | {"coverage_not_increased"}


def _verified_examples(records):
    examples = []
    for record in records:
        if not isinstance(record, dict) or set(record) != {"observation", "sql"}:
            raise ValueError("expected only a public observation and verified SQL")
        observation = _public_observation(record["observation"])
        if not isinstance(observation["documentation"], str) or not isinstance(observation["schema"], list):
            raise ValueError("invalid public documentation or schema")
        columns = observation["output_columns"]
        if not isinstance(columns, list) or any(not isinstance(name, str) for name in columns):
            raise ValueError("invalid public output columns")
        for table in observation["schema"]:
            if not isinstance(table, dict) or set(table) != {"name", "ddl", "columns"}:
                raise ValueError("expected public table metadata")
            if not isinstance(table["name"], str) or not isinstance(table["ddl"], str):
                raise ValueError("invalid table name or DDL")
            if not isinstance(table["columns"], list) or any(
                not isinstance(column, dict)
                or set(column) != {"name", "type", "not_null", "primary_key_position"}
                or not isinstance(column["name"], str)
                or not isinstance(column["type"], str)
                or type(column["not_null"]) is not bool
                or type(column["primary_key_position"]) is not int
                for column in table["columns"]
            ):
                raise ValueError("expected public column metadata")
        _validated_sql(observation, record["sql"])
        examples.append({"observation": observation, "sql": record["sql"]})
    return examples


def _revision(previous_source, failures, record_count):
    if failures == [(None, "invalid_output")] and previous_source is None:
        return {"outcome": "invalid_output"}
    if previous_source is None or not 1 <= len(failures) <= record_count:
        raise ValueError("revision requires a prior candidate and bounded regression feedback")
    outcomes = []
    seen = set()
    for index, outcome in failures:
        if (type(index) is not int or not 0 <= index < record_count or index in seen
                or not isinstance(outcome, str) or outcome not in UPDATE_REGRESSION_CODES):
            raise ValueError("invalid update regression outcome")
        seen.add(index)
        outcomes.append({"record_index": index, "outcome": outcome})
    return {"previous_source": _validate_source(previous_source), "regression_outcomes": outcomes}


def build_request(
    initial_history,
    new_history,
    incumbent_source: str,
    *,
    model: str,
    effort: str,
    max_tokens: int,
    previous_source: str | None = None,
    regression_failures=(),
) -> dict:
    """Build one request for the initial update or its single permitted revision."""
    if not isinstance(model, str) or not model.strip() or not isinstance(effort, str) or not effort.strip():
        raise ValueError("model and effort must be nonempty strings")
    if type(max_tokens) is not int or not 1 <= max_tokens <= 8192:
        raise ValueError("max_tokens must be an integer between 1 and 8192")
    initial = list(initial_history)
    new = list(new_history)
    if len(initial) != RECORD_COUNT or not 1 <= len(new) <= 4:
        raise ValueError("expected four initial records and one to four new verified records")
    payload = {
        "initial_verified_examples": _verified_examples(initial),
        "new_verified_examples": _verified_examples(new),
        "incumbent_source": _validate_source(incumbent_source),
    }
    failures = list(regression_failures)
    if failures or previous_source is not None:
        payload["revision"] = _revision(previous_source, failures, len(initial) + len(new))
    content = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    if len(content.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise ValueError("update request exceeds the byte limit")
    return {
        "model": model,
        "instructions": UPDATE_INSTRUCTIONS,
        "input": [{"role": "user", "content": content}],
        "reasoning": {"effort": effort},
        "max_output_tokens": max_tokens,
        "store": False,
        "stream": False,
        "tools": [],
        "tool_choice": "none",
    }
