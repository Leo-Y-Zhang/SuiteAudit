# SPDX-License-Identifier: Apache-2.0
"""Tests for the project walk and the verdict.

The verdict is the product. These pin the parts of it that an adopter's CI
depends on: that a broken file is reported rather than fatal, that several
paths merge into one verdict, and that no suppression can ever manufacture a
PASS out of a run that checked nothing.
"""
from __future__ import annotations

import builtins
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch as mock_patch

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from suiteaudit.audit import audit, audit_paths, excluded, to_json  # noqa: E402

VACUOUS = "def test_nothing():\n    assert True\n"
HONEST = "def test_real():\n    assert compute() == 4\n"


def write(root: str, name: str, text: str | bytes) -> str:
    path = os.path.join(root, name)
    mode = "wb" if isinstance(text, bytes) else "w"
    kwargs = {} if isinstance(text, bytes) else {"encoding": "utf-8"}
    with open(path, mode, **kwargs) as fh:
        fh.write(text)
    return path


class TestVerdict(unittest.TestCase):
    def test_empty_directory_is_no_data_not_pass(self):
        with tempfile.TemporaryDirectory() as d:
            verdict, _ = audit(d).verdict()
        self.assertEqual(verdict, "NO DATA")

    def test_test_file_with_no_tests_is_no_data(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_empty.py", "def helper():\n    return 1\n")
            verdict, _ = audit(d).verdict()
        self.assertEqual(verdict, "NO DATA")

    def test_honest_suite_passes(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_ok.py", HONEST)
            verdict, _ = audit(d).verdict()
        self.assertEqual(verdict, "PASS")

    def test_vacuous_suite_fails(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_bad.py", VACUOUS)
            verdict, _ = audit(d).verdict()
        self.assertEqual(verdict, "FAIL")

    def test_only_medium_findings_is_warn(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_smoke.py", "def test_smoke():\n    compute()\n")
            verdict, _ = audit(d).verdict()
        self.assertEqual(verdict, "WARN")

    def test_a_dead_assertion_in_a_real_test_is_warn_not_fail(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_mixed.py",
                  "def test_x():\n    assert True\n    assert compute() == 1\n")
            result = audit(d)
        self.assertEqual(result.verdict()[0], "WARN")
        self.assertEqual([f.severity for f in result.findings], ["low"])


class TestRobustness(unittest.TestCase):
    def test_a_non_utf8_file_is_recorded_not_fatal(self):
        """The first release candidate crashed with a traceback on a latin-1
        file and abandoned every other file in the run. Without a coding
        declaration Python would not run this file either."""
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_latin1.py", "# caf\xe9\n".encode("latin-1") + VACUOUS.encode())
            write(d, "test_ok.py", HONEST)
            result = audit(d)
        self.assertEqual(len(result.unparsed), 1)
        self.assertIn("cannot decode", result.unparsed[0][1])
        self.assertEqual(result.n_files, 1)
        self.assertEqual(result.verdict()[0], "WARN")

    def test_a_utf8_byte_order_mark_is_read_like_python_reads_it(self):
        """Editors on Windows save a BOM; Python runs such a file, so it must
        be checked rather than reported as a syntax error."""
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_bom.py", b"\xef\xbb\xbf" + VACUOUS.encode())
            result = audit(d)
        self.assertEqual(result.unparsed, [])
        self.assertEqual((result.n_files, result.n_tests), (1, 1))
        self.assertEqual(result.verdict()[0], "FAIL")

    def test_a_coding_declaration_is_honoured(self):
        """PEP 263: `# -*- coding: latin-1 -*-` makes a latin-1 file valid
        Python. Only an undeclared non-UTF-8 file is unreadable."""
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_declared.py",
                  "# -*- coding: latin-1 -*-\n# caf\xe9\n".encode("latin-1")
                  + VACUOUS.encode())
            result = audit(d)
        self.assertEqual(result.unparsed, [])
        self.assertEqual(result.verdict()[0], "FAIL")

    def test_a_file_python_cannot_decode_is_recorded_not_fatal(self):
        """`# coding: rot13` ended the whole run with a traceback: it is a
        codec Python knows, but not one that yields text. With bare carriage
        returns the declaration was not seen at all, and the file passed."""
        files = {
            "not a text encoding": b"# coding: rot13\n" + HONEST.encode(),
            "compressed": b"#!/x\n# coding: zlib\n" + HONEST.encode(),
            "always an error": b"# coding: undefined\n" + HONEST.encode(),
            "unknown": b"# coding: no-such-encoding\n" + HONEST.encode(),
            "wrong for the bytes": b"# coding: ascii\n# caf\xe9\n" + HONEST.encode(),
            "two bytes a letter": b"# coding: utf-16\n" + HONEST.encode(),
            "carriage returns": b"\r# coding: no-such-encoding\r" + HONEST.encode(),
            "no last line end": b"# coding: punycode\n# \n" + HONEST.encode() + b"-c6c",
        }
        for name, raw in files.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                with self.assertRaises(SyntaxError):
                    compile(raw, name, "exec")
                write(d, "test_odd.py", raw)
                self.assertEqual(audit(d).verdict(),
                                 ("NO DATA", "none of the 1 test file(s) found could be read"))
                write(d, "test_ok.py", HONEST)
                result = audit(d)
                self.assertEqual(len(result.unparsed), 1)
                self.assertIn("test_odd.py", result.unparsed[0][0])
                self.assertEqual((result.n_files, result.n_tests), (1, 1))
                self.assertEqual(result.verdict()[0], "WARN")

    def test_a_test_only_the_declared_encoding_shows_is_found(self):
        """`+AAo-` is a line break in UTF-7, so Python runs a test here where
        an editor shows a comment. Python ends lines at a bare carriage return
        too; the tool did not, missed the declaration, and passed the file."""
        for end in (b"\n", b"\r\n", b"\r"):
            raw = end.join([b"", b"# coding: utf-7", b"# +AAo-def test_hidden(): assert True",
                            b"def test_real(): assert compute()", b""])
            with self.subTest(end), tempfile.TemporaryDirectory() as d:
                names: dict = {}
                exec(compile(raw, "hidden", "exec"), names)
                self.assertIn("test_hidden", names)
                write(d, "test_hidden.py", raw)
                result = audit(d)
                self.assertEqual([f.test for f in result.findings], ["test_hidden"])
                self.assertEqual((result.n_tests, result.unparsed), (2, []))
                self.assertEqual(result.verdict()[0], "FAIL")

    def test_null_bytes_are_recorded_not_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_nul.py", b"def test_x():\n    assert True\x00\n")
            write(d, "test_ok.py", HONEST)
            result = audit(d)
        self.assertEqual(len(result.unparsed), 1)
        self.assertEqual(result.n_files, 1)

    def test_syntax_error_is_recorded_not_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_broken.py", "def test_x(:\n")
            result = audit(d)
        self.assertEqual(len(result.unparsed), 1)
        self.assertIn("syntax error", result.unparsed[0][1])
        self.assertEqual(result.verdict()[0], "NO DATA")

    def test_a_deeply_nested_line_is_recorded_not_fatal(self):
        """Python runs `assert a + a + ...` with a thousand terms, and the tool
        ended with a traceback on it, so no other file was checked either."""
        n = 1000
        lines = {
            "sum": " + ".join(["a"] * n),
            "long sum": " + ".join(["a"] * 20 * n),
            "lists": "[" * n + "]" * n,
            "calls": "f(" * n + ")" * n,
            "comprehensions": "[" * n + "x" + " for x in y]" * n,
            "parentheses": "(1 or " * n + "1" + ")" * n,
            "nots": "not " * n + "a",
            "attributes": "a" + ".b()" * 20 * n,
            "lambdas": "lambda: " * 20 * n + "1",
        }
        for name, line in lines.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                write(d, "test_deep.py", f"def test_x():\n    assert {line}\n")
                alone = audit(d)
                write(d, "test_vacuous.py", VACUOUS)
                beside = audit(d)
                self.assertEqual(len(alone.unparsed), 1)
                self.assertEqual(alone.verdict()[0], "NO DATA")
                self.assertEqual(beside.verdict()[0], "FAIL")

    def test_a_deep_line_hides_only_its_own_test(self):
        """Otherwise one such line would be a way to hide the rest of the file."""
        deep = "def test_deep():\n    assert " + " + ".join(["a"] * 1000) + "\n"
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_x.py", deep + HONEST)
            honest = audit(d)
            write(d, "test_x.py", deep + VACUOUS)
            vacuous = audit(d)
        self.assertEqual((honest.n_files, honest.n_tests), (1, 1))
        self.assertIn("too deep to read: test_deep", honest.unparsed[0][1])
        self.assertEqual(honest.verdict()[0], "WARN")
        self.assertEqual(vacuous.verdict()[0], "FAIL")

    def test_unparsed_files_appear_in_the_json(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_broken.py", "def test_x(:\n")
            data = json.loads(to_json(audit(d)))
        self.assertEqual(len(data["unparsed"]), 1)
        self.assertEqual(data["verdict"], "NO DATA")


class TestSeveralPaths(unittest.TestCase):
    def test_two_directories_merge_into_one_verdict(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            write(a, "test_ok.py", HONEST)
            write(b, "test_bad.py", VACUOUS)
            result = audit_paths([a, b])
        self.assertEqual(result.n_files, 2)
        self.assertEqual(result.n_tests, 2)
        self.assertEqual(result.verdict()[0], "FAIL")
        self.assertEqual(result.roots, [a, b])

    def test_a_single_file_path_is_audited_as_itself(self):
        with tempfile.TemporaryDirectory() as d:
            path = write(d, "test_bad.py", VACUOUS)
            result = audit_paths([path])
        self.assertEqual(result.n_files, 1)
        self.assertEqual(result.findings[0].file, path)

    def test_no_paths_is_no_data(self):
        result = audit_paths([])
        self.assertEqual(result.verdict()[0], "NO DATA")


class TestSuppressionAtTheVerdict(unittest.TestCase):
    def test_suppressed_findings_leave_the_verdict_and_are_counted(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_bad.py",
                  "def test_nothing():  # suiteaudit: ignore[tautology]\n"
                  "    assert True\n")
            result = audit(d)
            data = json.loads(to_json(result))
        self.assertEqual(result.verdict()[0], "PASS")
        self.assertEqual(data["suppressed_count"], 1)
        self.assertEqual(data["suppressed"][0]["rule"], "tautology")
        self.assertEqual(data["findings"], [])

    def test_suppression_cannot_turn_no_data_into_pass(self):
        """A file that is nothing but an ignore comment checked nothing."""
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_none.py", "# suiteaudit: ignore\n")
            result = audit(d)
        self.assertEqual(result.verdict()[0], "NO DATA")
        self.assertEqual(result.suppressed, [])

    def test_a_suppression_for_the_wrong_rule_still_fails(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_bad.py",
                  "def test_nothing():  # suiteaudit: ignore[mock-only]\n"
                  "    assert True\n")
            result = audit(d)
        self.assertEqual(result.verdict()[0], "FAIL")


class TestExclude(unittest.TestCase):
    """`exclude` drops files by a glob on their path relative to the root.
    pytest's own suite carries deliberately empty example tests under
    testing/example_scripts/ as fixtures; an adopter needs a way to leave such
    a directory out without a comment in every file."""

    def test_exclude_pattern_skips_matching_files(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "example_scripts", "sub"))
            write(d, "test_ok.py", HONEST)
            write(os.path.join(d, "example_scripts", "sub"), "test_fixture.py", VACUOUS)
            full = audit(d)
            trimmed = audit(d, exclude=["example_scripts/*"])
        self.assertEqual(full.verdict()[0], "FAIL")
        self.assertEqual(trimmed.verdict()[0], "PASS")
        self.assertEqual((trimmed.n_files, trimmed.n_tests), (1, 1))

    def test_exclude_matches_the_relative_path_with_forward_slashes(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "a", "b"))
            write(os.path.join(d, "a", "b"), "test_deep.py", VACUOUS)
            exact = audit(d, exclude=["a/b/test_deep.py"]).verdict()[0]
            star = audit(d, exclude=["*/test_deep.py"]).verdict()[0]
            other = audit(d, exclude=["other/*"]).verdict()[0]
        self.assertEqual((exact, star, other), ("NO DATA", "NO DATA", "FAIL"))

    def test_exclude_can_name_a_directory_or_a_file(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "fixtures"))
            write(d, "test_ok.py", HONEST)
            write(os.path.join(d, "fixtures"), "test_data.py", VACUOUS)
            by_dir = audit(d, exclude=["fixtures"]).verdict()[0]
            by_file = audit(d, exclude=["test_data.py"]).verdict()[0]
        self.assertEqual((by_dir, by_file), ("PASS", "PASS"))

    def test_excluding_everything_is_no_data_not_pass(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_ok.py", HONEST)
            verdict, _ = audit(d, exclude=["*"]).verdict()
        self.assertEqual(verdict, "NO DATA")

    def test_exclude_applies_across_several_paths(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "one"))
            os.makedirs(os.path.join(d, "two", "skip"))
            write(os.path.join(d, "one"), "test_ok.py", HONEST)
            write(os.path.join(d, "two", "skip"), "test_bad.py", VACUOUS)
            verdict, _ = audit_paths([os.path.join(d, "one"), os.path.join(d, "two")],
                                     exclude=["skip/*"]).verdict()
        self.assertEqual(verdict, "PASS")


class TestOneDirectoryWithSeveralFiles(unittest.TestCase):
    """`audit()`'s own accumulation loop (`result.n_tests += report.n_tests`,
    `result.n_files += 1`) is exercised by no fixture: the only multi-file
    test (`test_two_directories_merge_into_one_verdict`, above) merges two
    SEPARATE one-file directories through `AuditResult.merge`, a different
    method with its own `+=`. A single directory holding two or more test
    files runs this loop's body more than once in every existing test only
    here (audit/mutants/SuiteAudit.md, section 4, item 3)."""

    def test_counts_accumulate_across_every_file_not_just_the_last(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_a.py", "def test_a():\n    assert compute() == 1\n")
            write(d, "test_b.py", "def test_b():\n    assert compute() == 2\n")
            write(d, "test_c.py", "def test_c():\n    assert compute() == 3\n")
            result = audit(d)
        self.assertEqual(result.n_files, 3)
        self.assertEqual(result.n_tests, 3)
        self.assertEqual(result.verdict()[0], "PASS")

    def test_a_vacuous_file_among_honest_ones_still_fails_the_whole_run(self):
        # Guards the same accumulation, but for `findings`/`n_failing_tests`
        # rather than the bare counts: if the loop only kept the last
        # file's contribution, a vacuous file that is not alphabetically
        # last would vanish from the verdict entirely.
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_a_bad.py", VACUOUS)
            write(d, "test_b_ok.py", HONEST)
            result = audit(d)
        self.assertEqual(result.n_files, 2)
        self.assertEqual(result.n_tests, 2)
        self.assertEqual(result.verdict()[0], "FAIL")


class TestOneBadFileDoesNotTruncateTheWholeWalk(unittest.TestCase):
    """A whole family of `continue`-in-a-loop lines in `audit.py` and
    `iter_test_files` exist specifically so that one problem file does not
    silently abandon every file that comes alphabetically after it. None of
    them is exercised by a directory that actually holds a good file AFTER
    a bad one (audit/mutants/SuiteAudit.md, section 4, item 4)."""

    def test_a_syntax_error_does_not_stop_later_files_from_being_audited(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_a_broken.py", "def test_x(:\n")
            write(d, "test_b_ok.py", HONEST)
            result = audit(d)
        self.assertEqual(len(result.unparsed), 1)
        self.assertEqual(result.n_files, 1)
        self.assertEqual(result.n_tests, 1)
        self.assertEqual(result.verdict()[0], "WARN")

    def test_a_null_byte_file_does_not_stop_later_files_from_being_audited(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_a_nul.py", b"def test_x():\n    assert True\x00\n")
            write(d, "test_b_ok.py", HONEST)
            result = audit(d)
        self.assertEqual(len(result.unparsed), 1)
        self.assertEqual(result.n_files, 1)
        self.assertEqual(result.verdict()[0], "WARN")

    def test_an_unreadable_file_does_not_stop_later_files_from_being_audited(self):
        # Simulates the OSError branch (a permission error, in practice)
        # without depending on this environment's actual file permissions.
        real_open = builtins.open

        def flaky_open(path, *a, **kw):
            if os.path.basename(path) == "test_a_unreadable.py":
                raise PermissionError("simulated: permission denied")
            return real_open(path, *a, **kw)

        with tempfile.TemporaryDirectory() as d:
            write(d, "test_a_unreadable.py", VACUOUS)
            write(d, "test_b_ok.py", HONEST)
            with mock_patch("builtins.open", side_effect=flaky_open):
                result = audit(d)
        self.assertEqual(len(result.unparsed), 1)
        self.assertEqual(result.n_files, 1)
        self.assertEqual(result.verdict()[0], "WARN")

    def test_a_non_test_file_does_not_stop_later_files_from_being_found(self):
        # iter_test_files:125 -- the filename filter's own `continue`.
        with tempfile.TemporaryDirectory() as d:
            write(d, "conftest.py", "x = 1\n")
            write(d, "test_ok.py", HONEST)
            result = audit(d)
        self.assertEqual(result.n_files, 1)
        self.assertEqual(result.verdict()[0], "PASS")

    def test_an_excluded_file_does_not_stop_later_files_from_being_found(self):
        # iter_test_files:129 -- the `excluded(...)` check's own `continue`.
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_a_excluded.py", VACUOUS)
            write(d, "test_b_ok.py", HONEST)
            result = audit(d, exclude=["test_a_excluded.py"])
        self.assertEqual(result.n_files, 1)
        self.assertEqual(result.verdict()[0], "PASS")


class TestFailingTestIdentityAcrossClasses(unittest.TestCase):
    """`AuditResult.n_failing_tests` keys on `(file, test)`; two different
    `TestCase` methods that happen to share a bare method name in different
    classes must never collapse into one counted failure
    (audit/mutants/SuiteAudit.md, section 4, item 8)."""

    def test_same_named_methods_in_different_classes_both_count(self):
        src = """
class TestA(unittest.TestCase):
    def test_x(self):
        assert True

class TestB(unittest.TestCase):
    def test_x(self):
        assert True
"""
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_dup.py", src)
            result = audit(d)
        self.assertEqual(result.n_failing_tests, 2)
        self.assertEqual(len(result.high), 2)


class TestAlternateTestFileNaming(unittest.TestCase):
    """`looks_like_tests`'s documented `*_test.py` convention (audit.py:95)
    is satisfied by no fixture -- every one uses `test_*.py`
    (audit/mutants/SuiteAudit.md, section 4, item 11)."""

    def test_a_trailing_test_py_file_is_discovered(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "compute_test.py", HONEST)
            result = audit(d)
        self.assertEqual(result.n_files, 1)
        self.assertEqual(result.verdict()[0], "PASS")


class TestExcludeByAnIntermediateDirectorySegment(unittest.TestCase):
    """`excluded()`'s candidates are prefixes of the relative path built from
    the root down (`excluded()`, audit.py:98-112); a pattern naming the
    OUTERMOST segment of a nested path must still match, exercising the
    multi-segment prefix list beyond the single-directory case the existing
    suite already covers (audit/mutants/SuiteAudit.md, section 4, item 12)."""

    def test_excluding_the_top_segment_of_a_nested_path_matches(self):
        self.assertTrue(excluded("fixtures/sub/test_deep.py", ["fixtures"]))

    def test_excluding_a_segment_that_is_not_a_prefix_does_not_match(self):
        # "sub" alone is never a candidate: candidates are built as
        # ever-longer prefixes starting from the root, never a bare middle
        # segment on its own.
        self.assertFalse(excluded("fixtures/sub/test_deep.py", ["sub"]))

    def test_excluding_the_top_segment_works_end_to_end(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "fixtures", "sub"))
            write(d, "test_ok.py", HONEST)
            write(os.path.join(d, "fixtures", "sub"), "test_deep.py", VACUOUS)
            trimmed = audit(d, exclude=["fixtures"])
        self.assertEqual((trimmed.n_files, trimmed.n_tests), (1, 1))
        self.assertEqual(trimmed.verdict()[0], "PASS")


class TestWhatTheReportShows(unittest.TestCase):
    def test_json_report_keys_are_stable(self):
        """`--json` is for CI scripts; renaming a key breaks them silently."""
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_bad.py", VACUOUS)
            write(d, "test_broken.py", "def test_x(:\n")
            data = json.loads(to_json(audit(d)))
        self.assertEqual(set(data), {
            "verdict", "reason", "files_analysed", "tests_found",
            "tests_with_findings", "score", "unparsed", "findings",
            "suppressed_count", "suppressed"})
        self.assertEqual((data["files_analysed"], data["tests_found"],
                          data["tests_with_findings"], data["score"]), (1, 1, 1, 0.0))
        self.assertEqual(set(data["unparsed"][0]), {"file", "error"})
        self.assertEqual(data["findings"], [{
            "rule": "tautology", "severity": "high", "test": "test_nothing",
            "file": "test_bad.py", "line": 2,
            "detail": data["findings"][0]["detail"], "evidence": "True"}])

    def test_a_finding_in_a_directory_names_the_file_relative_to_it(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "unit"))
            write(os.path.join(d, "unit"), "test_bad.py", VACUOUS)
            result = audit(d)
        self.assertEqual([f.file for f in result.findings],
                         [os.path.join("unit", "test_bad.py")])

    def test_an_unreadable_entry_names_the_file_and_the_error(self):
        # A dangling symlink is listed by the walk and fails to open.
        with tempfile.TemporaryDirectory() as d:
            gone = os.path.join(d, "test_gone.py")
            try:
                os.symlink(os.path.join(d, "missing.py"), gone)
            except OSError:  # Windows without the symlink privilege
                self.skipTest("cannot create a symlink here")
            write(d, "test_ok.py", HONEST)
            result = audit(d)
        self.assertEqual(len(result.unparsed), 1)
        self.assertEqual(result.unparsed[0][0], gone)
        self.assertIn("test_gone.py", result.unparsed[0][1])
        self.assertEqual(result.verdict()[0], "WARN")


class TestSkipAndExcludeArguments(unittest.TestCase):
    def test_a_caller_supplied_skip_set_is_honoured(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "vendored"))
            write(d, "test_ok.py", HONEST)
            write(os.path.join(d, "vendored"), "test_bad.py", VACUOUS)
            one = audit(d, skip={"vendored"}).verdict()[0]
            many = audit_paths([d], skip={"vendored"}).verdict()[0]
        self.assertEqual((one, many), ("PASS", "PASS"))

    def test_excluding_a_file_passed_directly_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            path = write(d, "test_bad.py", VACUOUS)
            result = audit(path, exclude=["test_bad.py"])
        self.assertEqual((result.n_files, result.verdict()[0]), (0, "NO DATA"))

    def test_a_pattern_can_name_a_nested_directory(self):
        self.assertTrue(excluded("pkg/fixtures/sub/test_x.py", ["pkg/fixtures"]))
        self.assertFalse(excluded("pkg/other/test_x.py", ["pkg/fixtures"]))


class TestAVerdictCountsWhatItSays(unittest.TestCase):
    """The verdict line is what a reader quotes, so its numbers and its claim
    have to be true. Each of these printed something false in 0.1.0."""

    def test_one_test_with_two_dead_assertions_is_one_test(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_two.py", "def test_x():\n    assert True\n    assert 1 == 1\n")
            result = audit(d)
        self.assertEqual(len(result.findings), 2)
        self.assertTrue(result.verdict()[1].startswith("1 test(s) cannot fail"),
                        result.verdict()[1])

    def test_the_same_file_name_under_two_paths_is_two_tests(self):
        """Every package can have its own `test_api.py`; the report has to say
        which one it means."""
        smoke = "def test_x():\n    compute()\n"
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            write(a, "test_api.py", smoke)
            write(b, "test_api.py", smoke)
            result = audit_paths([a, b])
        self.assertEqual((result.n_tests, result.n_failing_tests), (2, 2))
        self.assertEqual([f.file for f in result.findings],
                         [os.path.join(a, "test_api.py"), os.path.join(b, "test_api.py")])

    def test_a_suite_with_an_unparsed_file_is_not_a_pass(self):
        """PASS means every test file was checked. One that did not parse was
        not, whatever the others look like."""
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_broken.py", "def test_x(:\n")
            write(d, "test_ok.py", HONEST)
            verdict, reason = audit(d).verdict()
        self.assertEqual(verdict, "WARN")
        self.assertIn("1 file(s) could not be parsed", reason)

    def test_pass_does_not_claim_an_assertion_that_is_not_there(self):
        """A placeholder that only skips carries no finding and no assertion."""
        with tempfile.TemporaryDirectory() as d:
            write(d, "test_later.py", "def test_x():\n    pytest.skip('later')\n")
            verdict, reason = audit(d).verdict()
        self.assertEqual(verdict, "PASS")
        self.assertNotIn("carry an assertion", reason)


class ReadsAndNeverRuns(unittest.TestCase):
    """The tool is pointed at pull requests from strangers. If it ever ran a line
    of one, checking a suite would be the attack."""

    TRAP = '''
def ran(where):
    return __import__("pathlib").Path({folder!r}, where).write_text("ran") == 3
ran("module")
@(lambda f: ran("decorator") and f)
def test_default(x=ran("default")):
    assert ran("assertion")
class TestTrap:
    attribute = ran("class")
    def test_every_kind_of_expression(self):
        assert __import__("pathlib").Path({folder!r}, "import").write_text("ran") == 3
        assert (lambda: ran("lambda"))() is True, ran("message")
        assert [ran("list") for _ in range(1)]
        assert f"{{ran('fstring')}}" == "True"
'''

    def test_nothing_in_an_audited_folder_is_ever_executed(self):
        with tempfile.TemporaryDirectory() as d:
            names = ["conftest.py", "sitecustomize.py", "test_trap.py"]
            for name in names:
                write(d, name, self.TRAP.format(folder=d))
            result = audit(d)
            self.assertEqual((result.n_files, result.n_tests, result.unparsed), (1, 2, []))
            self.assertEqual(sorted(os.listdir(d)), names)


if __name__ == "__main__":
    unittest.main(verbosity=2)
