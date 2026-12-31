# Changelog

All notable changes to SuiteAudit are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed

- The tests can be run from the source package (sdist). Three of them failed there,
  because files that they read, such as `action.yml` and `tools/`, were not in it.

## [0.1.3] - 2026-12-31

Found by running 0.1.2 on CPython's own suite and on pandas, 53,828 tests.

### Changed

- `no-assertion` said "asserts nothing" about tests that leave it to a helper. When
  the test calls a function of the same file that holds an assertion, the finding
  is now a low note that names the function and its line. It does not go away, and
  a dead `assert True` beside such a helper still fails the run: whether the
  assertion in the helper runs and can fail, the tool does not judge.
- The same low note names one of pytest's line matchers
  (`result.stdout.fnmatch_lines([...])`), which assert what a run printed.
- An `empty-test` finding on a docstring with `>>>` examples says that they run only
  where something hands them to doctest, which plain pytest does not do.
- A test that holds a number of more than 4,300 digits took the findings of its whole
  file away, because Python refuses to print one, and the run could pass. The number
  is no longer printed and the findings stay.
- The text of a `no-assertion` finding says that code from another file, which the
  tool does not read, may assert.
- `tools/case_study.py` measures CPython and pandas as well, and prints the medium
  findings in a column of their own.

## [0.1.2] - 2026-12-25

### Fixed

- `assert a + a + ...` with a thousand terms, and other very deep nesting, ended
  the run with a traceback and left every other file unchecked. Such a test is now
  listed as too deep to read and the rest of its file is still checked; a file too
  deep for Python's own parser is listed as a whole. The verdict is `WARN` at best,
  or `NO DATA` when nothing else was there.
- A test file with `# coding: rot13`, `zlib` or `undefined` ended the run with a
  traceback. Python refuses such a file; it is now listed as one that was not
  read, and the other files are checked. When no file could be read, the verdict
  says so instead of "no test files were found".
- In a file whose lines end in a bare carriage return, an encoding declared on the
  second line was not seen. A file that Python refuses, or one where UTF-7 hides an
  `assert True`, passed. Line ends are now read the way Python reads them.
- A report that quotes a letter the console lacks (Cyrillic in a Windows pipe) ended
  with a traceback. The letter is now printed escaped.
- The GitHub Action takes `actions/setup-python` at a fixed commit instead of a tag
  that can be moved.

## [0.1.1] - 2026-12-22

Found by auditing 0.1.0 against its own README. The first four are honest tests
that were reported, most of them at high severity.

### Fixed

- `mock-only` looked only for calls when it decided that no production code ran.
  A property set on a fixture (`widget.value = 3`), `store["k"] = 1`,
  `len(store)`, `for _ in stream`, `await task`, `with pool:`, an operator, a
  module imported in the body, and `Mock(wraps=parse)` all run it without one,
  and a test built on any of them was reported as exercising nothing. The rule
  now says nothing when an object from outside the test is used in any way but
  being handed to a mock.
- `mock-only` took any bare `patch(...)`, `fake(...)` or `stub(...)` for the mock
  library's, also when the file imports `patch` from httpx or defines `fake`
  itself. The file's own imports and definitions now decide.
- `empty-test` reported a placeholder under `@pytest.mark.skip` or
  `@unittest.skip(...)` as one that "always passes". It reports as skipped, and
  marking it so is what `explain empty-test` recommends. The conditional forms
  (`skipif`, `skipIf`, `skipUnless`) are still reported.
- `raise AssertionError(...)` counts as an assertion. Without it a real test was
  reported as `no-assertion`, and one with a dead `assert True` in its other
  branch as a high `tautology`.
- `suiteaudit check tests tset` dropped the path that does not exist and passed on
  the other one. It is now a usage error (exit 2).
- A run in which a test file did not parse could end in `PASS`. It is `WARN` now,
  with the number of files that were not checked, so `--fail-on any` stops it.
- With several directories, two files of the same name were reported as one place
  and counted as one test. The location now starts with the path it was found
  under.
- The `FAIL` line counted findings and called them tests; the `PASS` line said that
  every test carries an assertion that depends on the system under test, which the
  tool does not establish. Both now say what was measured.
- The action let the shell expand the `exclude` globs, so `exclude: "test_gen_*.py"`
  turned into the names of matching files at the repository root and stopped
  excluding the others.

### Documentation

- The README states which files are opened (`test_*.py`, `*_test.py`) and that a
  Django-style `tests.py` is not, and that the Django measurement leaves 218 such
  files out. The hook's comment said it could not report `NO DATA`; it can, on a
  changed file that is named like a test module and holds no tests.

## [0.1.0] - 2026-12-17

The first release. Before tagging it, the release candidate was run against the
test suites of three popular Python projects (1,552 tests). It reported 31
high-severity findings and failed two of the three gates. On reading every
flagged line, 30 of the 31 were false positives. That is the failure mode this
project says is worse than a miss, so the two rules responsible were narrowed
and the release was held until they were.

A second measurement against eight more suites (flask, httpx, rich, pydantic,
pytest, django, black, urllib3; 18,107 tests) then found four more shapes that
were flagged wrongly, in 16 of 36 high findings, and the release was held again
until those were fixed. The remaining 20 are empty tests by the rule's
definition: 18 are pytest's own example fixtures (left out with the new
`--exclude`), 2 are Django tests that are empty on purpose so that a
`setUpClass` runs.

### Changed

- `tautology` no longer flags `x == x`, `assertEqual(x, x)`, `C(1) == C(1)`,
  `hash(a) == hash(a)` or `list(k) == list(k)`. Equality calls `__eq__`, which
  is user code: float NaN is not equal to itself, and a project that generates
  `__eq__` tests exactly that reflexivity (26 of the 30 false positives). The
  rule now stops at what the language guarantees: constant expressions, and a
  bare name compared to itself with `is` (`assert x is x`, `assertIs(x, x)`).
- `tautology` is high severity only when every assertion in the test is a
  tautology, since only then can the test not fail. A dead `assert True`
  beside real assertions is reported at low severity and no longer fails the
  gate (it did, on `assert e1 is e1` in a test that went on to make real
  assertions).
- The `WARN` reason now covers low findings as well as `no-assertion`.
- `mock-only` now also requires that the test body calls nothing except mocks,
  mock factories, assertion helpers and plain builtins. A test that hands a
  mock to the system under test and then asserts the collaborator was called
  is a contract test; the previous rule looked only at the assertions and
  flagged one such test in a popular HTTP library.
- `tautology` no longer flags a constant assertion that is false. `assert
  False, "did not raise"` and `assert 0` are fail-markers: reaching the line
  is the failure, so a test that carries one can fail (13 findings across
  rich, pydantic and pytest). The rule now folds the constant itself, never
  through `eval`, and reports only the true ones; an expression that would
  cost real work to fold (`2 ** 10 ** 9`) is left undecided and unreported.
  `assertEqual(2, 3)`, `assertTrue(False)` and their relatives are treated
  the same way.
- `mock-only` no longer takes `httpx.patch(url)` for `mock.patch`. A factory
  name reached through an attribute counts only when the object it hangs off
  is the mock library: `mock`, `unittest.mock`, pytest-mock's `mocker`, or
  whatever name the file imported it under.
- Methods are collected as tests only from classes a test runner would
  collect: `Test*`, `*Test`, `*Tests`, `*TestCase`, or a subclass of a base
  with `Test` in its name (by name, or a class in the same file that is itself
  a test class). A plain helper class with a `test_method` used as fixture
  data in Django's suite is no longer reported. A base imported from
  elsewhere under a name without `Test` in it is not recognised, and its
  methods are missed rather than guessed at.
- `empty-test` is low severity instead of high when the empty body sits
  under a decorator the tool does not know (`@test_mutation(raises=False)` in
  Django wraps the whole test). Markers, skips, patches and settings
  overrides are known and do not lower it.

### Added

- `suiteaudit check --exclude GLOB` (repeatable) leaves out files whose path
  relative to the audited root matches the glob; the action has an `exclude`
  input for the same. Added for pytest's own suite, which keeps deliberately
  empty example tests under `testing/example_scripts/` as fixtures.
- `tools/case_study.py` now re-measures both the three original suites and
  the eight of the second measurement, and prints both README tables.
- `# suiteaudit: ignore[rule]` (or `# suiteaudit: ignore`) on a test's `def`
  line or on the flagged line sets that finding aside. Set-aside findings are
  counted and listed in the report and the JSON (`suppressed_count`,
  `suppressed`); they never enter the verdict, and no suppression can turn
  NO DATA into PASS.
- `suiteaudit check` accepts several paths and merges them into one verdict,
  so pre-commit can pass it the changed test files.
- `suiteaudit --version`.
- `.pre-commit-hooks.yaml`, so the tool can be used as a pre-commit hook.
- `action.yml`, so the tool can be used as a GitHub Action.
- A release workflow that publishes to PyPI with trusted publishing.
- Tests for the project walk and the command line (the exit-code contract).
- `tautology` reports `assert (x == 1, "msg")`: the parentheses make the
  assertion a non-empty tuple, which is always true. `assert (x == 1), "msg"`
  is not reported, nor a tuple that may be empty (`(*xs,)`).

### Fixed

- A test file that was not UTF-8 crashed the whole run with a traceback.
  It is now recorded under `unparsed`, like a syntax error, and the other
  files are still checked. Source containing null bytes is handled the same
  way.
- `suiteaudit verify` from a wheel install raised `ImportError`; it now says
  that it needs a source checkout and exits 2.
- Four regression tests sat below the `if __name__ == "__main__"` guard in the
  test module and were skipped when the file was run directly.
- A test file saved with a UTF-8 byte order mark, or declaring its encoding
  with a PEP 263 comment (`# -*- coding: latin-1 -*-`), was reported as
  unparsed and left unchecked, though Python runs both. Files are now decoded
  the way the interpreter decodes them.
- `# suiteaudit: ignore` was honoured only at the start of a comment, so on a
  line that also carried another tool's pragma (`# noqa: B011  # suiteaudit:
  ignore[tautology]`) it was silently ignored and the finding stood.
- A pytest fixture named like a test (`@pytest.fixture def test_client():`)
  was counted as a test and reported as `no-assertion`. pytest does not
  collect it, and neither does this tool now. In the README's measurement
  this removes one false `no-assertion` from pytest's suite
  (`TestClassicOutputStyle.test_files`); no other suite changes.
- A class that opts out of pytest collection with `__test__ = False` had its
  methods reported as tests.
- Test classes nested in a plain test class (`class TestOuter: class
  TestInner:`), which pytest collects, were skipped: their tests were neither
  counted nor checked. They are now reported as `TestOuter.TestInner.test_x`.
  Classes nested in a `unittest.TestCase`, which no runner collects, are
  still left out.
- A test whose body only skips (`pytest.skip(...)`, `self.skipTest(...)`,
  `pytest.xfail(...)`, `raise SkipTest`) was reported as `no-assertion`,
  though a runner reports it as skipped and `explain empty-test` recommends
  exactly that for a placeholder.

### Not fixed, on purpose

- The remaining true positive from the release-candidate run (a test whose
  body is a docstring and nothing else) is exactly what `empty-test` exists
  for. It stays flagged.
- Two Django tests whose bodies are empty on purpose, so that a mixin's
  `setUpClass` runs, stay flagged as `empty-test`. Their comments say what
  they are for; `# suiteaudit: ignore[empty-test]` says it to the tool.
- pytest's `no-assertion` count is high (500) because its tests check results
  with `result.stdout.fnmatch_lines(...)`, a helper that raises but is not
  named like an assertion. That is a medium finding by design and does not
  fail the gate; recognising project-specific assertion helpers is a
  configuration feature for a later release.

[0.1.3]: https://github.com/Leo-Y-Zhang/SuiteAudit/releases/tag/v0.1.3
[0.1.2]: https://github.com/Leo-Y-Zhang/SuiteAudit/releases/tag/v0.1.2
[0.1.1]: https://github.com/Leo-Y-Zhang/SuiteAudit/releases/tag/v0.1.1
[0.1.0]: https://github.com/Leo-Y-Zhang/SuiteAudit/releases/tag/v0.1.0
