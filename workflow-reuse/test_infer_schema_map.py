"""Boundary cases for deterministic mapping from the two public catalogues."""

from copy import deepcopy
import unittest

from infer_schema_map import infer_mapping


def catalogue(tables, documentation):
    return {"schema": [{"name": table, "columns": [
        {"name": name, "type": "TEXT", "not_null": True, "primary_key_position": 0}
        for name in columns]} for table, columns in tables], "documentation": documentation}


class InferenceTest(unittest.TestCase):
    def test_column_rename_with_unrelated_occurrence_of_same_english_word(self):
        source = catalogue([("prices", ["units", "code"])], "prices(units,code) uses integer units.")
        target = catalogue([("prices", ["count", "label"])], "prices(count,label) uses integer units.")
        source["expected_rows"] = object()
        target["request"] = object()
        expected = {"tables": {"prices": "prices"}, "columns": {"prices": {"units": "count", "code": "label"}}}
        self.assertEqual(infer_mapping(source, target), expected)

    def test_unique_table_signatures_ignore_table_iteration_order(self):
        source = catalogue([("clients", ["id"]), ("sales", ["sale", "amount"])], "clients(id); sales(sale,amount)")
        target = catalogue([("transactions", ["sale", "amount"]), ("buyers", ["id"])], "buyers(id); transactions(sale,amount)")
        inferred = infer_mapping(source, target)
        self.assertEqual(inferred["tables"], {"clients": "buyers", "sales": "transactions"})

    def test_ambiguous_tables_and_partial_table_renames_decline(self):
        source = catalogue([("a", ["id"]), ("b", ["id"])], "a(id); b(id)")
        for t in (catalogue([("x", ["id"]), ("y", ["id"])], "x(id); y(id)"),
                  catalogue([("a", ["id"]), ("y", ["id"])], "a(id); y(id)")):
            self.assertIsNone(infer_mapping(source, t))

    def test_moved_surviving_name_and_mismatched_metadata_decline(self):
        source = catalogue([("t", ["a", "b"])], "t(a,b)")
        self.assertIsNone(infer_mapping(source, catalogue([("t", ["b", "a"])], "t(b,a)")))
        for field, changed in (("type", "BLOB"), ("not_null", False), ("primary_key_position", 1)):
            target = deepcopy(source)
            target["schema"][0]["columns"][0][field] = changed
            self.assertIsNone(infer_mapping(source, target))

    def test_documents_must_attest_every_renamed_identifier_and_preserve_prose(self):
        source = catalogue([("t", ["x", "y"])], "t(x,y) stores whole amounts.")
        for doc in ("t(a,b) stores fractional amounts.", "t(b,a) stores whole amounts.",
                    "t(a,y) stores whole amounts.", "t(a, b) stores whole amounts."):
            target = catalogue([("t", ["a", "b"])], doc)
            self.assertIsNone(infer_mapping(source, target))

    def test_conflicting_unqualified_names_decline(self):
        source = catalogue([("a", ["x"]), ("b", ["x"])], "a(x); b(x)")
        target = catalogue([("a", ["p"]), ("b", ["q"])], "a(p); b(q)")
        self.assertIsNone(infer_mapping(source, target))
        self.assertIsNone(infer_mapping(target, source))

    def test_identity_and_invalid_input(self):
        source = catalogue([("t", ["x"])], "t(x)")
        self.assertEqual(infer_mapping(source, source), {"tables": {"t": "t"}, "columns": {"t": {"x": "x"}}})
        self.assertIsNone(infer_mapping({}, source))
        self.assertIsNone(infer_mapping(source, catalogue([("t", ["x", "x"])], "t(x,x)")))


if __name__ == "__main__":
    unittest.main()
