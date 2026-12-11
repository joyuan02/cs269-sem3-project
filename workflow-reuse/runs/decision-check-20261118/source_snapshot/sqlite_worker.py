"""Container entry point for one read-only query on a fixture snapshot.

The runner supplies the checked-in engine source as an argument. Query text,
bindings and the snapshot arrive through stdin. The worker never sees the
oracle or model credentials.
"""
from __future__ import annotations

import base64
import json
import sqlite3
import sys
import tempfile
import types
from pathlib import Path


MAX_REQUEST_BYTES = 24 * 1024 * 1024
MAX_RESULT_BYTES = 1024 * 1024


def run():
    engine = types.ModuleType("engine")
    sys.modules["engine"] = engine
    exec(compile(sys.argv[1], "engine.py", "exec"), engine.__dict__)

    data = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError("worker request is too large")
    request = json.loads(data)
    snapshot = base64.b64decode(request["snapshot"], validate=True)
    with tempfile.TemporaryDirectory() as directory:
        db_path = Path(directory) / "snapshot.sqlite"
        db_path.write_bytes(snapshot)
        db_path.chmod(0o400)
        session = engine.ToolSession(
            types.SimpleNamespace(db_path=db_path),
            budget_seconds=request["sql_timeout_seconds"],
        )
        try:
            report = session.execute(engine.Query(request["sql"], request["parameters"]))
            result = {"kind": "ok", "columns": report.columns, "rows": report.rows}
        except engine.BudgetExceeded:
            result = {"kind": "deadline", "message": "SQL execution exceeded its deadline"}
        except sqlite3.Error as error:
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if code == sqlite3.SQLITE_INTERRUPT:
                result = {"kind": "deadline", "message": "SQL execution exceeded its deadline"}
            elif code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN,
                          sqlite3.SQLITE_NOTADB}:
                result = {"kind": "infrastructure", "message": "worker could not read its snapshot"}
            else:
                result = {"kind": "query", "message": str(error)[:500]}
        except (TypeError, ValueError, OverflowError, UnicodeError) as error:
            result = {"kind": "query", "message": str(error)[:500]}

        metrics = {
            "sql_elapsed_seconds": session.events[-1]["elapsed_seconds"] if session.events else 0,
            "sql_statements": session.sqlite_statements,
            "connections_opened": session.connections_opened,
        }
        try:
            wire = json.dumps(result | metrics, ensure_ascii=True, allow_nan=False).encode("ascii")
        except (TypeError, ValueError):
            wire = b""
        if not wire or len(wire) > MAX_RESULT_BYTES:
            wire = json.dumps({
                "kind": "query", "message": "report exceeds the worker output format or size limit",
                **metrics,
            }).encode("ascii")
        return wire


if __name__ == "__main__":
    sys.stdout.buffer.write(run())
