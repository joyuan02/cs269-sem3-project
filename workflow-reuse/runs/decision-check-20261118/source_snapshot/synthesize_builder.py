"""Build and parse the initial executable-memory synthesis request."""

from __future__ import annotations

import ast
import json

from dynamic_sql import _distinct_fields, _public_observation, _validated_sql


MAX_SOURCE_BYTES = 24_000
RECORD_COUNT = 4
REGRESSION_CODES = {
    "declined",
    "builder_error",
    "invalid_output",
    "invalid_parameters",
    "sql_execution_failed",
    "verifier_rejected",
    "task_deadline_exceeded",
}

INSTRUCTIONS = (
    "Build a reusable query builder from the verified execution examples. "
    "Return one JSON object with exactly one string field named source. "
    "The source must define one top-level function, def build_query(observation), "
    "with no imports, annotations, decorators, default values, or other top-level statements. "
    "Local helper functions and ordinary Python string, list, and dictionary operations are allowed. "
    "At runtime the function receives the current public schema, documentation, request, and output columns. "
    "Return None when the available information does not establish how to construct the requested report. "
    "Otherwise return {'sql': <one read-only SQLite SELECT, optionally with CTEs>, "
    "'parameters': <a copy of the current request's parameters>}. "
    "Use each current request parameter as a named :name placeholder and no other placeholders. "
    "Read parameter values from the current observation. Keep them out of the SQL text. "
    "Implement the current report rules using the observed tables and documented field meanings. "
    "Retain the required output column names, types, and row order. "
    "The function only constructs and returns SQL and bindings. "
    "The runner executes the query and verifies the resulting report separately. "
    "Use the examples to recover reusable query structure. If the current public observation "
    "supports a variation in rules or tables, the function may adapt to it. "
    "Do not infer undocumented field meanings or return example result rows. "
    "On a revision request, address the given regression outcomes while preserving support for the verified examples."
)


def _validate_source(source: str) -> str:
    if not isinstance(source, str) or not source.strip() or "\0" in source:
        raise ValueError("expected nonempty Python source text")
    try:
        if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise ValueError("candidate source exceeds the size limit")
        tree = ast.parse(source, filename="<candidate>")
    except (SyntaxError, UnicodeError, RecursionError) as error:
        raise ValueError("candidate source is not valid Python") from error

    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise ValueError("expected one top-level build_query function")
    function = tree.body[0]
    signature = function.args
    if (
        function.name != "build_query"
        or function.decorator_list
        or function.returns is not None
        or getattr(function, "type_params", ())
        or signature.posonlyargs
        or len(signature.args) != 1
        or signature.args[0].arg != "observation"
        or signature.args[0].annotation is not None
        or signature.kwonlyargs
        or signature.vararg is not None
        or signature.kwarg is not None
        or signature.defaults
    ):
        raise ValueError("expected a plain def build_query(observation) signature")
    if any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in ast.walk(function)):
        raise ValueError("candidate source must be self-contained")
    return source


def parse_source(text: str) -> str:
    """Check the JSON and function shape. Execution requires a separate worker."""
    if not isinstance(text, str) or len(text) > MAX_SOURCE_BYTES * 6 + 100:
        raise ValueError("expected a bounded JSON reply")
    try:
        response = json.loads(text, object_pairs_hook=_distinct_fields)
    except (json.JSONDecodeError, RecursionError) as error:
        raise ValueError("expected a JSON object with exactly one source field") from error
    if not isinstance(response, dict) or set(response) != {"source"}:
        raise ValueError("expected a JSON object with exactly one source field")
    return _validate_source(response["source"])


def build_request(
    history,
    *,
    model: str,
    effort: str,
    max_tokens: int,
    previous_source: str | None = None,
    regression_failures=(),
) -> dict:
    """Use only the four supplied verified observations and their SQL text.

    Revision feedback is a sequence of (zero-based record index, outcome) pairs.
    A formatting retry uses ((None, "invalid_output"),) and no previous source.
    """
    if not isinstance(model, str) or not model.strip() or not isinstance(effort, str) or not effort.strip():
        raise ValueError("model and effort must be nonempty strings")
    if type(max_tokens) is not int or not 1 <= max_tokens <= 8192:
        raise ValueError("max_tokens must be an integer between 1 and 8192")

    records = list(history)
    if len(records) != RECORD_COUNT:
        raise ValueError("initial synthesis requires the four verified development records")
    public_records = []
    for record in records:
        if not isinstance(record, dict) or set(record) != {"observation", "sql"}:
            raise ValueError("expected a public observation and verified SQL")
        observation = _public_observation(record["observation"])
        _validated_sql(observation, record["sql"])
        public_records.append({"observation": observation, "sql": record["sql"]})
    payload = {"verified_examples": public_records}

    failures = list(regression_failures)
    if failures == [(None, "invalid_output")] and previous_source is None:
        payload["revision"] = {"outcome": "invalid_output"}
    elif failures:
        if previous_source is None or len(failures) > RECORD_COUNT:
            raise ValueError("regression feedback requires the previous candidate and at most four failures")
        seen = set()
        feedback = []
        for index, outcome in failures:
            if (
                type(index) is not int or not 0 <= index < RECORD_COUNT
                or index in seen or outcome not in REGRESSION_CODES
            ):
                raise ValueError("invalid seed regression outcome")
            seen.add(index)
            feedback.append({"record_index": index, "outcome": outcome})
        payload["revision"] = {
            "previous_source": _validate_source(previous_source),
            "regression_outcomes": feedback,
        }
    elif previous_source is not None:
        raise ValueError("previous source requires regression feedback")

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
