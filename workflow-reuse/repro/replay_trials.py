"""Replay the two archived trials into a fresh directory using the original auditors."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
COMMON_INPUTS = ("config.json", "manifest.json", "summary.json", "source_snapshot")
DECISION_INPUTS = ("controls.json", "draw.json", "forecast.json", "lock.json", "databases", "verifier_inputs")
AUDITORS = {"step8": "audit_version_trial.py", "step9": "audit_decision_check.py"}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def stage_inputs(source, stage, step):
    """Copy only the auditor's inputs. The old audit is deliberately absent."""
    stage.mkdir()
    names = COMMON_INPUTS + (DECISION_INPUTS if step == "step9" else ())
    for name in names:
        item = source / name
        if item.is_dir():
            shutil.copytree(item, stage / name)
        else:
            shutil.copyfile(item, stage / name)
    totals = read_json(stage / "summary.json")["totals"]
    for arm in ("initial", "updated"):
        if (source / arm).exists():
            shutil.copytree(source / arm, stage / arm)
        fallback = stage / arm / "fallback"
        if totals[arm]["api_calls"] == 0:
            # File-only archives omit empty directories for a policy with no calls.
            fallback.mkdir(parents=True, exist_ok=True)
        elif not fallback.is_dir():
            raise FileNotFoundError(f"{step} missing fallback receipts for {arm}: {source / arm}")


def check_sources(stage, step):
    frozen = read_json(stage / "config.json")["sources_sha256"]
    sources = sorted((stage / "source_snapshot").glob("*.py"))
    if {p.name for p in sources} != set(frozen) or AUDITORS[step] not in frozen:
        raise ValueError(f"{step} source snapshot is incomplete")
    for saved in sources:
        if sha256(saved.read_bytes()).hexdigest() != frozen[saved.name]:
            raise ValueError(f"{step} changed source snapshot: {saved.name}")
        if saved.name.startswith("test_"):
            continue  # The historical audit checks these snapshot hashes but never imports the tests.
        live = ROOT / saved.name
        if saved.name == "run_solver_once.py":
            live = ROOT.parent / "skill-reuse" / "scripts" / saved.name
        if sha256(live.read_bytes()).hexdigest() != frozen[saved.name]:
            raise ValueError(f"{step} source differs from recorded execution: {live}")


def compare_to_archive(actual, reference):
    # Sorting keys ignores JSON formatting while retaining field types and array order.
    a, b = (json.dumps(read_json(p), sort_keys=True, allow_nan=False) for p in (actual, reference))
    if a != b or read_json(actual).get("status") != "verified":
        raise ValueError(f"replayed audit differs from verified archive: {reference}")


def replay_trials(step8_run, step9_run, output_dir):
    trials = {"step8": Path(step8_run).resolve(), "step9": Path(step9_run).resolve()}
    output = Path(output_dir).resolve()
    if any(output.is_relative_to(path) for path in trials.values()):
        raise ValueError("replay output must be outside the input trials")
    runs = ROOT / "runs"
    if output.is_relative_to(runs):
        relative = output.relative_to(runs)
        if not relative.parts or (runs / relative.parts[0] / "summary.json").is_file():
            raise ValueError("replay output must be outside historical runs")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise FileExistsError(f"replay requires an empty output directory: {output}")
    allowed = {"path", "systemroot", "systemdrive", "windir", "temp", "tmp",
               "home", "userprofile", "localappdata", "appdata"}
    env = {k: v for k, v in os.environ.items() if k.lower() in allowed}
    with TemporaryDirectory(prefix="workflow-trial-replay-") as working:
        temp = Path(working)
        for step, source in trials.items():
            stage = temp / step
            stage_inputs(source, stage, step)
            check_sources(stage, step)
            subprocess.run([sys.executable, "-B", str(ROOT / AUDITORS[step]), "--run-dir", str(stage)],
                           cwd=ROOT, env=env, check=True)
            compare_to_archive(stage / "audit.json", source / "audit.json")
        output.mkdir(parents=True, exist_ok=True)
        for step in trials:
            with (output / f"{step}-audit.json").open("xb") as target:
                target.write((temp / step / "audit.json").read_bytes())
    return {step: output / f"{step}-audit.json" for step in trials}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--step8-run", required=True, type=Path)
    parser.add_argument("--step9-run", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    replay_trials(args.step8_run, args.step9_run, args.output_dir)


if __name__ == "__main__":
    main()
