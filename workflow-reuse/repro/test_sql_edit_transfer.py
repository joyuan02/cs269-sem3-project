"""Synthetic checks for the SQL edit baseline; no model, database or study cases."""

import unittest

from repro.sql_edit_transfer import apply_patch, compile_patch


class SingleInsertionTests(unittest.TestCase):
    base = "SELECT tag FROM source WHERE tier = 'Gold' ORDER BY tag"
    fragment = 'AND "Owner Name" = :Exact'
    changed = base.replace(" ORDER BY", ' AND "Owner Name" = :Exact ORDER BY')

    def test_transfer_to_unseen_query_without_identifier_translation(self):
        patch = compile_patch(self.base, self.changed)
        target = "select bucket from elsewhere where grade = 'Gold' order by bucket"
        self.assertEqual(apply_patch(patch, target), target.replace(" order by", " " + self.fragment + " order by"))

    def test_single_quotes_parameters_and_quoted_identifiers_are_exact(self):
        for left, other in (("'A''b'", "'a''b'"), ('"A""b"', '"a""b"'), ("[Col]", "[col]"),
                            ("`Col`", "`col`"), (":Arg", ":arg"), ("X'AB'", "X'ab'")):
            base = f"SELECT t FROM s WHERE k = {left} ORDER BY k"
            patch = compile_patch(base, base.replace(" ORDER BY", " AND active ORDER BY"))
            self.assertIsNotNone(patch)
            self.assertIsNone(apply_patch(patch, base.replace(left, other)))

    def test_target_and_insert_internal_comments_survive(self):
        source = "SELECT t FROM s WHERE a = 1 ORDER BY t"
        replacement = "AND /* text ' ORDER BY */ owner = :P -- label\n AND ok"
        patch = compile_patch(source, source.replace(" ORDER BY", " " + replacement + " ORDER BY"))
        target = "select t from other where b = 1 -- existing ' ORDER BY\n order /* a */ by t"
        self.assertEqual(apply_patch(patch, target), target.replace(" -- existing", " " + replacement + " -- existing"))
        self.assertIsNone(compile_patch(source, source + " -- comment only"))

    def test_equally_good_target_sites_and_short_anchors_decline(self):
        patch = compile_patch(self.base, self.changed)
        self.assertIsNone(apply_patch(patch, self.base + " UNION ALL " + self.base))
        self.assertIsNone(apply_patch(patch, "SELECT tag FROM t WHERE tier IN ('Gold') ORDER BY tag"))
        self.assertIsNone(apply_patch(patch, "SELECT z FROM fresh"))

    def test_reject_unsupported_edits_and_malformed_lexemes(self):
        before = "SELECT a, b FROM t WHERE x = 1 ORDER BY a"
        for after in (before, before.replace("WHERE x = 1 ", ""), before.replace("x", "y"),
                      before.replace("a, b", "a, c, b").replace(" ORDER BY", " AND ok ORDER BY"),
                      before + " LIMIT 1", before + " /* unfinished", before + " 'unterminated"):
            self.assertIsNone(compile_patch(before, after))
        self.assertIsNone(apply_patch(None, before))
        self.assertIsNone(apply_patch(compile_patch(self.base, self.changed), self.base + " /* unclosed"))


if __name__ == "__main__":
    unittest.main()
