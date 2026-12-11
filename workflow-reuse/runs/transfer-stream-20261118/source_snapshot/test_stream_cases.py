"""Check contracted context identity, new records and discriminating rule changes."""
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from engine import ToolSession, context_key
from fixtures import build_tasks
from reference_queries import build_reference
from stream_cases import build_stream_task


class StreamCasesTest(unittest.TestCase):
    def test_reference_rule_contrasts_and_reproducibility(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            old = build_tasks(root / "old")
            for family in ("inventory", "revenue"):
                for layout in ("v1", "v2", "v3"):
                    base, changed = [build_stream_task(root, family, layout, rule, 104)
                                     for rule in ("base", "changed")]
                    self.assertEqual(base.db_path.read_bytes(), changed.db_path.read_bytes())
                    self.assertEqual(base.oracle_records, changed.oracle_records)
                    self.assertNotEqual(base.expected_rows, changed.expected_rows)
                    base_session, changed_session = map(ToolSession, (base, changed))
                    base_sql, changed_sql = [build_reference(s.inspect()) for s in (base_session, changed_session)]
                    self.assertTrue(base_session.verify(base_session.execute(base_sql)))
                    self.assertTrue(changed_session.verify(changed_session.execute(changed_sql)))
                    self.assertFalse(changed_session.verify(changed_session.execute(base_sql)))
                    self.assertFalse(base_session.verify(base_session.execute(changed_sql)))
                    # Some changed combinations had no original pilot fixture. Reconstruct
                    # their public observation from the original rule and original layout.
                    for task in (base, changed):
                        contract = next(t for t in old if t.family == family and
                                        t.contract_variant == task.contract_variant)
                        storage = next(t for t in old if t.family == family and t.schema_variant == layout)
                        expected = ToolSession(replace(storage, request=contract.request)).inspect()
                        self.assertNotEqual(expected["request"]["parameters"], task.request["parameters"])
                        self.assertEqual(context_key(expected), context_key(ToolSession(task).inspect()))

    def test_bindings_keys_and_relationships_change_across_seeds(self):
        with TemporaryDirectory() as folder:
            for family in ("revenue", "inventory"):
                tasks = [build_stream_task(folder, family, "v2", "changed", n) for n in (71, 72, 73)]
                self.assertEqual(len({context_key(ToolSession(t).inspect()) for t in tasks}), 1)
                self.assertEqual(len({t.db_path.read_bytes() for t in tasks}), len(tasks))
                self.assertEqual(len({tuple(t.request["parameters"].values()) for t in tasks}), len(tasks))
                signatures = []
                for task in tasks:
                    records = task.oracle_records
                    if family == "revenue":
                        ids = [r["customer_id"] for r in records["customers"]]
                        related = [r["customer_id"] for r in records["orders"]]
                    else:
                        ids = {p[0] for p in records["pairs"]}
                        related = [(r["sku"], r["warehouse"]) for r in records["snapshots"]]
                    self.assertLess(len({int(ident) for ident in ids}), len(ids))
                    signatures.append(tuple(sorted(Counter(related).values())))
                self.assertGreater(len(set(signatures)), 1)

    def test_one_snapshot_per_path_and_rebuild_is_identical(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for family in ("revenue", "inventory"):
                first = build_stream_task(root, family, "v1", "base", 19)
                with self.assertRaises(FileExistsError):
                    build_stream_task(root, family, "v1", "base", 19)
                copy = build_stream_task(root / "other", family, "v1", "base", 19)
                self.assertEqual(first.db_path.read_bytes(), copy.db_path.read_bytes())
                self.assertEqual(first.expected_rows, copy.expected_rows)
                other_layout = build_stream_task(root, family, "v3", "base", 19)
                self.assertEqual(first.request, other_layout.request)
                self.assertEqual(first.expected_rows, other_layout.expected_rows)
                self.assertEqual(first.oracle_records, other_layout.oracle_records)


if __name__ == "__main__":
    unittest.main()
