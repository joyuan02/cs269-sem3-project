"""Local controls for the schema adapter. Only tests use the fixture author's map."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from engine import Query, ToolSession
from fixtures import build_tasks
from mapped_schema import validate_mapping
from reference_queries import build_reference
from rename_fixtures import COLUMN_RENAMES, TABLE_RENAMES, make_rename_cases


class MappingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        root = Path(cls.temporary.name)
        originals = {task.case_id: task for task in build_tasks(root / "originals")}
        cls.cases = {}
        for kind, task, _ in make_rename_cases(root / "renamed", originals):
            canonical_task = originals[f"{task.family}_schema_and_contract"]
            canonical = ToolSession(canonical_task).inspect()
            current = ToolSession(task).inspect()
            tables = TABLE_RENAMES[task.family] if kind == "table_only" else {}
            fields = COLUMN_RENAMES[task.family] if kind == "column_only" else {}
            mapping = {"tables": {}, "columns": {}}
            for table in canonical["schema"]:
                name = table["name"]
                mapping["tables"][name] = tables.get(name, name)
                mapping["columns"][name] = {col["name"]: fields.get(col["name"], col["name"])
                                             for col in table["columns"]}
            cls.cases[task.case_id] = (canonical, current, mapping, task)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_canonical_queries_match_real_witness_on_all_four_renames(self):
        for case_id, (canonical, current, mapping, task) in self.cases.items():
            with self.subTest(case_id=case_id):
                sql = build_reference(canonical)
                projected = validate_mapping(canonical, current, mapping).adapt(sql)
                self.assertEqual(projected.parameters, sql.parameters)
                session = ToolSession(task)
                self.assertTrue(session.verify(session.execute(projected)))

    def test_reject_extra_missing_duplicate_unsupported_or_incompatible_entries(self):
        canonical, current, mapping, _ = self.cases["revenue_column_only"]
        def broken(change):
            candidate = deepcopy(mapping)
            change(candidate)
            return candidate

        invalid = [None, {}, broken(lambda m: m.update(extra={})),
                   broken(lambda m: m["tables"].pop("sales")),
                   broken(lambda m: m["tables"].update(sales="accounts")),
                   broken(lambda m: m["columns"]["sales"].pop("order_key")),
                   broken(lambda m: m["columns"]["sales"].update(order_key="absent")),
                   broken(lambda m: m["columns"]["accounts"].update(account_key="buyer_label", display_name="buyer_ref"))]
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_mapping(canonical, current, bad)
        changed = deepcopy(current)
        changed["schema"][0]["ddl"] = changed["schema"][0]["ddl"].replace("TEXT", "TEXT COLLATE NOCASE", 1)
        with self.assertRaises(ValueError):
            validate_mapping(canonical, changed, mapping)

    def test_structurally_plausible_semantic_swap_fails_the_real_verifier(self):
        canonical, current, mapping, task = self.cases["revenue_column_only"]
        swapped = deepcopy(mapping)
        fields = swapped["columns"]["sales"]
        fields["payment_state"], fields["placed_at"] = fields["placed_at"], fields["payment_state"]
        query = validate_mapping(canonical, current, swapped).adapt(build_reference(canonical))
        session = ToolSession(task)
        self.assertFalse(session.verify(session.execute(query)))

    def test_sql_bindings_order_literal_alias_comments_and_cte_shadowing(self):
        canonical, current, mapping, task = self.cases["revenue_column_only"]
        adapter = validate_mapping(canonical, current, mapping)
        session = ToolSession(task)
        sql = ("WITH /* keep this */ RECURSIVE \"accounts\"(x) AS "
               "(SELECT 1 UNION ALL SELECT x+1 FROM accounts WHERE x<3), "
               "v AS (SELECT x FROM accounts) SELECT x AS display_name, "
               "'sales; order_key' AS placed_at, :end AS account_key FROM v ORDER BY x DESC; -- tail")
        query = adapter.adapt(Query(sql, {"end": "bound"}))
        report = session.execute(query)
        self.assertEqual(report.columns, ("display_name", "placed_at", "account_key"))
        self.assertEqual(report.rows, tuple((i, "sales; order_key", "bound") for i in (3, 2, 1)))
        simple = adapter.adapt(Query("SELECT * FROM accounts ORDER BY account_key", {}))
        self.assertEqual(session.execute(simple).columns, ("account_key", "display_name"))

    def test_explicit_physical_database_rowid_and_multi_statements_decline(self):
        canonical, current, mapping, _ = self.cases["revenue_column_only"]
        adapter = validate_mapping(canonical, current, mapping)
        for sql in ('SELECT * FROM "main".accounts', 'SELECT [rowid] FROM accounts',
                    'WITH x AS (SELECT 1) DELETE FROM accounts', 'SELECT 1; SELECT 2'):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                adapter.adapt(Query(sql, {}))


if __name__ == "__main__":
    unittest.main()
