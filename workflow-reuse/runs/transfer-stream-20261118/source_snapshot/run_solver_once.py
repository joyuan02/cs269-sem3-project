"""Prepare or execute one development-only, no-skill OpenAI Responses request.

No code is executed on the host. Dry runs do not read credentials. Execution
requires --execute and a fresh output directory; retries are never automatic.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request

ENDPOINT = "https://api.openai.com/v1/responses"
PUBLIC_FIELDS = {
    "task_id", "base_problem_id", "split", "prompt_format",
    "complete_prompt", "entry_point", "libs",
}
DEVELOPMENT_SPLITS = {
    "construction_smoke", "construction_build", "construction_pilot",
    "development", "pilot",
}
INSTRUCTIONS = (
    "You are a Python coding agent. Implement the function specified in the "
    "task. Preserve the required signature and documented behavior. Return "
    "only a complete, self-contained Python module, including all required "
    "imports and the requested function. Do not include Markdown fences, "
    "tests, explanations, or file-system operations unrelated to the task."
)
FENCE = chr(96) * 3


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def load_public_task(path, task_id):
    selected = None
    seen = set()
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or set(row) - PUBLIC_FIELDS:
            raise ValueError(f"Line {number}: input is not an approved public task record")
        current_id = row.get("task_id")
        if not isinstance(current_id, str) or not current_id or current_id in seen:
            raise ValueError(f"Line {number}: missing or duplicate task ID")
        seen.add(current_id)
        if row.get("split") not in DEVELOPMENT_SPLITS:
            raise ValueError("This first-call script accepts development tasks only")
        if row.get("prompt_format") != "complete":
            raise ValueError("This script requires Complete-format public input")
        if not isinstance(row.get("complete_prompt"), str) or not row["complete_prompt"].strip():
            raise ValueError("Public task prompt is missing")
        if not isinstance(row.get("entry_point"), str) or not row["entry_point"].isidentifier():
            raise ValueError("Public task entry point is invalid")
        if current_id == task_id:
            selected = row
    if selected is None:
        raise ValueError("The requested task ID is not in the public input")
    return selected


def build_request(task, model, effort, max_tokens):
    """Construct only the actual API body; authentication is never included."""
    return {
        "model": model,
        "instructions": INSTRUCTIONS,
        "input": [{"role": "user", "content": task["complete_prompt"]}],
        "reasoning": {"effort": effort},
        "max_output_tokens": max_tokens,
        "store": False,
        "stream": False,
        "tools": [],
        "tool_choice": "none",
    }


def parse_api_key(text):
    values = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^(?:export\s+)?OPENAI_API_KEY\s*=\s*(.*)$", line)
        if not match:
            continue
        value = match.group(1).strip()
        if value.startswith(("'", '"')):
            quote = value[0]
            end = value.find(quote, 1)
            if end < 1 or (value[end + 1:].strip() and not value[end + 1:].strip().startswith("#")):
                raise ValueError("Local API key configuration has invalid quoting")
            value = value[1:end]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        values.append(value)
    if len(values) != 1 or not values[0]:
        raise ValueError("Configure exactly one nonempty OPENAI_API_KEY in the local file")
    key = values[0]
    if any(ord(char) < 33 or ord(char) > 126 for char in key):
        raise ValueError("Local API key contains unsupported characters")
    return key


def redact(text, key=""):
    if key:
        text = text.replace(key, "[REDACTED]")
    text = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [REDACTED]", text)
    return re.sub(r"(?i)\bsk-[A-Za-z0-9_.*-]+", "[REDACTED]", text)


def safe_object(value, key):
    if isinstance(value, str):
        return redact(value, key)
    if isinstance(value, list):
        return [safe_object(item, key) for item in value]
    if isinstance(value, dict):
        return {redact(str(k), key): safe_object(v, key) for k, v in value.items()}
    return value


class RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def output_text(response):
    texts, refusals = [], []
    for item in response.get("output", []):
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        if item.get("role") not in (None, "assistant"):
            continue
        for part in item.get("content", []):
            if not isinstance(part, dict):
                continue
            if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
            elif part.get("type") == "refusal" and isinstance(part.get("refusal"), str):
                refusals.append(part["refusal"])
    if not texts and isinstance(response.get("output_text"), str):
        texts.append(response["output_text"])
    return "\n".join(texts), refusals


def extract_code(text, forbidden_secret=""):
    if forbidden_secret and forbidden_secret in text:
        raise ValueError("Credential text in assistant output; candidate was not saved")
    stripped = text.strip()
    if not stripped:
        raise ValueError("The assistant returned no code")
    if FENCE in stripped:
        match = re.fullmatch(FENCE + r"(?:python|py)?[ \t]*\r?\n(.*?)\r?\n" + FENCE, stripped, re.DOTALL)
        if not match or FENCE in match.group(1):
            raise ValueError("Expected raw Python or exactly one Python code fence")
        stripped = match.group(1).strip()
    # Syntax only: no imports, definitions or statements execute here.
    compile(stripped, "<model-candidate>", "exec")
    return stripped + "\n"


def request_once(body, key, timeout):
    wire = json_bytes(body)
    if key in wire.decode("utf-8"):
        raise ValueError("Credential unexpectedly appears in the request body")
    req = urllib.request.Request(
        ENDPOINT, data=wire,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    transport = {"api_request_attempts": 1, "usage": None, "started_at_utc": utc_now()}
    started = time.monotonic()
    opener = urllib.request.build_opener(RejectRedirects())
    try:
        with opener.open(req, timeout=timeout) as connection:
            transport["http_status"] = connection.status
            transport["request_id"] = redact(connection.headers.get("x-request-id", ""), key)
            raw = connection.read()
        response = json.loads(raw)
        if not isinstance(response, dict):
            raise ValueError("The API response is not a JSON object")
        transport["transport_status"] = "response_received"
        return response, transport
    except urllib.error.HTTPError as error:
        transport.update(transport_status="http_error", http_status=error.code)
        transport["request_id"] = redact(error.headers.get("x-request-id", ""), key)
        try:
            parsed = json.loads(error.read(65536))
            details = parsed.get("error", {}) if isinstance(parsed, dict) else {}
            if isinstance(details, dict):
                transport["error"] = {
                    name: safe_object(details.get(name), key)
                    for name in ("type", "code", "param", "message")
                }
            else:
                transport["error"] = {"message": "Non-object API error"}
        except (ValueError, OSError):
            transport["error"] = {"message": "HTTP error body was not usable JSON"}
        return None, transport
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        transport.update(
            transport_status="transport_or_response_error",
            error={"type": type(error).__name__, "message": redact(str(error), key)[:1000]},
        )
        return None, transport
    finally:
        transport["wall_seconds"] = time.monotonic() - started
        transport["finished_at_utc"] = utc_now()


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks-jsonl", required=True, type=Path)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--model", default="gpt-6.1-sol")
    parser.add_argument("--reasoning-effort", choices=["low", "medium", "high", "xhigh", "max"], default="low")
    parser.add_argument("--max-output-tokens", type=int, default=4096)
    parser.add_argument("--env-file", type=Path, default=Path(".env.local"))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--execute", action="store_true", help="Make one API request; omitted means credential-free dry run")
    args = parser.parse_args()
    if args.max_output_tokens < 1 or args.max_output_tokens > 8192 or args.timeout <= 0:
        parser.error("Use 1-8192 output tokens and a positive timeout for this first-call tool")
    return args


def main():
    args = parse_args()
    try:
        task_path = args.tasks_jsonl.resolve(strict=True)
        task = load_public_task(task_path, args.task_id)
        body = build_request(task, args.model, args.reasoning_effort, args.max_output_tokens)
        wire = json_bytes(body)
        output = args.output_dir.resolve()
        if output.exists():
            raise ValueError("Use a fresh output directory; existing runs are never retried or overwritten")
        key = parse_api_key(args.env_file.read_text(encoding="utf-8-sig")) if args.execute else ""
        if key and key in wire.decode("utf-8"):
            raise ValueError("Credential unexpectedly appears in the request body")
        output.mkdir(parents=True, exist_ok=False)
        (output / "request.json").write_bytes(wire)
        manifest = {
            "purpose": "one_development_no_skill_generation",
            "task_id": task["task_id"],
            "base_problem_id": task.get("base_problem_id", task["task_id"]),
            "split": task["split"], "condition": "no_skill", "skill_body_hash": None,
            "endpoint": ENDPOINT, "requested_model": args.model,
            "reasoning_effort": args.reasoning_effort,
            "requested_max_output_tokens": args.max_output_tokens,
            "temperature": "omitted_provider_default", "repetition": 1,
            "request_sha256": digest(wire),
            "public_input_file_sha256": digest(task_path.read_bytes()),
            "public_prompt_sha256": digest(task["complete_prompt"].encode()),
            "runner_sha256": digest(Path(__file__).read_bytes()),
            "created_at_utc": utc_now(), "automatic_retries": 0,
            "api_request_attempts": 0, "status": "prepared_only", "usage": None,
        }
        manifest_path = output / "manifest.json"
        manifest_path.write_bytes(json_bytes(manifest))
        if not args.execute:
            print(json.dumps({"status": "prepared_only", "task_id": task["task_id"], "api_request_attempts": 0}))
            return 0
        manifest.update(status="request_started", api_request_attempts=1, request_started_at_utc=utc_now())
        manifest_path.write_bytes(json_bytes(manifest))
        response, transport = request_once(body, key, args.timeout)
        manifest.update(transport)
        if response is None:
            manifest["status"] = "api_request_failed"
            manifest_path.write_bytes(json_bytes(safe_object(manifest, key)))
            print(json.dumps({
                "status": manifest["status"], "http_status": manifest.get("http_status"),
                "error": manifest.get("error"), "api_request_attempts": 1, "usage": None,
            }, ensure_ascii=False))
            return 1
        text, refusals = output_text(response)
        # Reasoning item content and full raw responses are deliberately omitted.
        metadata = safe_object({
            "id": response.get("id"), "model": response.get("model"),
            "status": response.get("status"), "usage": response.get("usage"),
            "incomplete_details": response.get("incomplete_details"), "error": response.get("error"),
            "refusals": refusals, "created_at": response.get("created_at"),
        }, key)
        (output / "response_metadata.json").write_bytes(json_bytes(metadata))
        (output / "assistant_output.txt").write_text(redact(text, key), encoding="utf-8")
        manifest.update(
            effective_model=response.get("model"), response_id=response.get("id"),
            response_status=response.get("status"), usage=response.get("usage"),
        )
        if response.get("status") != "completed" or refusals or response.get("error"):
            manifest["status"] = "response_not_usable"
            manifest["response_details"] = metadata
        else:
            try:
                code = extract_code(text, key)
                (output / "candidate.py").write_text(code, encoding="utf-8")
                manifest.update(status="code_generated", candidate_sha256=digest(code.encode()))
            except (ValueError, SyntaxError) as error:
                manifest.update(status="code_extraction_or_syntax_failed", error={
                    "type": type(error).__name__, "message": redact(str(error), key)[:1000],
                })
        manifest["finished_at_utc"] = utc_now()
        manifest_path.write_bytes(json_bytes(safe_object(manifest, key)))
        print(json.dumps(safe_object({
            "status": manifest["status"], "task_id": task["task_id"],
            "requested_model": args.model, "effective_model": manifest.get("effective_model"),
            "api_request_attempts": 1, "usage": manifest.get("usage"),
            "candidate_file": str(output / "candidate.py") if manifest["status"] == "code_generated" else None,
        }, key), ensure_ascii=False))
        return 0 if manifest["status"] == "code_generated" else 1
    except Exception as error:
        # No tracebacks or object representations that could contain headers.
        print("run_solver_once preflight failed: " + type(error).__name__, file=sys.stderr)
        print("Check public input, local key configuration and a fresh output directory.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
