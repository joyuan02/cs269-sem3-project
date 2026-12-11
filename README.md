# When Does Workflow Compilation Pay Off?

Code and experiment records for the CS 269 (Seminar 3) course project report *When Does Workflow Compilation Pay Off?* by Youyuan Jiang.

The project measures when revising a SQL agent's query builder pays off if the agent already caches verified queries. All tasks use synthetic SQLite databases generated from fixed seeds.

## Contents

| Path | What it holds |
|---|---|
| `workflow-reuse/` | Experiment code, frozen builders, task generators, verifier, and reproduction scripts |
| `workflow-reuse/runs/version-trial-20261118/`, `workflow-reuse/runs/decision-check-20261118/` | Version comparison (24 requests) and the update decision on 12 new requests |
| `workflow-reuse/repro/coverage-plan.json` | Fixed-size replay plan; `--mode contrast` writes `coverage-contrast.json` |
| `workflow-reuse/runs/regime-audit-20261118/` | Cache-hit, model-latency, and parallel regression checks |
| `workflow-reuse/runs/edit-transfer-reference/` | Local-edit development trial (accepted run) |
| `workflow-reuse/runs/edit-transfer-live-attempt-20261119/` | Local-edit development trial (excluded run, kept for audit) |
| `workflow-reuse/repro/heldout-lock.json`, `workflow-reuse/runs/heldout-dispatch-reference/` | Dispatch test: frozen plan and live records |
| `skill-reuse/scripts/run_solver_once.py` | Model-request transport shared with an earlier experiment |

Model requests and replies are archived with each run, so replay needs no API key and makes no new model calls.

## Reproducing

The original host used Windows, CPython 3.12.3, and SQLite 3.45.1. Run the commands from `workflow-reuse/`. On Windows, clone into a short path such as `D:\cs269-repro`, because some record paths are long.

Recompute the timing ledgers from the recorded measurements and model receipts. This needs Python 3.12 or newer and no Docker:

```
python -B reproduce.py --mode ledger
python -B reproduce_step13.py --mode ledger
```

Full replay (`reproduce.py --mode full`, `reproduce_step13.py --mode replay`) also re-executes the builders and SQL in a fixed Linux/amd64 Docker worker image. The image is about 140 MB, above GitHub's file-size limit, so it is not in this repository.

`workflow-reuse/REPRODUCE.md` (in Chinese) describes every mode and its outputs.
