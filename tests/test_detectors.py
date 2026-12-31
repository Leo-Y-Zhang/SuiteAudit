# SPDX-License-Identifier: Apache-2.0
"""Tests for the detectors.

Two halves, and the second matters more. The first checks that a lying test is
caught. The second checks that an honest test is left alone -- because a tool
that flags good tests gets switched off, and a switched-off tool finds nothing.
Every negative case below is a real pattern that a naive implementation of
these rules would flag, and several of them were flagged by the first release
candidate of this tool when it was pointed at popular open-source suites.
"""
from __future__ import annotations

import doctest
import os
import sys
import unittest

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from suiteaudit.detectors import analyse_file, analyse_source  # noqa: E402


def rules(source: str) -> list[str]:
    findings, _ = analyse_source(source, "t.py")
    return sorted(f.rule for f in findings)


def count_tests(source: str) -> int:
    _, n = analyse_source(source, "t.py")
    return n


class TestCollection(unittest.TestCase):
    def test_counts_module_level_and_class_tests(self):
        src = """
def test_a():
    assert compute() == 1

class TestThing:
    def test_b(self):
        assert compute() == 2
    def helper(self):
        pass
"""
        self.assertEqual(count_tests(src), 2)

    def test_non_test_functions_are_ignored(self):
        src = """
def helper():
    pass

def make_fixture():
    return 1
"""
        self.assertEqual(count_tests(src), 0)
        self.assertEqual(rules(src), [])

    def test_a_fixture_named_like_a_test_is_not_a_test(self):
        """`@pytest.fixture def test_client():` is common in Flask and FastAPI
        suites; pytest does not collect it, and a fixture that returns a value
        without asserting is doing its job."""
        for deco in ("@pytest.fixture", "@pytest.fixture(scope='module')",
                     "@fixture", "@pytest_asyncio.fixture"):
            src = deco + "\ndef test_client():\n    return make_app().test_client()\n"
            self.assertEqual(count_tests(src), 0, deco)
            self.assertEqual(rules(src), [], deco)

    def test_a_nested_test_class_is_collected(self):
        """pytest collects `Test*` classes nested in a test class, and
        reports them as `TestOuter::TestInner::test_x`."""
        src = """
from unittest import mock

class TestOuter:
    class TestInner:
        def test_x(self):
            pass

        def test_mocked(self):
            m = mock.Mock()
            m()
            m.assert_called_once()

    def test_y(self):
        assert compute() == 1
"""
        findings, n = analyse_source(src, "t.py")
        self.assertEqual(n, 3)
        self.assertEqual(sorted((f.rule, f.test, f.file) for f in findings),
                         [("empty-test", "TestOuter.TestInner.test_x", "t.py"),
                          ("mock-only", "TestOuter.TestInner.test_mocked", "t.py")])

    def test_a_nested_class_pytest_would_not_collect_is_not_a_test(self):
        # Neither pytest nor unittest collects a nested class without the
        # `Test` prefix, even a TestCase subclass.
        src = """
class TestOuter:
    class Helper:
        def test_x(self):
            pass

    class InnerCase(unittest.TestCase):
        def test_y(self):
            pass

    def test_z(self):
        assert compute() == 1

class TestCaseOuter(unittest.TestCase):
    # pytest does not look for classes inside a TestCase.
    class TestInner:
        def test_w(self):
            pass

    def test_v(self):
        assert compute() == 1
"""
        self.assertEqual(count_tests(src), 2)
        self.assertEqual(rules(src), [])

    def test_a_class_that_opts_out_with_dunder_test_is_not_collected(self):
        # `__test__ = False` is pytest's switch for a helper class whose name
        # starts with Test (`TestClient`, `TestConfig`).
        for outer in ("", "class TestOuter:\n"):
            indent = "    " if outer else ""
            src = outer + "".join(indent + line + "\n" for line in (
                "class TestHelper:", "    __test__ = False",
                "    def test_x(self):", "        pass"))
            self.assertEqual(count_tests(src), 0, src)
            self.assertEqual(rules(src), [], src)

    def test_an_ordinary_false_class_attribute_does_not_opt_out(self):
        src = "class TestFlags:\n    enabled = False\n    def test_x(self):\n        pass\n"
        self.assertEqual(rules(src), ["empty-test"])


class TestEmptyTest(unittest.TestCase):
    def test_pass_only_body_is_caught(self):
        self.assertEqual(rules("def test_x():\n    pass\n"), ["empty-test"])

    def test_docstring_only_body_is_caught(self):
        self.assertEqual(rules('def test_x():\n    """later."""\n'), ["empty-test"])

    def test_empty_test_reports_once_not_also_no_assertion(self):
        """An empty test is already the strongest verdict; restating it as
        'no assertion' would double-count the same problem."""
        self.assertEqual(rules("def test_x():\n    pass\n"), ["empty-test"])


class TestTautology(unittest.TestCase):
    def test_assert_true_literal(self):
        self.assertIn("tautology", rules("def test_x():\n    assert True\n"))

    def test_constant_comparison(self):
        self.assertIn("tautology", rules("def test_x():\n    assert 1 == 1\n"))

    def test_identity_of_a_name_with_itself(self):
        """`x is x` is true by the definition of `is`; no user code runs."""
        src = "def test_x():\n    got = compute()\n    assert got is got\n"
        self.assertIn("tautology", rules(src))

    def test_a_parenthesised_message_makes_the_assertion_a_tuple(self):
        """`assert (got == 4, "msg")` asserts a two-element tuple, which is
        true whatever `got` is. Python itself warns "assertion is always
        true, perhaps remove parentheses?"."""
        src = 'def test_x():\n    got = compute()\n    assert (got == 4, "wrong total")\n'
        findings, _ = analyse_source(src, "t.py")
        self.assertEqual([(f.rule, f.severity, f.line) for f in findings],
                         [("tautology", "high", 3)])

    def test_a_parenthesised_condition_with_a_message_is_fine(self):
        # The same characters, one comma apart: a condition, then a message.
        src = 'def test_x():\n    got = compute()\n    assert (got == 4), "wrong total"\n'
        self.assertEqual(rules(src), [])

    def test_a_tuple_that_may_be_empty_is_not_a_tautology(self):
        # `(*items,)` is empty when `items` is.
        src = "def test_x():\n    assert (*compute(),)\n"
        self.assertEqual(rules(src), [])

    def test_unittest_assert_equal_with_two_constants(self):
        src = ("class T(unittest.TestCase):\n    def test_x(self):\n"
               "        self.assertEqual(2, 2)\n")
        self.assertIn("tautology", rules(src))

    def test_unittest_assert_is_same_name(self):
        src = ("class T(unittest.TestCase):\n    def test_x(self):\n"
               "        got = compute()\n"
               "        self.assertIs(got, got)\n")
        self.assertIn("tautology", rules(src))

    def test_assert_true_on_constant_expression(self):
        src = "def test_x():\n    assert (2 + 2) == 4\n"
        self.assertIn("tautology", rules(src))

    def test_unittest_assert_true_on_a_constant(self):
        src = ("class T(unittest.TestCase):\n    def test_x(self):\n"
               "        self.assertTrue(1)\n")
        self.assertIn("tautology", rules(src))

    def test_only_tautologies_is_high_severity(self):
        """Every assertion is fixed, so the test cannot fail: that is FAIL."""
        src = "def test_x():\n    assert True\n    assert 1 == 1\n"
        findings, _ = analyse_source(src, "t.py")
        self.assertEqual([f.severity for f in findings], ["high", "high"])

    def test_dead_assertion_beside_a_real_one_is_low_severity(self):
        """The test CAN fail, through `compute()`. The `assert True` is dead
        weight, which is worth a note and not a failed gate. The release
        candidate failed a popular suite's gate over `assert e1 is e1` in a
        test that went on to make real assertions."""
        src = ("def test_x():\n    e1 = make()\n"
               "    assert e1 is e1\n    assert compute(e1) == 1\n")
        findings, _ = analyse_source(src, "t.py")
        self.assertEqual([(f.rule, f.severity) for f in findings],
                         [("tautology", "low")])
        self.assertIn("other assertions", findings[0].detail)

    # --- must NOT fire -------------------------------------------------
    def test_real_comparison_is_not_a_tautology(self):
        src = "def test_x():\n    assert compute() == 4\n"
        self.assertNotIn("tautology", rules(src))

    def test_comparing_two_different_calls_is_not_a_tautology(self):
        src = "def test_x():\n    assert compute(1) == compute(2)\n"
        self.assertNotIn("tautology", rules(src))

    def test_expected_constant_against_a_real_value_is_fine(self):
        """The overwhelmingly common honest pattern: real value, constant
        expectation. Flagging this would make the tool useless."""
        src = ("class T(unittest.TestCase):\n    def test_x(self):\n"
               "        self.assertEqual(compute(), 42)\n")
        self.assertNotIn("tautology", rules(src))

    def test_equality_of_a_name_with_itself_is_user_code(self):
        """`x == x` calls `x.__eq__`, which is user code: float NaN is not
        equal to itself, and a project that generates `__eq__` tests exactly
        this reflexivity. The first release candidate flagged 26 such
        assertions in one popular suite."""
        src = "def test_x():\n    got = compute()\n    assert got == got\n"
        self.assertNotIn("tautology", rules(src))

    def test_assert_equal_of_a_name_with_itself_is_user_code(self):
        src = ("class T(unittest.TestCase):\n    def test_x(self):\n"
               "        got = compute()\n"
               "        self.assertEqual(got, got)\n")
        self.assertNotIn("tautology", rules(src))

    def test_equal_constructor_calls_test_the_eq_method(self):
        """`C(1) == C(1)` builds two objects and asks the class whether they
        are equal. That is the class's behaviour under test, not a tautology."""
        src = "def test_x():\n    assert C(1) == C(1)\n"
        self.assertNotIn("tautology", rules(src))

    def test_equal_hash_calls_test_the_hash_method(self):
        src = "def test_x():\n    assert hash(C(1)) == hash(C(1))\n"
        self.assertNotIn("tautology", rules(src))

    def test_equal_list_of_iterator_tests_iteration(self):
        src = "def test_x():\n    assert list(keys) == list(keys)\n"
        self.assertNotIn("tautology", rules(src))

    def test_loop_variable_compared_to_itself_is_user_code(self):
        src = ("def test_x():\n    for i in items:\n"
               "        assert i == i\n")
        self.assertNotIn("tautology", rules(src))

    def test_identity_of_two_calls_is_not_fixed(self):
        """`f(1) is f(1)` may well be two objects; whether it is one is
        exactly what a caching test checks."""
        src = "def test_x():\n    assert f(1) is f(1)\n"
        self.assertNotIn("tautology", rules(src))

    def test_identity_of_an_attribute_with_itself_may_run_a_property(self):
        src = "def test_x():\n    assert obj.value is obj.value\n"
        self.assertNotIn("tautology", rules(src))

    def test_identity_of_a_subscript_with_itself_runs_getitem(self):
        src = "def test_x():\n    assert xs[0] is xs[0]\n"
        self.assertNotIn("tautology", rules(src))


class TestMockOnly(unittest.TestCase):
    def test_asserting_only_that_a_mock_was_called(self):
        src = """
def test_x():
    client = MagicMock()
    client.send("hi")
    client.send.assert_called_once_with("hi")
"""
        self.assertIn("mock-only", rules(src))

    def test_asserting_on_a_mocks_return_value_it_configured(self):
        src = """
def test_x():
    svc = Mock()
    svc.total.return_value = 7
    assert svc.total() == 7
"""
        self.assertIn("mock-only", rules(src))

    def test_builtins_do_not_count_as_production_code(self):
        src = """
def test_x():
    svc = Mock()
    svc.items.return_value = [1, 2]
    assert len(svc.items()) == 2
"""
        self.assertIn("mock-only", rules(src))

    def test_decorators_are_not_production_code(self):
        """`@pytest.mark.parametrize` is a call, but not one that runs the
        system under test; the body is still nothing but a mock."""
        src = """
@pytest.mark.parametrize("n", [1, 2])
def test_x(n):
    svc = Mock()
    svc.run(n)
    svc.run.assert_called_once_with(n)
"""
        self.assertIn("mock-only", rules(src))

    # --- must NOT fire -------------------------------------------------
    def test_mock_used_as_a_dependency_with_a_real_assertion(self):
        """The correct use of a mock: inject it, then assert on what the
        system under test produced. This must never be flagged."""
        src = """
def test_x():
    clock = Mock()
    clock.now.return_value = 0
    result = schedule(clock)
    assert result.due_at == 0
"""
        self.assertNotIn("mock-only", rules(src))

    def test_mixed_assertions_are_not_flagged(self):
        src = """
def test_x():
    client = MagicMock()
    out = handler(client)
    client.send.assert_called_once()
    assert out.status == 200
"""
        self.assertNotIn("mock-only", rules(src))

    def test_contract_test_that_calls_the_system_is_not_flagged(self):
        """The system under test IS called, with the mock injected; asserting
        that the collaborator was then used is a contract test. The first
        release candidate flagged this shape in a popular HTTP library because
        it only looked at the assertions, never at what else the body ran."""
        src = """
def test_x():
    sender = Mock()
    notify(sender, "hi")
    sender.send.assert_called_once_with("hi")
"""
        self.assertNotIn("mock-only", rules(src))

    def test_patched_collaborator_with_the_system_called_inside(self):
        src = """
def test_x():
    with patch("app.utils.proxy_bypass") as bypass:
        should_bypass_proxies("http://example.test", no_proxy=None)
    bypass.assert_called_once_with("example.test")
"""
        self.assertNotIn("mock-only", rules(src))

    def test_a_helper_on_self_may_run_production_code(self):
        """`self.run_pipeline()` is not an assertion helper, so production
        code may have run; the rule says nothing."""
        src = """
class T(unittest.TestCase):
    def test_x(self):
        sink = Mock()
        self.run_pipeline(sink)
        sink.write.assert_called()
"""
        self.assertNotIn("mock-only", rules(src))

    def test_no_mocks_means_no_finding(self):
        src = "def test_x():\n    assert compute() == 1\n"
        self.assertNotIn("mock-only", rules(src))

    def test_a_variable_that_merely_looks_like_a_mock_is_not_one(self):
        """Matching on the constructor, not the name: `mock_total` holding a
        real integer is not a test double."""
        src = """
def test_x():
    mock_total = 5
    assert compute() == mock_total
"""
        self.assertNotIn("mock-only", rules(src))


class TestNoAssertion(unittest.TestCase):
    def test_body_that_only_calls_the_system(self):
        src = "def test_x():\n    compute(1)\n    compute(2)\n"
        self.assertIn("no-assertion", rules(src))

    # --- must NOT fire -------------------------------------------------
    def test_pytest_raises_counts_as_an_assertion(self):
        src = """
def test_x():
    with pytest.raises(ValueError):
        compute(-1)
"""
        self.assertNotIn("no-assertion", rules(src))

    def test_unittest_assert_raises_counts(self):
        src = """
class T(unittest.TestCase):
    def test_x(self):
        with self.assertRaises(ValueError):
            compute(-1)
"""
        self.assertNotIn("no-assertion", rules(src))

    def test_mock_call_assertion_counts_as_an_assertion(self):
        """It is a weak assertion, and mock-only will say so separately, but
        it is not *absent*. Reporting both would be double-counting."""
        src = """
def test_x():
    client = MagicMock()
    handler(client)
    client.send.assert_called_once()
"""
        self.assertNotIn("no-assertion", rules(src))

    def test_a_body_that_only_skips_is_not_a_missing_assertion(self):
        """`suiteaudit explain empty-test` advises marking a placeholder
        skipped so that it reports as skipped; a runner reports these as
        skipped or xfailed, never as passed."""
        for body in ('pytest.skip("not yet")', 'self.skipTest("not yet")',
                     'pytest.xfail("known bug")', 'raise unittest.SkipTest("x")',
                     'raise SkipTest'):
            src = f"def test_x(self):\n    \"\"\"Doc.\"\"\"\n    {body}\n"
            self.assertEqual(rules(src), [], body)

    def test_code_that_runs_before_a_skip_is_still_reported(self):
        # Only a body that does nothing but skip is exempt.
        for first in ("compute()", "result = compute()"):
            src = f'def test_x():\n    {first}\n    pytest.skip("later")\n'
            self.assertEqual(rules(src), ["no-assertion"], first)

    def test_raising_something_other_than_skip_is_not_a_skip(self):
        src = "def test_x():\n    raise NotImplementedError\n"
        self.assertEqual(rules(src), ["no-assertion"])

    def test_a_production_method_called_skip_is_not_a_skip(self):
        src = "def test_x():\n    stream.skip(4)\n"
        self.assertEqual(rules(src), ["no-assertion"])


class TestSeverity(unittest.TestCase):
    def test_empty_and_tautology_are_high(self):
        findings, _ = analyse_source("def test_x():\n    assert True\n", "t.py")
        self.assertTrue(all(f.severity == "high" for f in findings))

    def test_no_assertion_is_medium_because_it_still_catches_crashes(self):
        findings, _ = analyse_source("def test_x():\n    compute()\n", "t.py")
        self.assertEqual([f.severity for f in findings], ["medium"])


class TestRobustness(unittest.TestCase):
    def test_async_tests_are_analysed(self):
        src = "async def test_x():\n    pass\n"
        self.assertEqual(rules(src), ["empty-test"])

    def test_syntax_error_raises_rather_than_silently_passing(self):
        """A file the tool cannot parse must not be reported as clean."""
        with self.assertRaises(SyntaxError):
            analyse_source("def test_x(:\n", "t.py")

    def test_empty_file_is_clean_and_counts_no_tests(self):
        findings, n = analyse_source("", "t.py")
        self.assertEqual((findings, n), ([], 0))


class TestAssertionsFromOtherLibraries(unittest.TestCase):
    """Regression guard for the first false positives this tool ever produced.

    The initial version knew only unittest's assertion names, so numpy's entire
    `assert_*` family read as "no assertion at all" and three numeric codebases
    were reported as untested. Any callable named assert-something counts.
    """

    def test_numpy_assert_allclose_counts(self):
        src = """
def test_x():
    got = rotate(a, b, 360)
    np.testing.assert_allclose(got, expected, atol=1e-9)
"""
        self.assertNotIn("no-assertion", rules(src))

    def test_numpy_assert_array_equal_counts(self):
        src = """
def test_x():
    np.testing.assert_array_equal(compute(), expected)
"""
        self.assertNotIn("no-assertion", rules(src))

    def test_pandas_assert_frame_equal_counts(self):
        src = """
def test_x():
    pd.testing.assert_frame_equal(build(), expected)
"""
        self.assertNotIn("no-assertion", rules(src))

    def test_a_bare_call_is_still_flagged(self):
        """Widening must not swallow the rule: a call that is not an assertion
        still leaves the test with nothing to fail on."""
        src = "def test_x():\n    compute(1)\n"
        self.assertIn("no-assertion", rules(src))


class TestSuppression(unittest.TestCase):
    """`# suiteaudit: ignore[rule]` sets a finding aside; it never deletes it."""

    def test_ignore_on_the_def_line_suppresses_that_rule(self):
        src = "def test_x():  # suiteaudit: ignore[tautology]\n    assert True\n"
        report = analyse_file(src, "t.py")
        self.assertEqual([f.rule for f in report.findings], [])
        self.assertEqual([f.rule for f in report.suppressed], ["tautology"])
        self.assertEqual(report.n_tests, 1)

    def test_ignore_on_the_flagged_line_suppresses_that_rule(self):
        src = "def test_x():\n    assert True  # suiteaudit: ignore[tautology]\n"
        report = analyse_file(src, "t.py")
        self.assertEqual([f.rule for f in report.findings], [])
        self.assertEqual([f.rule for f in report.suppressed], ["tautology"])

    def test_bare_ignore_suppresses_every_rule(self):
        src = "def test_x():  # suiteaudit: ignore\n    compute()\n"
        report = analyse_file(src, "t.py")
        self.assertEqual(report.findings, [])
        self.assertEqual([f.rule for f in report.suppressed], ["no-assertion"])

    def test_several_rules_in_one_comment(self):
        src = ("def test_x():  # suiteaudit: ignore[no-assertion, tautology]\n"
               "    assert True\n")
        report = analyse_file(src, "t.py")
        self.assertEqual(report.findings, [])
        self.assertEqual(len(report.suppressed), 1)

    def test_ignore_after_another_tool_s_pragma_in_the_same_comment(self):
        """Python ends a line with at most one comment, so a second pragma
        shares the comment token of the first: `# noqa: B011  # suiteaudit:
        ignore[...]` is how a line carrying both is written."""
        src = ("def test_x():\n"
               "    assert True  # noqa: B011  # suiteaudit: ignore[tautology]\n")
        report = analyse_file(src, "t.py")
        self.assertEqual(report.findings, [])
        self.assertEqual([f.rule for f in report.suppressed], ["tautology"])

    # --- must NOT suppress ---------------------------------------------
    def test_ignore_for_a_different_rule_does_not_suppress(self):
        src = "def test_x():  # suiteaudit: ignore[mock-only]\n    assert True\n"
        report = analyse_file(src, "t.py")
        self.assertEqual([f.rule for f in report.findings], ["tautology"])
        self.assertEqual(report.suppressed, [])

    def test_marker_inside_a_string_is_not_a_comment(self):
        src = ('def test_x():\n    label = "# suiteaudit: ignore"\n'
               "    assert True\n")
        report = analyse_file(src, "t.py")
        self.assertEqual([f.rule for f in report.findings], ["tautology"])

    def test_ignore_on_another_test_does_not_leak(self):
        src = ("def test_a():  # suiteaudit: ignore\n    assert True\n\n"
               "def test_b():\n    assert True\n")
        report = analyse_file(src, "t.py")
        self.assertEqual([f.test for f in report.findings], ["test_b"])
        self.assertEqual([f.test for f in report.suppressed], ["test_a"])

    def test_analyse_source_hides_suppressed_but_still_counts_the_test(self):
        src = "def test_x():  # suiteaudit: ignore\n    assert True\n"
        findings, n = analyse_source(src, "t.py")
        self.assertEqual((findings, n), ([], 1))


class TestSecondMeasurementFalsePositives(unittest.TestCase):
    """Shapes the 0.1.0 candidate flagged when it was run against eight more
    popular suites on 7 Sep 2026 (django, pytest, pydantic, rich, httpx, black,
    urllib3, flask). Every one is a real test that CAN fail, or is not a test."""

    def test_assert_false_in_an_except_branch_is_a_fail_marker(self):
        # Textualize/rich tests/test_inspect.py::test_inspect_swig_edge_case
        src = '''
def test_x():
    try:
        inspect(thing)
    except Exception as e:
        assert False, f"should not raise {e}"
'''
        self.assertEqual(rules(src), [])

    def test_assert_zero_in_an_else_branch_is_a_fail_marker(self):
        # pytest-dev/pytest testing/test_runner.py::test_exit_propagates
        src = '''
def test_x():
    try:
        run()
    except SystemExit:
        pass
    else:
        assert 0, "did not raise"
'''
        self.assertEqual(rules(src), [])

    def test_a_fail_marker_inside_a_nested_function_is_not_a_tautology(self):
        # pydantic tests/test_validate_call.py::test_do_not_call_repr_on_validate_call
        src = '''
def test_x():
    class Thing:
        def __repr__(self):
            assert False
    Thing(50)
'''
        self.assertNotIn("tautology", rules(src))

    def test_a_constant_that_always_fails_is_not_a_tautology(self):
        self.assertEqual(rules("def test_x():\n    assert 1 == 2\n"), [])
        self.assertEqual(rules("def test_x():\n    assert None\n"), [])
        self.assertEqual(rules("def test_x():\n    assert not True\n"), [])
        self.assertEqual(rules("def test_x():\n    assert ()\n"), [])

    def test_truthy_constants_are_still_tautologies(self):
        self.assertEqual(rules("def test_x():\n    assert 1 == 1\n"), ["tautology"])
        self.assertEqual(rules("def test_x():\n    assert not False\n"), ["tautology"])
        self.assertEqual(rules("def test_x():\n    assert (1, 2)\n"), ["tautology"])
        self.assertEqual(rules("def test_x():\n    assert 'x'\n"), ["tautology"])
        self.assertEqual(rules("def test_x():\n    assert 1 < 2 <= 2\n"), ["tautology"])

    def test_unittest_assert_true_on_false_always_fails(self):
        src = "class T(unittest.TestCase):\n    def test_x(self):\n        self.assertTrue(False)\n"
        self.assertEqual(rules(src), [])

    def test_unittest_assert_false_on_false_is_a_tautology(self):
        src = "class T(unittest.TestCase):\n    def test_x(self):\n        self.assertFalse(False)\n"
        self.assertEqual(rules(src), ["tautology"])

    def test_unittest_assert_equal_of_two_different_constants_always_fails(self):
        src = "class T(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(2, 3)\n"
        self.assertEqual(rules(src), [])

    def test_unittest_assert_is_of_two_equal_singletons_is_a_tautology(self):
        src = "class T(unittest.TestCase):\n    def test_x(self):\n        self.assertIs(None, None)\n"
        self.assertEqual(rules(src), ["tautology"])

    def test_a_constant_expression_too_big_to_evaluate_is_left_alone(self):
        # Deciding this would mean computing it; the rule says nothing instead.
        src = "def test_x():\n    assert 2 ** 10 ** 9 == 0\n"
        self.assertEqual(rules(src), [])
        src = "def test_x():\n    assert 'a' * 10 ** 9\n"
        self.assertEqual(rules(src), [])

    def test_an_http_patch_request_is_not_a_mock(self):
        # encode/httpx tests/test_api.py::test_patch
        src = '''
def test_patch(server):
    response = httpx.patch(server.url, content=b"x")
    assert response.status_code == 200
'''
        self.assertEqual(rules(src), [])

    def test_mock_dot_patch_is_still_a_mock_factory(self):
        src = '''
def test_x():
    with mock.patch("app.client") as client:
        client.send("hi")
    client.send.assert_called_once_with("hi")
'''
        self.assertEqual(rules(src), ["mock-only"])

    def test_pytest_mock_mocker_patch_is_a_mock_factory(self):
        src = '''
def test_x(mocker):
    client = mocker.patch("app.client")
    client.send("hi")
    client.send.assert_called_once_with("hi")
'''
        self.assertEqual(rules(src), ["mock-only"])

    def test_patch_imported_under_an_alias_is_a_mock_factory(self):
        src = '''
from unittest.mock import patch as p

def test_x():
    with p("app.client") as client:
        client.send("hi")
    client.send.assert_called_once_with("hi")
'''
        self.assertEqual(rules(src), ["mock-only"])

    def test_unittest_mock_fully_qualified_is_a_mock_factory(self):
        src = '''
import unittest.mock

def test_x():
    client = unittest.mock.MagicMock()
    client.send("hi")
    client.send.assert_called_once_with("hi")
'''
        self.assertEqual(rules(src), ["mock-only"])

    def test_a_module_imported_as_mock_is_a_mock_root(self):
        src = '''
from unittest import mock as m

def test_x():
    client = m.Mock()
    client.send("hi")
    client.send.assert_called_once_with("hi")
'''
        self.assertEqual(rules(src), ["mock-only"])

    def test_methods_in_a_plain_class_are_not_tests(self):
        # django tests/template_tests/filter_tests/test_dictsort.py::User
        src = '''
class User:
    password = "abc"

    def test_method(self):
        """This is just a test method."""


class FunctionTests(SimpleTestCase):
    def test_property_resolver(self):
        assert resolve(User()) == "abc"
'''
        self.assertEqual(count_tests(src), 1)
        self.assertEqual(rules(src), [])

    def test_methods_in_a_test_class_are_tests(self):
        for header in ("class T(unittest.TestCase):", "class T(SimpleTestCase):",
                       "class TestT:", "class ThingTests:", "class ThingTest(Base):",
                       "class T(Mixin, django.test.TestCase):",
                       "class T(IsolatedAsyncioTestCase):"):
            src = header + "\n    def test_x(self):\n        pass\n"
            self.assertEqual(count_tests(src), 1, header)
            self.assertEqual(rules(src), ["empty-test"], header)

    def test_an_empty_body_under_an_unknown_decorator_is_low(self):
        # django tests/gis_tests/test_gis_tests_utils.py::test_not_mutated
        src = '''
@test_mutation(raises=False)
def test_not_mutated(func):
    pass
'''
        findings, _ = analyse_source(src, "t.py")
        self.assertEqual([(f.rule, f.severity) for f in findings],
                         [("empty-test", "low")])

    def test_an_empty_body_under_an_inert_decorator_is_still_high(self):
        for deco in ("@pytest.mark.parametrize('a', [1])",
                     "@unittest.skipIf(True, 'x')", "@patch('app.x')",
                     "@mock.patch.object(A, 'x')", "@override_settings(DEBUG=True)"):
            src = deco + "\ndef test_x(*a):\n    pass\n"
            findings, _ = analyse_source(src, "t.py")
            self.assertEqual([(f.rule, f.severity) for f in findings],
                             [("empty-test", "high")], deco)

    def test_a_subclass_of_a_local_test_class_is_a_test_class(self):
        # django tests/staticfiles_tests/test_liveserver.py::StaticLiveServerChecks
        src = '''
class LiveServerBase(LiveServerTestCase):
    pass


class StaticLiveServerChecks(LiveServerBase):
    def test_test_test(self):
        pass
'''
        self.assertEqual(count_tests(src), 1)
        self.assertEqual(rules(src), ["empty-test"])

    def test_a_base_class_cycle_does_not_recurse_forever(self):
        src = "class A(B):\n    def test_x(self):\n        pass\n\nclass B(A):\n    pass\n"
        self.assertEqual(count_tests(src), 0)

    def test_a_plain_base_from_elsewhere_is_not_guessed_at(self):
        # A miss, on purpose: the base's name says nothing and it is not in
        # this file, so its methods are not reported.
        src = "class Checks(Base):\n    def test_x(self):\n        pass\n"
        self.assertEqual(count_tests(src), 0)


class TestMutationCoverageGaps(unittest.TestCase):
    """Six gaps a mutation-testing pass found in this file's own suite
    (audit/mutants/SuiteAudit.md, section 3): each mutation below survived the
    previous tests because nothing pinned the exact behaviour it changes."""

    def test_mock_only_finding_is_high_severity(self):
        # detectors.py ~784: `severity="high"` on the mock-only Finding can
        # silently become `None` -- `rules()` only checks that "mock-only" is
        # among the rule names, never the severity that decides FAIL/WARN.
        src = """
def test_x():
    client = MagicMock()
    client.send("hi")
    client.send.assert_called_once_with("hi")
"""
        findings, _ = analyse_source(src, "t.py")
        finding = next(f for f in findings if f.rule == "mock-only")
        self.assertEqual(finding.severity, "high")

    def test_self_in_a_mock_only_assertion_does_not_defeat_the_rule(self):
        # detectors.py ~761: `names.discard("self")` -- the assertion's own
        # receiver (`self` in unittest) must not read as "something besides
        # the mock was inspected", or a plain unittest-style mock-only test
        # that happens to compare against `self` would be missed.
        src = """
class T(unittest.TestCase):
    def test_x(self):
        mock = Mock()
        mock.owner = self
        assert mock.owner is self
"""
        self.assertIn("mock-only", rules(src))

    def test_one_undecidable_side_is_not_a_tautology(self):
        # detectors.py ~516: `if not (ok_a and ok_b)` must bail out whenever
        # EITHER side of assertEqual/assertIs/assertAlmostEqual is undecided.
        # `2 * 3` is syntactically a constant expression (so it reaches
        # `_constants_agree` at all) but `*` is one of the `_UNBOUNDED_OPS`
        # `_constant_value` deliberately refuses to fold, so it is undecided
        # in practice; pairing it with a real constant must never read as
        # "both sides are equal constants".
        src = "def test_x():\n    assertEqual(2 * 3, None)\n"
        self.assertNotIn("tautology", rules(src))

    def test_assert_is_of_two_equal_non_none_constants_is_a_tautology(self):
        # detectors.py ~520: the assertIs type-match check must compare the
        # two operands' types to EACH OTHER. The only existing coverage
        # (`assertIs(None, None)`) has both sides already `NoneType`, so a
        # check that quietly compares one side to `NoneType` instead of to
        # the other side's type would pass it unnoticed.
        src = "class T(unittest.TestCase):\n    def test_x(self):\n        self.assertIs(1, 1)\n"
        self.assertEqual(rules(src), ["tautology"])

    def test_dict_literal_equality_is_a_tautology(self):
        # detectors.py ~381: `_is_constant_expr`'s ast.Dict clause. No
        # existing test ever hands a dict literal to a tautology check, so
        # this branch is never even reached by the suite.
        src = "def test_x():\n    assertEqual({'a': 1}, {'a': 1})\n"
        self.assertIn("tautology", rules(src))

    def test_list_literal_equality_is_a_tautology(self):
        # detectors.py ~453: `_fold`'s list clause must fold each element of
        # the actual list. Tuple folding is exercised elsewhere
        # (`assert (1, 2)`), but no test ever folds a list literal.
        src = "def test_x():\n    assertEqual([1, 2], [1, 2])\n"
        self.assertIn("tautology", rules(src))


class TestMockContextPlainImport(unittest.TestCase):
    """`mock_context`'s `ast.Import` branch (detectors.py ~228-237): every
    existing mock-root fixture uses `from unittest import mock as m`
    (`ImportFrom`); a bare `import mock`, an aliased `import mock as m`, and
    an unrelated import are never exercised at all
    (audit/mutants/SuiteAudit.md, section 4, item 1)."""

    def test_bare_import_mock_is_recognized_and_does_not_crash(self):
        # The single most common way to import the mock library. A survivor
        # mutation turns `.split(".")[0]` into `.split(".")[1]`, which is an
        # outright IndexError on this exact input (`"mock".split(".")` has
        # only one element) -- mock_context runs on every file, so that
        # mutation would crash the whole audit on any file that merely
        # contains this import, whether or not Mock() is even used.
        src = """
import mock

def test_x():
    client = mock.Mock()
    client.send("hi")
    client.send.assert_called_once_with("hi")
"""
        self.assertEqual(rules(src), ["mock-only"])

    def test_import_mock_as_an_alias_is_a_mock_root(self):
        # `import mock as m` binds a root name ("m") that is NOT already in
        # DEFAULT_MOCK_ROOTS, so this is the one case that actually proves
        # the import is read at all (unlike bare `import mock`, where "mock"
        # is already a default root regardless of this code running).
        src = """
import mock as m

def test_x():
    client = m.Mock()
    client.send("hi")
    client.send.assert_called_once_with("hi")
"""
        self.assertEqual(rules(src), ["mock-only"])

    def test_an_unrelated_import_is_not_mistaken_for_a_mock_root(self):
        # The false positive the docstring exists to prevent: an ordinary,
        # unrelated import must never add its own name to `roots`. Pairs
        # with `test_an_http_patch_request_is_not_a_mock`, but with the
        # import actually present so `mock_context`'s `in MOCK_MODULES`
        # check is the thing standing between this test and a false "mock".
        src = """
import requests

def test_patch(server):
    response = requests.patch(server.url, content=b"x")
    assert response.status_code == 200
"""
        self.assertEqual(rules(src), [])


class TestFoldExceptionFallbackIsConservative(unittest.TestCase):
    """detectors.py ~421-423: when `_fold` raises for a syntactically
    constant-looking expression (division by zero, per the code's own
    comment), `_constant_value` must fall back to "undecided", never to
    "decidably equal" -- otherwise an assertion that cannot even RUN gets
    reported as an unfixable tautology (audit/mutants/SuiteAudit.md, section
    4, item 2 -- "the most actively misleading single verdict found")."""

    def test_a_division_by_zero_is_not_reported_as_a_tautology(self):
        src = ("class T(unittest.TestCase):\n    def test_x(self):\n"
               "        self.assertEqual(1 / 0, 1 / 0)\n")
        self.assertEqual(rules(src), [])


class TestConstantsAgreeDeadPaths(unittest.TestCase):
    """`_constants_agree`'s `assertIs` type-mismatch branch and its
    `assertAlmostEqual` branch are entirely unexercised by any existing test
    (coverage confirms detectors.py:521 and :525 are never hit)
    (audit/mutants/SuiteAudit.md, section 4, item 5)."""

    def test_assert_is_of_two_different_types_is_not_a_tautology(self):
        # `1 is 1.0` is False at runtime (different objects, different
        # types); the type-mismatch guard must say so.
        src = "class T(unittest.TestCase):\n    def test_x(self):\n        self.assertIs(1, 1.0)\n"
        self.assertEqual(rules(src), [])

    def test_assert_is_of_two_unequal_same_type_constants_is_not_a_tautology(self):
        # Same type on both sides, but the values differ: `assertIs(1, 2)`
        # is a real, working assertion (it fails), not an unfixable one.
        src = "class T(unittest.TestCase):\n    def test_x(self):\n        self.assertIs(1, 2)\n"
        self.assertEqual(rules(src), [])

    def test_assert_almost_equal_of_equal_floats_is_a_tautology(self):
        src = ("class T(unittest.TestCase):\n    def test_x(self):\n"
               "        self.assertAlmostEqual(2.0, 2.0)\n")
        self.assertEqual(rules(src), ["tautology"])

    def test_assert_almost_equal_of_different_floats_is_not_a_tautology(self):
        src = ("class T(unittest.TestCase):\n    def test_x(self):\n"
               "        self.assertAlmostEqual(2.0, 3.0)\n")
        self.assertEqual(rules(src), [])

    def test_assert_almost_equal_requires_numeric_operands(self):
        # `assertAlmostEqual` is meaningless for non-numeric types; two equal
        # constants of a type it does not accept must not be reported as a
        # tautology through the generic equality fallback that runs for
        # every OTHER helper. (Two equal bytes objects would satisfy a bare
        # `va == vb`, so this only passes when the numeric-type check is the
        # thing actually deciding it, not a name-string that merely looks
        # like "assertAlmostEqual".)
        src = ("class T(unittest.TestCase):\n    def test_x(self):\n"
               '        self.assertAlmostEqual(b"x", b"x")\n')
        self.assertEqual(rules(src), [])


class TestMockOnlyOrdinaryAttributeAssertion(unittest.TestCase):
    """detectors.py ~773 (`args_only_mocks`): every existing mock-only
    fixture asserts with `x.method.assert_called...()`. The equally ordinary
    `self.assertTrue(m.called)` shape -- a plain unittest assertion whose
    sole argument is an attribute read straight off the mock -- is never
    exercised (audit/mutants/SuiteAudit.md, section 4, item 6)."""

    def test_assert_true_on_a_mocks_called_attribute_is_mock_only(self):
        src = """
class T(unittest.TestCase):
    def test_x(self):
        m = Mock()
        m.thing()
        self.assertTrue(m.called)
"""
        self.assertEqual(rules(src), ["mock-only"])


class TestFoldSingletonIdentityGuard(unittest.TestCase):
    """`_fold`'s `is`/`is not` handling (detectors.py ~467-476) only
    guarantees identity for the language's own singletons (`None`, `True`,
    `False`, `...`); CPython does not guarantee it for other constants
    (large ints, strings), and the guard that refuses to decide those is
    never exercised in either direction (audit/mutants/SuiteAudit.md,
    section 4, item 7)."""

    def test_identity_of_two_equal_int_literals_is_left_undecided(self):
        src = "def test_x():\n    assert 1000000 is 1000000\n"
        self.assertEqual(rules(src), [])

    def test_identity_of_two_equal_string_literals_is_left_undecided(self):
        src = 'def test_x():\n    assert "abc" is "abc"\n'
        self.assertEqual(rules(src), [])

    def test_identity_of_the_none_singleton_is_still_a_tautology(self):
        # The guard must not swallow the one case it exists to allow.
        src = "def test_x():\n    assert None is None\n"
        self.assertEqual(rules(src), ["tautology"])

    def test_none_is_not_none_is_not_a_tautology(self):
        # `is not` must be evaluated as `is not`, never folded down to the
        # same check as `is`: `None is not None` is always False (a fail
        # marker, not a tautology) -- every other test above only exercises
        # the `is` half of this branch.
        src = "def test_x():\n    assert None is not None\n"
        self.assertEqual(rules(src), [])


class TestCollectTestsClassIdentity(unittest.TestCase):
    """`collect_tests`'s class-based branch (detectors.py ~255) builds each
    `TestFunction`'s identity and its `mocks` context positionally; nothing
    checks that two different test classes keep distinct identities, or that
    a class-based test method actually receives the file's real mock context
    rather than silently falling back to the default one
    (audit/mutants/SuiteAudit.md, section 4, item 8)."""

    def test_methods_in_different_classes_keep_distinct_qualified_names(self):
        src = """
class TestA(unittest.TestCase):
    def test_x(self):
        assert True

class TestB(unittest.TestCase):
    def test_x(self):
        assert True
"""
        findings, n = analyse_source(src, "t.py")
        self.assertEqual(n, 2)
        self.assertEqual(sorted(f.test for f in findings),
                         ["TestA.test_x", "TestB.test_x"])

    def test_a_class_method_using_a_non_default_mock_alias_is_recognized(self):
        # If `mocks=ctx` were dropped for class-based tests (falling back to
        # DEFAULT_MOCK_CONTEXT), a mock built through a non-default alias
        # would go unrecognized only inside a class -- module-level
        # functions receive `mocks=ctx` on a separate, untouched line.
        src = """
from unittest import mock as um

class T(unittest.TestCase):
    def test_x(self):
        client = um.Mock()
        client.send("hi")
        client.send.assert_called_once_with("hi")
"""
        self.assertEqual(rules(src), ["mock-only"])


class TestIsMockFactoryCallOnAComputedCallable(unittest.TestCase):
    """`_is_mock_factory_call`'s empty-`names` fallback (detectors.py
    ~295-296): a call through a callable that is not rooted in a plain
    dotted name (`(a or b)()`) must not be treated as a mock construction --
    it is ordinary, unrelated production code that happens to run alongside
    a mock (audit/mutants/SuiteAudit.md, section 4, item 9)."""

    def test_a_call_through_a_computed_callable_is_production_code(self):
        src = """
def test_x():
    m = Mock()
    m.thing()
    (real_a or real_b)()
    m.thing.assert_called_once()
"""
        self.assertEqual(rules(src), [])


class TestCallsOutsideMocksSelfRootedAssertionLikeCall(unittest.TestCase):
    """`_calls_outside_mocks`'s `self`-receiver exclusion (detectors.py
    ~552) is meant to let a real assertion helper called through `self` pass
    without being read as "production code ran". A call whose name merely
    LOOKS like an assertion (starts with `assert`) but is rooted somewhere
    else entirely must still count as real, unexcluded production code
    (audit/mutants/SuiteAudit.md, section 4, item 10)."""

    def test_an_assert_named_helper_not_rooted_in_self_is_production_code(self):
        src = """
def test_x():
    m = Mock()
    m.run()
    validators.assert_valid(42)
    m.run.assert_called_once()
"""
        self.assertEqual(rules(src), [])


class TestMockVariablesOrdinaryAssignmentBeforeAMock(unittest.TestCase):
    """`_mock_variables`'s `ast.walk` scan (detectors.py ~359-361): an
    ordinary, non-mock assignment appearing before the mock-constructing one
    in the same test body must not stop the scan from finding the mock that
    comes after it (audit/mutants/SuiteAudit.md, section 4, item 13)."""

    def test_a_plain_assignment_before_the_mock_does_not_hide_it(self):
        src = """
def test_x():
    expected = 5
    m = Mock()
    m.thing()
    m.thing.assert_called_once()
"""
        self.assertEqual(rules(src), ["mock-only"])


class TestFoldSetLiteral(unittest.TestCase):
    """`_fold`'s `ast.Set` clause (detectors.py ~454-455) is never exercised
    -- the same class of gap the delivered patch (0001) closed for lists and
    dicts, left open for set literals (audit/mutants/SuiteAudit.md, section
    4, item 14)."""

    def test_set_literal_equality_is_a_tautology(self):
        src = ("class T(unittest.TestCase):\n    def test_x(self):\n"
               "        self.assertEqual({1, 2}, {1, 2})\n")
        self.assertEqual(rules(src), ["tautology"])


class TestFailIsARealAssertion(unittest.TestCase):
    """`_is_assertion_name`'s fallback (detectors.py ~318-320) recognizes
    `fail` only because it is listed in `UNITTEST_ASSERTIONS` explicitly --
    it is the one member of that set that does not start with `assert`, so
    the `.startswith("assert")` half of the check cannot rescue it
    (audit/mutants/SuiteAudit.md, section 4, item 15)."""

    def test_self_fail_counts_as_an_assertion(self):
        src = """
class T(unittest.TestCase):
    def test_x(self):
        result = compute()
        if result != 1:
            self.fail("bad result")
"""
        self.assertNotIn("no-assertion", rules(src))


class TestSuppressionsCommentScanDoesNotStopEarly(unittest.TestCase):
    """`_suppressions`'s token scan (detectors.py ~567) must keep looking
    past an ordinary comment that is not itself a suppress directive -- a
    real `# suiteaudit: ignore` on a later line must not be missed just
    because an unrelated comment came first in the file
    (audit/mutants/SuiteAudit.md, section 4, item 4)."""

    def test_an_ordinary_comment_does_not_hide_a_later_suppress_comment(self):
        src = ("def test_x():  # just a note\n"
               "    assert True  # suiteaudit: ignore[tautology]\n")
        report = analyse_file(src, "t.py")
        self.assertEqual(report.findings, [])
        self.assertEqual([f.rule for f in report.suppressed], ["tautology"])


class TestSuppressionMultiRuleCommaSplit(unittest.TestCase):
    """`_suppressions` splits a multi-rule comment on `,` (detectors.py
    ~575). The existing multi-rule regression test's only real finding is
    the LAST rule named in the comment, which a whitespace-split would still
    match by accident (the stray comma glues itself to every rule but the
    last); this pins the FIRST rule instead, so a whitespace split would
    leave it suppressed as `"no-assertion,"` and the real `no-assertion`
    finding would leak through unsuppressed
    (audit/mutants/SuiteAudit.md, section 4, item 16)."""

    def test_the_first_rule_in_a_multi_rule_comment_is_still_suppressed(self):
        src = "def test_x():  # suiteaudit: ignore[no-assertion, tautology]\n    compute()\n"
        report = analyse_file(src, "t.py")
        self.assertEqual(report.findings, [])
        self.assertEqual([f.rule for f in report.suppressed], ["no-assertion"])


class TestMockVariablesAnnotatedAssignment(unittest.TestCase):
    """`_mock_variables`'s `ast.AnnAssign` branch (detectors.py ~353-354) is
    never exercised: no fixture declares a mock with a type annotation
    (`m: object = Mock()`) (audit/mutants/SuiteAudit.md, section 4, item
    17)."""

    def test_an_annotated_mock_assignment_is_recognized(self):
        src = """
def test_x():
    m: object = Mock()
    m.thing()
    m.thing.assert_called_once()
"""
        self.assertEqual(rules(src), ["mock-only"])


class TestFindingsNameTheirTest(unittest.TestCase):
    """A finding is only actionable if it says where: the report prints
    `file:line`, and `n_failing_tests` counts distinct `(file, test)` pairs."""

    def test_every_rule_reports_its_test_file_and_line(self):
        src = """
class TestA(unittest.TestCase):
    def test_empty(self):
        pass

    def test_smoke(self):
        compute()

    def test_mock(self):
        m = Mock()
        m()
        m.assert_called_once()

    def test_constant(self):
        compute()
        assert True

@custom_runner
def test_wrapped():
    pass
"""
        findings, _ = analyse_source(src, "tests/test_a.py")
        self.assertEqual(
            sorted((f.rule, f.severity, f.test, f.file, f.line) for f in findings),
            [("empty-test", "high", "TestA.test_empty", "tests/test_a.py", 3),
             ("empty-test", "low", "test_wrapped", "tests/test_a.py", 19),
             ("mock-only", "high", "TestA.test_mock", "tests/test_a.py", 9),
             ("no-assertion", "medium", "TestA.test_smoke", "tests/test_a.py", 6),
             ("tautology", "high", "TestA.test_constant", "tests/test_a.py", 16)])
        for f in findings:
            self.assertTrue(f.detail and f.evidence, f.rule)


class TestCallsThatAreNotAssertions(unittest.TestCase):
    """Only assertion helpers are candidates for `tautology`. Production
    calls take constant arguments all the time."""

    def test_constant_arguments_to_production_code_are_not_a_tautology(self):
        src = "def test_x():\n    assert add(2, 2) == 4\n    assert scale(0) == 0\n"
        self.assertEqual(rules(src), [])

    def test_a_call_through_a_subscript_is_not_an_assertion(self):
        # `handlers[0]` has no name to judge; it is production code.
        src = "def test_x():\n    handlers[0](event)\n"
        self.assertEqual(rules(src), ["no-assertion"])

    def test_pytest_warns_and_deprecated_call_are_assertions(self):
        for helper in ("pytest.warns(DeprecationWarning)", "pytest.deprecated_call()"):
            src = f"def test_x():\n    with {helper}:\n        old_api()\n"
            self.assertEqual(rules(src), [], helper)


class TestMockOnlyLooksAtTheWholeTest(unittest.TestCase):
    """`mock-only` must weigh every assertion and every call in the body,
    not stop at the first one that concerns the mock."""

    def test_a_real_assertion_after_a_mock_assertion_clears_the_test(self):
        # `config` is a fixture argument, not a mock; the second assertion
        # checks it, so the test can fail through something real.
        for kind, first, second in (
                ("mock method", "m.assert_called_once()",
                 "self.assertTrue(config.enabled)"),
                ("helper on the mock", "self.assertTrue(m.called)",
                 "self.assertTrue(config.enabled)"),
                ("bare assert", "assert m.called", "assert config.enabled")):
            src = (f"def test_x(self, config):\n    m = Mock()\n    m(config.value)\n"
                   f"    {first}\n    {second}\n")
            self.assertEqual(rules(src), [], kind)

    def test_production_code_nested_in_a_mock_call_counts(self):
        src = """
def test_x():
    m = Mock()
    m.send(build_payload())
    m.send.assert_called_once()
"""
        self.assertEqual(rules(src), [])

    def test_production_code_nested_in_a_builtin_call_counts(self):
        src = """
def test_x():
    m = Mock()
    rows = list(fetch_rows(m))
    m.execute.assert_called_once()
"""
        self.assertEqual(rules(src), [])

    def test_a_factory_that_returns_a_callable_is_production_code(self):
        src = """
def test_x():
    m = Mock()
    make_handler()(m)
    m.assert_called_once()
"""
        self.assertEqual(rules(src), [])

    def test_a_builtin_assignment_before_the_mock_does_not_hide_it(self):
        src = """
def test_x():
    expected = dict(a=1)
    m = MagicMock()
    m(**expected)
    m.assert_called_once_with(**expected)
"""
        self.assertEqual(rules(src), ["mock-only"])

    def test_a_bare_assertion_function_on_a_mock_is_still_mock_only(self):
        # nose-style `assert_true`, called without `self`.
        src = """
def test_x():
    m = Mock()
    m()
    assert_true(m.called)
"""
        self.assertEqual(rules(src), ["mock-only"])


class TestProductionCodeRunsWithoutACall(unittest.TestCase):
    """`mock-only` claims that no production code runs. Looking for calls is
    not enough: each body below runs the project's own code with no call the
    rule used to see, and every one was reported as a high finding by 0.1.0."""

    BODIES = (
        ("a module imported in the body", "",
         ["with patch('registry.register') as cb:", "    import plugin"]),
        ("a property setter", "widget",
         ["cb = Mock()", "widget.on_change = cb", "widget.value = 3"]),
        ("a property setter on self", "self",
         ["cb = Mock()", "self.widget.value = 3"]),
        ("__setitem__", "store", ["cb = Mock()", "store['k'] = 1"]),
        ("__delitem__", "store", ["cb = Mock()", "del store['k']"]),
        ("__len__ through a builtin", "store", ["cb = Mock()", "len(store)"]),
        ("__iter__", "stream", ["cb = Mock()", "for _ in stream:", "    pass"]),
        ("__iadd__", "signal", ["cb = Mock()", "signal += cb"]),
        ("__lshift__", "signal", ["cb = Mock()", "signal << 3"]),
        ("a context manager", "pool", ["cb = Mock()", "with pool:", "    pass"]),
        ("the same object under a second name", "widget",
         ["cb = Mock()", "w = widget", "w.value = 3"]),
        ("wraps= hands the mock a real function", "",
         ["cb = Mock(wraps=parse)", "cb('1')"]),
        ("side_effect= hands the mock a real function", "",
         ["cb = Mock(side_effect=parse)", "cb('1')"]),
        ("side_effect set afterwards", "",
         ["cb = Mock()", "cb.side_effect = parse", "cb('1')"]),
    )

    def test_code_that_runs_without_a_call_is_production_code(self):
        for kind, arg, body in self.BODIES:
            src = (f"def test_x({arg}):\n"
                   + "".join(f"    {line}\n" for line in body)
                   + "    cb.assert_called_once()\n")
            with self.subTest(kind):
                self.assertEqual(rules(src), [])

    def test_awaiting_a_fixture_is_production_code(self):
        src = """
async def test_x(task):
    done = AsyncMock()
    await task
    done.assert_awaited_once()
"""
        self.assertEqual(rules(src), [])

    def test_a_value_that_only_reaches_the_mock_changes_nothing(self):
        """The other direction: a fixture or a constant handed to the mock is
        recorded by it, not run, so the test is still nothing but a mock."""
        for kind, body in (
                ("argument", ["repo = Mock(spec=Repo)", "repo.save(user)"]),
                ("attribute of an argument", ["repo = Mock()", "repo.save(user.id)"]),
                ("return value", ["repo = Mock()", "repo.get.return_value = user",
                                  "repo.save()"]),
                ("patched object", ["with patch.object(module, 'x') as repo:",
                                    "    repo.save(PAYLOAD)"]),
                ("annotated", ["repo: Repo = Mock()", "repo.save()"]),
                ("local values", ["repo = Mock()", "rows = [1, 2]",
                                  "for r in rows:", "    repo.save(r)"]),
                ("mock library imported in the body",
                 ["from unittest.mock import Mock", "repo = Mock()",
                  "repo.save(1)"])):
            src = ("def test_x(user):\n" + "".join(f"    {line}\n" for line in body)
                   + "    repo.save.assert_called_once()\n")
            with self.subTest(kind):
                self.assertEqual(rules(src), ["mock-only"])


class TestAFactoryNameTheFileTookFromElsewhere(unittest.TestCase):
    """`patch`, `fake` and `stub` are ordinary words. A file that imports
    `patch` from an HTTP or JSON library, or defines its own `fake`, is not
    using the mock library, and the result is a real value."""

    def test_patch_imported_from_another_library_is_not_a_mock(self):
        for line in ("from httpx import patch", "from jsonmerge import apply as patch"):
            src = line + """

def test_x():
    result = patch({"a": 1}, {"b": 2})
    assert result == {"a": 1, "b": 2}
"""
            with self.subTest(line):
                self.assertEqual(rules(src), [])

    def test_a_function_or_class_defined_in_the_file_is_not_a_mock(self):
        for definition in ("def fake(n):\n    return n + 1\n",
                           "class Stub:\n    pass\n"):
            name = definition.split()[1].split("(")[0].rstrip(":")
            src = f"{definition}\n\ndef test_x():\n    out = {name}(1)\n    assert out == 2\n"
            with self.subTest(name):
                self.assertEqual(rules(src), [])

    def test_a_fixture_that_happens_to_carry_the_name_is_not_a_mock(self):
        for name, body in (("fake", "out = fake(1)\n    assert out == 2"),
                           ("stub", "cb = Mock()\n    stub.value = 3\n"
                                    "    cb.assert_called_once_with(3)")):
            with self.subTest(name):
                self.assertEqual(rules(f"def test_x({name}):\n    {body}\n"), [])

    def test_the_mock_library_wins_when_both_are_imported(self):
        # A compatibility shim binds the same name twice.
        src = """
try:
    from unittest.mock import patch
except ImportError:
    from compat import patch


def test_x():
    with patch("app.send") as send:
        send(1)
    send.assert_called_once_with(1)
"""
        self.assertEqual(rules(src), ["mock-only"])


class TestSkippedPlaceholder(unittest.TestCase):
    """`explain empty-test` tells the reader to mark a placeholder skipped. A
    test marked that way reports as skipped, never as passed, so reporting it
    as "this test always passes" is wrong."""

    def test_an_empty_body_under_an_unconditional_skip_is_not_reported(self):
        for deco in ("@pytest.mark.skip", "@pytest.mark.skip(reason='later')",
                     "@unittest.skip('later')", "@skip('later')"):
            with self.subTest(deco):
                self.assertEqual(rules(deco + "\ndef test_x():\n    pass\n"), [])

    def test_a_conditional_skip_still_leaves_an_empty_test(self):
        for deco in ("@pytest.mark.skipif(WIN, reason='x')", "@unittest.skipIf(WIN, 'x')",
                     "@unittest.skipUnless(WIN, 'x')"):
            with self.subTest(deco):
                self.assertEqual(rules(deco + "\ndef test_x():\n    pass\n"),
                                 ["empty-test"])


class TestRaisingAssertionErrorIsAnAssertion(unittest.TestCase):
    """`raise AssertionError(...)` is what `assert` compiles to."""

    def test_it_is_not_a_missing_assertion(self):
        src = "def test_x():\n    if compute() != 3:\n        raise AssertionError('bad')\n"
        self.assertEqual(rules(src), [])

    def test_it_makes_a_dead_assertion_low_not_high(self):
        src = """
def test_x():
    try:
        parse("x")
    except ValueError:
        assert True
    else:
        raise AssertionError("did not raise")
"""
        findings, _ = analyse_source(src, "t.py")
        self.assertEqual([(f.rule, f.severity) for f in findings], [("tautology", "low")])


class TestDoctests(unittest.TestCase):
    """CPython's own suite: 104 functions whose docstring is the test were
    reported as tests that always pass. doctest runs every one of them."""

    BODY = ('def test_parser():\n    """\n    >>> parse("1")\n    1\n    """\n')

    def test_a_doctest_in_a_file_that_uses_doctest_is_left_alone(self):
        for use in ("import doctest\n", "from doctest import DocTestSuite\n",
                    "import doctest as d\n", "from test.support import doctest\n"):
            self.assertEqual(rules(use + self.BODY), [], use)

    def test_without_doctest_in_the_file_it_is_a_note_not_a_failure(self):
        findings, _ = analyse_source(self.BODY, "t.py")
        self.assertEqual([(f.rule, f.severity) for f in findings],
                         [("empty-test", "low")])
        self.assertIn("doctest", findings[0].detail)

    def test_a_docstring_without_an_example_still_always_passes(self):
        for doc in ('"""Parses."""', '"""Prints >>> before a line."""',
                    '"""\n    >>>\n    """', 'b">>> parse(1)"'):
            findings, _ = analyse_source(
                f"import doctest\ndef test_parser():\n    {doc}\n", "t.py")
            self.assertEqual([(f.rule, f.severity) for f in findings],
                             [("empty-test", "high")], doc)

    def test_a_docstring_that_doctest_refuses_to_read(self):
        """It raises ValueError for `>>>run()`, and nothing is run."""
        self.assertEqual(rules("import doctest\ndef test_x():\n    '''\n    >>>run()\n    '''\n"),
                         ["empty-test"])

    def test_only_an_example_that_doctest_runs_counts(self):
        """`>>> # TODO` is no example, and one marked `+SKIP` is not run. doctest
        itself is the judge here: it runs each docstring."""
        for lines, runs in (((">>> # TODO: write this test",), False),
                            ((">>>   # TODO", "1"), False),
                            ((">>> # TODO", ">>> # and this", ">>>"), False),
                            (("Prints >>> run()",), False),
                            ((">>> run()  # doctest: +SKIP", "1"), False),
                            ((">>> run()  #doctest: +ELLIPSIS, +SKIP",), False),
                            ((">>> (1,", "...  run())  # doctest: +SKIP"), False),
                            ((">>> run()",), True),
                            ((">>>\trun()",), True),
                            ((">>> run()  # doctest: +ELLIPSIS",), True),
                            ((">>> run('# doctest: +SKIP')",), True),
                            ((">>> run()  # doctest: +SKIP", ">>> run()"), True),
                            ((">>> # the usual case", ">>> run()"), True),
                            ((">>> # the usual case", "... run()", "1"), True),
                            ((">>>", "... run()"), True),
                            ((">>> # one", "...", "... # two", "... run()"), True)):
            doc = "".join(f"    {line}\n" for line in lines)
            ran = []
            examples = doctest.DocTestParser().get_doctest(
                doc, {"run": lambda *args, ran=ran: ran.append(args)}, "x", None, None)
            doctest.DocTestRunner().run(examples, out=lambda text: None)
            self.assertEqual(bool(ran), runs, lines)
            self.assertEqual(
                rules(f"import doctest\ndef test_x():\n    r'''\n{doc}    '''\n"),
                [] if runs else ["empty-test"], lines)


class TestAssertingHelpers(unittest.TestCase):
    """`no-assertion` says "asserts nothing". A test that hands its assertions
    to a helper in the same file asserts plenty."""

    def test_a_function_in_the_same_file(self):
        self.assertEqual(rules(
            "def check(x):\n    assert x > 0\n"
            "def test_x():\n    check(compute())\n"), [])

    def test_a_helper_reached_through_other_helpers(self):
        self.assertEqual(rules(
            "def a(x):\n    b(x)\ndef b(x):\n    a(x)\n    c(x)\n"
            "def c(x):\n    raise AssertionError\n"
            "def test_x():\n    a(compute())\n"), [])

    def test_a_method_of_the_class_or_of_a_base_in_the_file(self):
        base = "class Base:\n    def check(self, x):\n        assert x\n"
        for call in ("self.check(1)", "super().check(1)", "Base.check(self, 1)",
                     "self.addCleanup(self.check, 1)"):
            self.assertEqual(rules(
                base + f"class TestX(Base):\n    def test_x(self):\n        {call}\n"),
                [], call)

    def test_a_mixin_whose_helper_lives_in_the_class_that_uses_it(self):
        self.assertEqual(rules(
            "class TestMixin:\n    def test_x(self):\n        self.check(1)\n"
            "class TestReal(TestMixin):\n"
            "    def check(self, x):\n        assert x\n"), [])

    def test_classes_that_are_each_others_base_do_not_hang_the_run(self):
        self.assertEqual(rules(
            "class TestA(TestB):\n    def test_x(self):\n        self.check(1)\n"
            "class TestB(TestA):\n    pass\n"), ["no-assertion"])

    def test_a_helper_calls_the_method_of_its_own_class(self):
        self.assertEqual(rules(
            "class Other:\n    def inner(self):\n        assert f()\n"
            "class TestX:\n    def inner(self):\n        return f()\n"
            "    def check(self):\n        self.inner()\n"
            "    def test_x(self):\n        self.check()\n"), ["no-assertion"])

    def test_the_nearest_definition_decides(self):
        self.assertEqual(rules(
            "class Base:\n    def check(self, x):\n        assert x\n"
            "class Mid(Base):\n    def check(self, x):\n        return x\n"
            "class TestX(Mid):\n    def test_x(self):\n        self.check(1)\n"),
            ["no-assertion"])

    def test_a_test_that_only_calls_itself_asserts_nothing(self):
        self.assertEqual(rules("def test_x():\n    test_x()\n"), ["no-assertion"])

    def test_a_helper_that_asserts_nothing_does_not_count(self):
        self.assertEqual(rules(
            "def check(x):\n    return x\n"
            "def test_x():\n    check(compute())\n"), ["no-assertion"])
        # the class has its own `check`; the one next door is not called
        self.assertEqual(rules(
            "class Other:\n    def check(self, x):\n        assert x\n"
            "class TestX:\n    def check(self, x):\n        return x\n"
            "    def test_x(self):\n        self.check(1)\n"), ["no-assertion"])

    def test_a_method_of_another_object_is_not_the_helper(self):
        self.assertEqual(rules(
            "class TestX:\n    def check(self):\n        assert 1 == f()\n"
            "    def test_x(self):\n        app.check()\n"), ["no-assertion"])

    def test_an_assertion_under_a_short_name(self):
        for body in ("eq = self.assertEqual\n        eq(f(), 1)",
                     "f().addCallback(self.assertEqual, 1)"):
            self.assertEqual(rules(
                f"class TestX:\n    def test_x(self):\n        {body}\n"), [], body)

    def test_the_line_matchers_pytest_gives_to_plugin_authors(self):
        for name in ("fnmatch_lines", "fnmatch_lines_random", "re_match_lines",
                     "re_match_lines_random", "no_fnmatch_line", "no_re_match_line"):
            self.assertEqual(rules(
                "def test_x(pytester):\n"
                f"    pytester.runpytest().stdout.{name}(['*1 passed*'])\n"), [], name)

    def test_a_test_that_runs_the_one_it_replaces(self):
        checks = "class Checks:\n    def test_x(self, data):\n        {}\n"
        test = ("class TestX(Checks):\n    def test_x(self, data):\n"
                "        super().test_x(data)\n")
        self.assertEqual(rules(checks.format("assert run(data)") + test), [])
        self.assertEqual(rules(checks.format("run(data)") + test), ["no-assertion"])
        # the replaced test is in another file: whether it asserts is not seen here
        self.assertEqual(rules(test), ["no-assertion"])

    def test_a_function_is_not_mistaken_for_a_method_of_the_same_name(self):
        self.assertEqual(rules(
            "def check(x):\n    assert x\n"
            "class TestX(base.Checks):\n    def test_x(self):\n"
            "        self.check(1)\n"), ["no-assertion"])

    def test_a_dead_assertion_beside_a_helper_does_not_fail_the_gate(self):
        findings, _ = analyse_source(
            "def check(x):\n    assert x > 0\n"
            "def test_x():\n    check(compute())\n    assert True\n", "t.py")
        self.assertEqual([(f.rule, f.severity) for f in findings],
                         [("tautology", "low")])


class TestWhatOnlyLooksLikeAnAssertion(unittest.TestCase):
    """A review of the helper rule found empty tests that it called honest: it
    believed any name that begins with `assert`, any helper that was mentioned,
    and any helper that held an assertion, `assert True` included. So a helper has
    to be called, and an assertion that can fail has to run in it."""

    CHECK = "def check(x):\n    assert x\n"

    def judged(self, body, setup=""):
        lines = "".join(f"        {line}\n" for line in body.splitlines())
        findings, _ = analyse_source(
            f"{setup}class TestX(base.Checks):\n    def test_x(self):\n{lines}", "t.py")
        return [(f.rule, f.severity) for f in findings]

    def assert_nothing(self, body, setup=""):
        """The body asserts nothing, so `assert True` beside it still fails the gate."""
        case = setup + body
        self.assertEqual(self.judged(body, setup), [("no-assertion", "medium")], case)
        self.assertEqual(self.judged(body + "\nassert True", setup),
                         [("tautology", "high")], case)

    def assert_honest(self, body, setup=""):
        self.assertEqual(self.judged(body, setup), [], setup + body)

    def test_a_noun_that_begins_with_assert(self):
        for body in ("assertion = build_saml_assertion()\npost('/login', data=assertion)",
                     "r = post('/login')\nlog(r.assertions)",
                     "assert_ok = post('/login').ok\nstore(assert_ok)",
                     "store(settings.assert_mode, self.assertion)"):
            self.assert_nothing(body)

    def test_an_assertion_that_is_not_called(self):
        for body in ("m = run()\nm.assert_called_once", "run(self.assertEqual)",
                     "eq = self.assertEqual\nrun()", "run(self.assertEqual.__name__)"):
            self.assert_nothing(body)

    def test_a_helper_that_is_not_called(self):
        for body in ("marshal.dumps(check.__code__)", "run()\ncheck", "run(check)", "log(f'{check}')",
                     "f = check\nrun()", "run([check])", "run()\nif check is not None:\n    run()",
                     "f = partial(check, run())", "partial()()", "partial(run, check)(1)", "wrap(check)(run())",
                     "run(lambda: check(1))",
                     "todo = (check(x) for x in run())", "f = check\nf = run\nf(1)",
                     "class Fake:\n    def go(self):\n        check(1)\nrun(Fake())"):
            self.assert_nothing(body, self.CHECK)

    def test_a_failure_in_a_thread_does_not_fail_the_test(self):
        self.assert_nothing("Thread(target=check, args=[run()]).start()", self.CHECK)

    def test_the_code_of_another_test_is_only_looked_at(self):
        """CPython's test_marshal.py, `test_many_codeobjects`."""
        self.assert_nothing(
            "count = 5000\ncodes = (TestY.test_y.__code__,) * count\nmarshal.dumps(codes)",
            "class TestY:\n    def test_y(self):\n        assert run()\n")

    def test_a_helper_whose_assertion_cannot_fail(self):
        for lines in ("assert True", "assert (x == 1, 'must be 1')", "assert x is x",
                      "self.assertEqual(2, 2)", "eq = self.assertEqual; eq(2, 2)",
                      "m = Mock(); m(); m.assert_called_once()",
                      "pytest.raises(E)", "self.assertRaises(E)", "self.assertRaisesRegex(E, 'x')",
                      "return x\n    assert x", "raise Done\n    assert x",
                      "for y in x:\n        continue\n        assert y",
                      "while x:\n        break\n        assert x",
                      "if False:\n        assert x", "if 1:\n        run()\n    else:\n        assert x",
                      "try:\n        assert x\n    except AssertionError:\n        pass",
                      "try:\n        assert x\n    except (KeyError, Exception) as e:\n        log(e)",
                      "try:\n        assert x\n    except:\n        return False",
                      "try:\n        assert x\n    except BaseException:\n        log()",
                      "with suppress(AssertionError):\n        assert x"):
            helper = f"def check(x):\n    {lines}\n"
            self.assert_nothing("check(post('/login'))", helper)
            self.assert_nothing("outer(post('/login'))", helper + "def outer(x):\n    check(x)\n")
            if "    assert x" in lines:  # nor when the helper is what is never called
                self.assert_nothing("x = 1\n" + lines.replace("\n    ", "\n").replace(
                    "assert x", "check(x)").replace("assert y", "check(y)"), self.CHECK)

    def test_a_helper_with_an_inner_function_that_nobody_calls(self):
        for inner in ("def inner():\n        assert x", "inner = lambda: self.assertTrue(x)",
                      "class Inner:\n        def go(self):\n            assert x",
                      "def inner():\n        assert x\n    return inner",
                      "async def inner():\n        assert x\n    inner()",
                      "def inner():\n        inner()\n    inner()"):
            self.assert_nothing("check(run())", f"def check(x):\n    {inner}\n")

    def test_a_coroutine_or_a_generator_that_nobody_runs(self):
        """`check(x)` without `await` runs nothing at all, and the test passes."""
        for helper in ("async def check(x):\n    assert x\n", "def check(x):\n    assert x\n    yield\n"):
            self.assert_nothing("check(run())", helper)
            self.assert_nothing("todo = [check(run())]", helper)
            self.assert_nothing("run(check(run()))", helper)

    def test_a_helper_whose_names_only_look_like_assertions(self):
        """`assert_ok` is judged by what it does when it is in the same file."""
        for line in ("post('/login', data=assertion_for(x))", "log(x.assertions())", "x.fail()",
                     "alarm.raises(x)", "assert_type(x, int)", "eq_(x, 1)", "assert_ok(x)"):
            self.assert_nothing("check(run())",
                                f"def assert_ok(x):\n    return x\ndef check(x):\n    {line}\n")
        self.assert_nothing("self._assert_path(run())", "class Checks:\n"
                            "    def _assert_path(self, x):\n        eq_(x, 1)\n")

    def test_a_helper_that_is_handed_a_mock(self):
        """The rule `mock-only`, with the last line moved into a helper."""
        for helper in ("m.assert_called_once()", "assert m.called"):
            helper = f"def check(m):\n    {helper}\n"
            self.assert_nothing("m = Mock()\nm(1)\ncheck(m)", helper)
            self.assert_nothing("outer()", helper + "def outer():\n    m = Mock()\n    m(1)\n    check(m)\n")
            self.assert_honest("m = Mock()\nrun(m)\ncheck(m)", helper)

    def test_a_helper_from_another_file(self):
        """It may assert or not. This file does not show it, and the finding says so."""
        for setup in ("from checks import check\n", self.CHECK + "from checks import check\n",
                      self.CHECK + "import checks as check\n", self.CHECK + "check = build()\n",
                      "class A(B if C else D):\n    pass\n"):
            self.assert_nothing("check(run())", setup)
        for body in ("self.check(run())", "super().check(run())", "super().test_x()"):
            for name in ("Next", "Checks"):  # the base is `base.Checks`, not this one
                self.assert_nothing(body, self.CHECK + f"class {name}:\n"
                                    "    def check(self, x):\n        assert x\n"
                                    "    def test_x(self):\n        assert run()\n")
        findings, _ = analyse_source("def test_x():\n    check(run())\n", "t.py")
        self.assertIn("unless code from another file asserts for it", findings[0].detail)

    def test_a_name_the_test_binds_itself_is_not_the_helper(self):
        for body in ("def check(x):\n    return x\ncheck(run())", "from app import check\ncheck(run())",
                     "def go(check):\n    check(1)\ngo(run())", "check = build()\ncheck(1)",
                     "import app as check\ncheck(run())",
                     "import check.fast\ncheck(run())", "for check in run():\n    check(1)",
                     "try:\n    run()\nexcept E as check:\n    check(1)",
                     "match run():\n    case [check]:\n        check(1)"):
            self.assert_nothing(body, self.CHECK)

    def test_a_helper_that_calls_itself(self):
        self.assert_nothing("a(run())", "def a(x):\n    b(x)\ndef b(x):\n    a(x)\n")

    def test_what_is_really_called_counts(self):
        for name in ("check", "self.assertTrue", "assert_equal", "tm.assert_equal"):
            for body in (f"f = {name}\nf(run())", f"f = partial({name}, 1)\nf(run())",
                         f"run().addCallback({name}, 1)", f"self.addCleanup({name}, run())",
                         f"run().addCallbacks(log, {name})",
                         f"f = lambda x: {name}(x)\nf(run())"):
                self.assert_honest(body, self.CHECK)
        for body in ("eq = self.assertEqual\neq(2, 2)\neq(run(), 1)\neq(3, 3)",
                     "[check(x) for x in run()]", "def go():\n    check(run())\ngo()",
                     "run().addCallback(lambda x: check(x))", "if quick():\n    return\ncheck(run())",
                     "try:\n    check(run())\nexcept KeyError:\n    pass",
                     "try:\n    check(run())\nexcept Exception:\n    log()\n    raise",
                     "try:\n    run()\nexcept Exception as e:\n    check(e)",
                     "with suppress(KeyError):\n    check(run())", "with lock:\n    check(run())",
                     "with timer(Exception):\n    check(run())", "check({**run()})"):
            self.assert_honest(body, self.CHECK)

    def test_a_coroutine_or_a_generator_that_is_run(self):
        helper = "async def check(x):\n    assert x\n"
        for body in ("await check(run())", "asyncio.run(check(run()))",
                     "self.loop.run_until_complete(check(run()))",
                     "async def main():\n    await check(run())\nasyncio.run(main())"):
            self.assert_honest(body, helper)
        helper = "@contextmanager\ndef check(x):\n    yield\n    assert x\n"
        for body in ("with check(run()):\n    run()", "for _ in check(run()):\n    run()",
                     "yield from check(run())"):
            self.assert_honest(body, helper)

    def test_a_helper_that_can_fail(self):
        for line in ("assert True; assert x", "assert False, 'unreachable'", "self.fail(x)",
                     "raise AssertionError(x)", "with pytest.raises(E): x()", "self.assertRaises(E, x)",
                     "with self.assertRaises(E): x()", "pytest.raises(E, x)",
                     "np.testing.assert_equal(x, 1)",
                     "x.stdout.fnmatch_lines(['*ok*'])", "assert list(y for y in x)",
                     "def inner():\n        yield x\n    assert list(inner())",
                     "def inner(): assert x\n    inner()",
                     "def inner():\n        inner()\n        assert x\n    inner()", "return assert_equal(x, 1)"):
            self.assert_honest("check(run())", f"app.debug = True\ndef check(x):\n    {line}\n")

    def test_a_class_inside_another_function_is_not_the_one_called(self):
        self.assert_nothing("Checks().check(run())", "def other():\n    class Checks:\n"
                            "        def check(self, x):\n            assert x\n")

    def test_a_method_may_call_the_function_of_its_own_name(self):
        self.assert_honest("Checks().check(run())", self.CHECK + "class Checks:\n"
                           "    def check(self, x):\n        check(x)\n")

    def test_a_method_of_a_class_in_the_test_does_not_hide_the_helper(self):
        self.assert_honest("class Fake:\n    def check(self):\n        return 1\ncheck(Fake())",
                           self.CHECK)

    def test_a_helper_too_deep_to_read_proves_nothing(self):
        """And it does not take the rest of the file with it."""
        report = analyse_file(
            f"def check(a):\n    assert {'a + ' * 1200}a\n" + self.CHECK.replace("check", "ok")
            + "def test_x():\n    check(run())\ndef test_y():\n    ok(run())\n", "t.py")
        self.assertEqual([(f.test, f.rule) for f in report.findings], [("test_x", "no-assertion")])
        self.assertEqual(report.too_deep, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
