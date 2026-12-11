"""Run a single query-builder candidate inside the constrained container."""
from __future__ import annotations

import ast
import builtins
import json
import signal
import sys
import time


MAX_INPUT_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 256 * 1024
BUILTIN_NAMES = (
    "abs", "all", "any", "bool", "dict", "enumerate", "filter", "float",
    "frozenset", "int", "isinstance", "len", "list", "map", "max", "min",
    "next", "range", "reversed", "round", "set", "sorted", "str", "sum",
    "tuple", "type", "zip", "Exception", "KeyError", "NameError",
    "RuntimeError", "TypeError", "ValueError",
)


class CandidateDeadline(BaseException):
    pass


def on_timeout(signum, frame):
    raise CandidateDeadline


def compile_candidate(source):
    tree = ast.parse(source, filename="candidate.py")
    if len(tree.body) != 1 or type(tree.body[0]) is not ast.FunctionDef:
        raise ValueError("expected a single build_query function definition")
    function = tree.body[0]
    arguments = function.args
    if (
        function.name != "build_query"
        or function.decorator_list
        or function.returns is not None
        or function.type_params
        or arguments.posonlyargs
        or len(arguments.args) != 1
        or arguments.args[0].annotation is not None
        or arguments.kwonlyargs
        or arguments.vararg is not None
        or arguments.kwarg is not None
        or arguments.defaults
    ):
        raise ValueError("expected undecorated build_query with one argument")
    if any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in ast.walk(tree)):
        raise ValueError("builder imports are not supported")
    return compile(tree, "candidate.py", "exec")


def evaluate(payload):
    started = time.perf_counter()
    signal.signal(signal.SIGALRM, on_timeout)
    signal.setitimer(signal.ITIMER_REAL, payload["candidate_timeout_seconds"])
    try:
        namespace = {"__builtins__": {name: getattr(builtins, name) for name in BUILTIN_NAMES}}
        exec(compile_candidate(payload["source"]), namespace)
        value = namespace["build_query"](payload["observation"])
        if value is None:
            result = {"kind": "decline"}
        elif type(value) is dict and set(value) == {"sql", "parameters"} and (
            type(value["sql"]) is str and type(value["parameters"]) is dict
        ):
            result = {"kind": "ok", **value}
        else:
            result = {"kind": "candidate", "issue": "invalid_return"}
    except CandidateDeadline:
        result = {"kind": "deadline", "issue": "candidate_time_limit"}
    except (Exception, SystemExit) as error:
        # Report only the exception class, since candidate messages are untrusted.
        result = {"kind": "candidate", "issue": type(error).__name__[:100]}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    result["candidate_elapsed_seconds"] = time.perf_counter() - started
    return result


def main():
    data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError("builder request is too large")
    result = evaluate(json.loads(data))
    elapsed = result["candidate_elapsed_seconds"]
    if result["kind"] == "ok":
        # A large SQL string can be rejected before encoding the full output.
        if len(result["sql"]) > 100_000 or not 0 < len(result["sql"].strip()):
            result = {"kind": "candidate", "issue": "invalid_sql_size", "candidate_elapsed_seconds": elapsed}
    try:
        wire = json.dumps(result, ensure_ascii=True, allow_nan=False).encode("ascii")
    except (ValueError, TypeError, OverflowError, RecursionError):
        wire = b""
    if not wire or len(wire) > MAX_OUTPUT_BYTES:
        wire = json.dumps({
            "kind": "candidate", "issue": "invalid_output_encoding_or_size",
            "candidate_elapsed_seconds": elapsed,
        }).encode("ascii")
    sys.stdout.buffer.write(wire)


if __name__ == "__main__":
    main()
