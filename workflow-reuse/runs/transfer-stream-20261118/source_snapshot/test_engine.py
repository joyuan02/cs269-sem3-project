"""Checks for meaningful measurement, isolation and cache failure modes."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from engine import BudgetExceeded, ExactCodeCache, Query, Report, ToolSession, context_key
from fixtures import build_tasks
from reference_queries import build_reference


class EngineChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.tasks = {t.case_id: t for t in build_tasks(Path(cls.temporary.name))}

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_public_input_excludes_answers_and_experiment_labels(self):
        observation = ToolSession(self.tasks["revenue_dev_seed"]).inspect()
        self.assertEqual(set(observation), {"request", "documentation", "schema", "output_columns"})
        def visit(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    self.assertNotIn(key, {"expected_rows", "oracle_records", "case_id", "family",
                                           "stage", "schema_variant", "contract_variant", "db_path"})
                    visit(item)
            elif isinstance(value, list):
                for item in value:
                    visit(item)
        visit(observation)
        self.assertNotIn(str(self.tasks["revenue_dev_seed"].db_path), json.dumps(observation))

    def test_writes_attach_extensions_and_multiple_statements_denied(self):
        task = self.tasks["revenue_dev_seed"]
        before = hashlib.sha256(task.db_path.read_bytes()).hexdigest()
        commands = [
            "DELETE FROM orders", "UPDATE orders SET gross_cents=0",
            "CREATE TABLE stolen(x)", "ATTACH ':memory:' AS second",
            "SELECT load_extension('missing')", "PRAGMA writable_schema=ON",
            "SELECT 1; SELECT 2",
        ]
        for command in commands:
            with self.subTest(command=command):
                session = ToolSession(task)
                with self.assertRaises(sqlite3.Error):
                    session.execute(Query(command, {}))
                self.assertEqual(session.summary()["primitive_counts"]["execute"], 1)
                self.assertEqual(session.events[0]["status"], "error")
        self.assertEqual(hashlib.sha256(task.db_path.read_bytes()).hexdigest(), before)

    def test_float_money_and_integer_identifiers_do_not_silently_pass(self):
        task = self.tasks["revenue_dev_seed"]
        observation = ToolSession(task).inspect()
        correct = build_reference(observation)
        floating = correct.sql.replace("COALESCE(n.net_cents, 0) AS net_cents",
                                       "CAST(COALESCE(n.net_cents, 0) AS REAL) AS net_cents")
        self.assertNotEqual(floating, correct.sql)
        session = ToolSession(task)
        self.assertFalse(session.verify(session.execute(Query(floating, correct.parameters))))

    def test_verifier_only_accepts_own_executed_reports(self):
        task = self.tasks["revenue_dev_seed"]
        session = ToolSession(task)
        with self.assertRaises(ValueError):
            session.verify(Report(tuple(task.expected_columns), tuple(task.expected_rows)))
        other = ToolSession(task)
        query = build_reference(other.inspect())
        report = other.execute(query)
        with self.assertRaises(ValueError):
            session.verify(report)

    def test_early_failure_has_deadline_capped_solve_time(self):
        session = ToolSession(self.tasks["revenue_dev_seed"], budget_seconds=7)
        report = session.execute(Query("SELECT 'C001' AS customer_id, 0 AS net_cents", {}))
        self.assertFalse(session.verify(report))
        summary = session.summary()
        self.assertIsNone(summary["time_to_witness_seconds"])
        self.assertEqual(summary["capped_solve_seconds"], 7)
        self.assertLess(summary["elapsed_seconds"], 7)

    def test_inner_events_survive_workflow_wrapper(self):
        session = ToolSession(self.tasks["inventory_dev_seed"])
        def run_workflow():
            query = build_reference(session.inspect())
            return session.verify(session.execute(query))
        self.assertTrue(run_workflow())
        summary = session.summary()
        self.assertEqual(summary["primitive_counts"], {"inspect": 1, "execute": 1, "verify": 1})
        self.assertGreaterEqual(summary["sqlite_statements"], 5)
        self.assertEqual(summary["connections_opened"], 2)
        self.assertLessEqual(summary["time_to_witness_seconds"], summary["elapsed_seconds"])

    def test_cache_identity_uses_every_contract_field_but_not_bound_values(self):
        observation = ToolSession(self.tasks["revenue_dev_seed"]).inspect()
        fresh = ToolSession(self.tasks["revenue_dev_fresh"]).inspect()
        self.assertEqual(context_key(observation), context_key(fresh))
        changed = copy.deepcopy(observation)
        changed["request"]["parameters"]["end"] = "2026-10-02T00:00:00"
        self.assertEqual(context_key(observation), context_key(changed))
        changed["request"]["description"] += " Additional explicit business rule."
        self.assertNotEqual(context_key(observation), context_key(changed))
        changed = copy.deepcopy(observation)
        changed["request"]["new_rule"] = "do not ignore unknown contract fields"
        self.assertNotEqual(context_key(observation), context_key(changed))

    def test_sql_execution_obeys_deadline(self):
        session = ToolSession(self.tasks["revenue_dev_seed"], budget_seconds=0.2)
        recursive = """WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n)
                       SELECT SUM(x) AS too_long FROM n"""
        with self.assertRaises((sqlite3.OperationalError, BudgetExceeded)):
            session.execute(Query(recursive, {}))
        self.assertIsNone(session.witness_time)
        self.assertEqual(session.summary()["capped_solve_seconds"], 0.2)

    def test_cache_rejects_inline_values_or_extra_bindings(self):
        observation = ToolSession(self.tasks["revenue_dev_seed"]).inspect()
        query = build_reference(observation)
        cache = ExactCodeCache()
        cache.remember_verified(observation, query)
        invalid = [
            Query(query.sql.replace(":end", "'2026-11-01T00:00:00'"), query.parameters),
            Query(query.sql, {**query.parameters, "other": 1}),
            Query(query.sql.replace(":end", ":other"), query.parameters),
        ]
        for bad in invalid:
            with self.assertRaises(ValueError):
                cache.remember_verified(observation, bad)

    def test_late_verification_cannot_commit_a_witness(self):
        task = self.tasks["revenue_dev_seed"]
        session = ToolSession(task)
        report = session.execute(build_reference(session.inspect()))
        # Isolate the boundary: the comparison returns True after its deadline.
        session.deadline = time.perf_counter() + 0.01
        original_measure = session._measure
        def delayed_measure(operation, action):
            def late_action():
                result = action()
                time.sleep(0.02)
                return result
            return original_measure(operation, late_action)
        session._measure = delayed_measure
        with self.assertRaises(BudgetExceeded):
            session.verify(report)
        self.assertIsNone(session.witness_time)

    def test_schema_contrasts_use_matched_logical_data(self):
        for family in ("revenue", "inventory"):
            base = self.tasks[family + "_new_data"]
            for suffix in ("new_schema", "new_contract", "new_representation"):
                current = self.tasks[family + "_" + suffix]
                self.assertEqual(base.oracle_records, current.oracle_records)
            for suffix in ("new_schema", "new_representation"):
                self.assertEqual(base.expected_rows, self.tasks[family + "_" + suffix].expected_rows)
            self.assertNotEqual(base.expected_rows, self.tasks[family + "_new_contract"].expected_rows)


if __name__ == "__main__":
    unittest.main(verbosity=2)
