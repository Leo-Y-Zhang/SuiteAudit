# SuiteAudit

Find the tests that cannot fail.

A test suite goes green. That is evidence of nothing until you know the tests
were capable of going red. SuiteAudit reads a suite and reports the tests that
could not have failed whatever the code did — and it does it from the syntax
tree, in milliseconds, without running anything.

This test is green whatever `checkout` returns:

```python
from shop import checkout


def test_total():
    total = checkout(["tea", "milk"])
    assert total is total
```

```
$ suiteaudit check .
  severity  rule          location                           why
  --------- ------------- ---------------------------------- ------------------------------
  high      tautology     test_checkout.py:6                 a name is compared to itself with `is`; identity is reflexive by definition
                                                             total is total

  1 of 1 tests carry a finding (0.0% clean)
  VERDICT: FAIL - 1 test(s) cannot fail for any reason to do with the code under test
```

## Why now

84% of developers use or plan to use AI coding tools, and 51% of professional
developers use them daily.[^so] Only 3.1% highly trust the output.

They are right not to. Veracode tested over 100 models on 80 coding tasks across
four languages and found **45% of the generated code introduced a known security
flaw** — a rate that has not improved as the models have.[^vc] A comparison of
over 500,000 Python and Java samples found LLM-written code simpler and more
repetitive than human-written code, but carrying **more high-risk
vulnerabilities**.[^cc]

The assistant also wrote the tests. That is the part nobody is checking. A
machine optimising for a green suite learns the cheapest route to green, and the
cheapest route is a mock asserting on itself.

[^so]: [Stack Overflow Developer Survey 2025 — AI](https://survey.stackoverflow.co/2025/ai), n = 33,662.
[^vc]: [Veracode, *2025 GenAI Code Security Report*](https://www.veracode.com/blog/ai-generated-code-security-risks/).
[^cc]: Cotroneo, Improta & Liguori, [*Human-Written vs. AI-Generated Code: A Large-Scale Study of Defects, Vulnerabilities, and Complexity*](https://arxiv.org/abs/2508.21634), arXiv:2508.21634, 2025.

## What it finds

| rule | severity | what it means |
|---|---|---|
| `empty-test` | high, or low under a decorator the tool does not know | body is empty or a docstring; always passes |
| `tautology` | high, or low beside real assertions | `assert True`, `assertEqual(2, 2)`, `assert x is x`, `assert (x == 1, "msg")`; never `assert False`, which is a fail-marker |
| `mock-only` | high | every assertion inspects a mock the test itself built, and nothing but mocks and builtins is called; no production code runs |
| `no-assertion` | medium, or low when it names a helper or a line matcher of pytest | runs code but asserts nothing itself, so it only catches crashes unless a helper asserts for it |

**A helper that asserts.** When the test calls a function of the same file that
holds an assertion, `no-assertion` becomes a low note that names the function and
its line. It never goes away, and it never softens a high finding: whether that
assertion runs, and can fail, is for the reader to see. The tool does not guess
about it, and what happened when it did is told under the third measurement below.

**A docstring with `>>>` examples** is a test only where something hands it to
doctest: `load_tests` under unittest, or `pytest --doctest-modules`. Plain pytest
passes it unread. So it is reported, and the finding says this.

`mock-only` is the one that matters. It is the characteristic shape of a
generated test: construct a double, assert the double was called, go green.
No change to the system can break it.

`assert x == x` is deliberately not a tautology here. Equality calls `__eq__`,
which is user code and can be false (float NaN is not equal to itself), and a
project that generates `__eq__` tests exactly that. See "The release candidate
found two more" below.

## Use

```
pip install suiteaudit

suiteaudit check .              # audit a project
suiteaudit check tests/ lib/    # several paths, one verdict
suiteaudit check . --json       # machine-readable, for CI
suiteaudit check . --exclude 'fixtures/*'   # leave out example or fixture test files
suiteaudit explain mock-only    # what a rule means and when to ignore it
suiteaudit verify               # run the tool against itself (source checkout)
```

No dependencies — it has to install in someone else's CI on the first try.

### Exit codes

| exit | when |
|---|---|
| 0 | `PASS`, or `WARN` (medium and low findings only, or a test file that does not parse or is nested too deeply to be read) unless `--fail-on any` |
| 1 | `FAIL` (a high-severity finding), or `NO DATA` (nothing was checked) |
| 2 | usage error, including a path that does not exist |

`--fail-on never` exits 0 whatever the verdict and just reports. `NO DATA` fails by default
on purpose: a gate that passes because it found nothing to check is the
failure mode this tool exists to name.

### Setting a finding aside

```python
def test_collaborator_contract():  # suiteaudit: ignore[mock-only]
    ...
```

The comment goes on the test's `def` line or on the flagged line, and takes a
rule name, a comma-separated list, or nothing (every rule). It may follow
another tool's pragma in the same comment (`# noqa: B011  # suiteaudit:
ignore[tautology]`). Set-aside findings
are counted and listed in the report and in the JSON (`suppressed_count`,
`suppressed`), never silently dropped, and no suppression can turn `NO DATA`
into `PASS`.

### pre-commit

```yaml
repos:
  - repo: https://github.com/Leo-Y-Zhang/SuiteAudit
    rev: v0.1.2
    hooks:
      - id: suiteaudit
```

Only the changed test files are passed to the hook. A changed file that is named
like a test module but holds no tests (a `test_utils.py` of helpers) is
`NO DATA` and stops the commit; leave it out with pre-commit's own `exclude:`.

### GitHub Actions

```yaml
- uses: Leo-Y-Zhang/SuiteAudit@v0.1.2
  with:
    path: tests          # default: .
    fail-on: high        # high (default), any, never
    exclude: "fixtures/*"   # optional: globs to leave out, space-separated
```

## What it does not claim

A test with no finding has **not** been shown to work. It has been shown not to
be obviously incapable of failing. That is a weaker claim and the distinction is
the whole point: mutation testing answers the stronger question, at roughly the
cost of running your suite once per mutant, which is why almost nobody runs it.

This is the cheap check, on everything, first. The expensive one belongs
afterwards, on whatever still looks suspicious.

A run that parsed nothing reports `NO DATA`, never `PASS`. An empty result and a
clean result look identical otherwise, and that is exactly how a broken checker
goes unnoticed for months.

Pointed at a directory, it opens the files pytest collects by default:
`test_*.py` and `*_test.py`. A Django-style `tests.py` is not opened unless it
is named on the command line (`suiteaudit check app/tests.py`).

## The first real run found a bug in this tool

Pointed at three numeric codebases, it reported their tests as assertion-free.
They were not: they used `np.testing.assert_allclose` and `assert_array_equal`,
and the detector only knew unittest's assertion names — so numpy's entire
assertion family read as "not an assertion".

That is the failure mode that kills tools like this. A checker that cries wolf
gets switched off, and a switched-off checker finds nothing. Any callable named
`assert*` now counts, and four regression tests pin it.

Recorded here rather than quietly fixed, because a tool arguing that green
suites are weak evidence should be willing to say when its own output was wrong.

## The release candidate found two more

Before the first release, the tool was run against the test suites of three
popular Python projects: 1,552 tests. It reported 31 high-severity findings and
failed two of the three gates. Reading every flagged line, **30 of the 31 were
false positives**, from two rules:

- `tautology` flagged `C(1) == C(1)`, `hash(a) == hash(a)`, `i == i` and their
  relatives (26 findings, one project). Every one tests the project's own
  `__eq__` or `__hash__`. The rule now stops at what the language guarantees:
  constants, and `x is x`.
- `mock-only` flagged a test that patched a collaborator, **called the real
  function**, and then asserted the collaborator was used (a contract test).
  The rule looked only at the assertions. It now also requires that nothing
  except mocks, mock factories, assertion helpers and builtins was called.

The one true positive was a test whose body was a docstring. That is what
`empty-test` is for, and it stays flagged. The details are in
[CHANGELOG.md](https://github.com/Leo-Y-Zhang/SuiteAudit/blob/main/CHANGELOG.md); the regression tests for every shape above are
in `tests/test_detectors.py`.

The same three suites after the fix, as printed by `python tools/case_study.py`
(it re-clones the pinned commits and re-measures, so the table can be checked
rather than believed):

| suite | commit | tests | findings | high | medium | low | verdict |
|---|---|---|---|---|---|---|---|
| psf/requests | `dae7ef6` | 347 | 10 | 0 | 10 | 0 | WARN |
| pallets/click | `36baa15` | 538 | 3 | 0 | 3 | 0 | WARN |
| python-attrs/attrs | `8f76777` | 667 | 46 | 1 | 44 | 1 | FAIL |

Every remaining medium finding is `no-assertion` (a test that only catches
crashes). The one high finding is the docstring-only test. The one low finding
is `assert e1 is e1` inside a test that goes on to make real assertions: a dead
assertion, reported as such, and not a reason to fail a gate.

## The second measurement found four more

Passing three suites is a small sample, so before tagging the release the tool
was run against eight more: flask, httpx, rich, pydantic, pytest, django, black
and urllib3, **18,107 tests**. It reported 36 high findings. Reading every one:

- **13 `tautology` findings were fail-markers.** `assert False, "did not
  raise"` in an `else:` branch, `assert 0` behind an exhausted `if/elif`, and
  `assert False` inside a `__repr__` that must never be called. A constant
  assertion that is false is the opposite of a tautology: reaching it *is* the
  failure, so the test can fail. The rule now evaluates the constant (with
  Python's own folding, never `eval`) and reports only the true ones.
- **1 `mock-only` finding was an HTTP request.** `response = httpx.patch(url)`
  matched the factory name `patch`. A factory name reached through an
  attribute now counts only when the object it hangs off is the mock library
  (`mock.patch`, `unittest.mock.MagicMock`, pytest-mock's `mocker.patch`).
- **1 `empty-test` finding was not a test.** A plain helper class in Django's
  suite carries a method called `test_method` as fixture data. Neither pytest
  nor unittest would collect it, and now neither does this tool: methods count
  only in classes a runner would collect (`Test*`, `*Tests`, `*TestCase`, or
  a subclass of something with `Test` in its name, in this file or by name).
- **1 `empty-test` finding sat under a decorator that runs the test.** Django's
  `@test_mutation(raises=False)` wraps an empty body and does the asserting.
  An empty body under a decorator the tool does not know is now low severity,
  because the line alone cannot decide it.
- **20 were true by the rule's definition, and 18 of them were fixture files:**
  pytest keeps deliberately empty example tests under `testing/example_scripts/`
  for its own collection tests. That is what `--exclude` is for, and it was
  added for this. The other two stay flagged: Django tests that are empty on
  purpose so that a class's `setUpClass` runs. Their comments say so, and
  `# suiteaudit: ignore[empty-test]` is the honest way to say it to the tool.

The eight suites after the fix, as printed by `python tools/case_study.py`
(the first three suites are re-measured by the same script and are unchanged):

| suite | commit | tests | findings | high | medium | low | verdict |
|---|---|---|---|---|---|---|---|
| pallets/flask | `d318b68` | 372 | 10 | 0 | 2 | 8 | WARN |
| encode/httpx | `b5addb6` | 539 | 2 | 0 | 2 | 0 | WARN |
| Textualize/rich | `9d8f9a3` | 694 | 10 | 0 | 10 | 0 | WARN |
| pydantic/pydantic | `2261ae1` | 2799 | 104 | 0 | 93 | 11 | WARN |
| pytest-dev/pytest (excluding example_scripts/*) | `431f3e1` | 2741 | 499 | 0 | 29 | 470 | WARN |
| django/django | `177fb98` | 9745 | 423 | 2 | 268 | 153 | FAIL |
| psf/black | `20622e1` | 259 | 25 | 0 | 12 | 13 | WARN |
| urllib3/urllib3 | `278d98d` | 883 | 55 | 0 | 37 | 18 | WARN |

Every medium finding is `no-assertion`. The two high findings are the two
deliberately empty Django tests. One low finding is the decorated Django test; the
others are `no-assertion` with the name of what may assert for the test. Across all
eleven suites, 19,584 tests, every high finding that remains can be confirmed by
reading the flagged line.

The Django row covers the 628 files the tool opens. The suite has 218 more,
nearly all named `tests.py` and holding 8,143 tests, which it does not open on
its own (see "What it does not claim").

The pydantic row is one finding lower than 0.1.0 prints (105): a test that says
`raise AssertionError(...)` was reported as asserting nothing. The pytest row was
500 in 0.1.0; 470 of its 499 are low notes now, see the third measurement.

## The third measurement took two rules back

CPython's own test suite and the one of pandas, **53,828 tests**. The published
0.1.2 reports 155 high, 5,427 medium and 171 low findings in the first, and 10,
1,029 and 3 in the second. Reading them showed two kinds of false alarm.

**104 of the 119 high `empty-test` findings in CPython are doctests.** A function
whose body is a docstring with `>>>` examples is a test when doctest runs it, and
CPython's files say so in `load_tests`. A rule that read this from the file cleared 91
of them. A review broke it with a `load_tests` that returns early, with `>>> assert
True, compute(1)`, and with the plain fact that pytest ignores `load_tests` and passes
a wrong example. So the 104 are reported, and each finding says when its examples run.

**`no-assertion` said "asserts nothing" about tests that end in
`self.check(got)`.** The first repair called a test honest when a helper in the same
file asserts. A review broke it with `assert True` in the helper. The second repair
wanted proof that an assertion that can fail runs there, in some 330 lines, and it was
broken by `check(True)`, by a switch that is off, by a decorator, by a second
`check` further down and by dozens more. So the rule was taken back. Such a test
is still reported, as a low note with the helper's name and line, and one look
there decides what the tool cannot.

The same holds for pytest's way to assert about a run,
`result.stdout.fnmatch_lines([...])`: `["*"]` matches every output. 470 of the 499
findings in pytest's own suite are low notes that name such a call or a helper.

Both suites as printed by `python tools/case_study.py third` under Python 3.13. It cannot
parse 9 of CPython's 849 files, most of them written in newer syntax, so their tests
are not in the first row. The report lists them.

| suite | commit | tests | findings | high | medium | low | verdict |
|---|---|---|---|---|---|---|---|
| python/cpython | `b3fb635` | 30365 | 5753 | 155 | 1928 | 3670 | FAIL |
| pandas-dev/pandas | `ca0c74c` | 23463 | 1042 | 10 | 729 | 303 | FAIL |

All ten high findings in pandas are tests with an empty body, green whatever
the code does. Most are placeholders like this one, and a few switch off
an inherited test on purpose:

```python
def test_replace_limit(self):
    # TODO
    pass
```

Most of the 155 in CPython show a boundary of the tool: the 104 doctests, and 32 that
check the language itself (`assertEqual(7 // 2, 3)`). In the one project where the
language is the code under test, that is a real test. Two more, in `test_socket.py`,
are the server's half of a test whose client half does the checking.

Many medium findings belong to honest tests as well: their helper is imported, or
they run a test of a base class in another file, as the extension arrays of pandas
do. These rules are in the source and not yet in a release.

[PRINCIPLES.md](https://github.com/Leo-Y-Zhang/SuiteAudit/blob/main/PRINCIPLES.md) is one page with the promises, the rules of the code and
what could go wrong.

## Layout

| file | purpose |
|---|---|
| `src/suiteaudit/detectors.py` | the four rules and the suppression comments, AST-only |
| `src/suiteaudit/audit.py` | project walk, verdict, JSON report |
| `src/suiteaudit/__main__.py` | CLI |
| `tests/test_detectors.py` | detection cases, and the false-positive guards |
| `tests/test_audit.py` | the walk and the verdict: unparseable files, several paths, suppression |
| `tests/test_cli.py` | the exit-code contract |
| `action.yml`, `.pre-commit-hooks.yaml` | the GitHub Action and the pre-commit hook |
| `.github/workflows/release.yml` | tag-driven build, check and publish to PyPI (trusted publishing) |

Roughly half the test suite asserts that honest tests are **not** flagged.
That ratio is deliberate.

## Licence

Apache-2.0. Use it, fork it, ship it inside a commercial product — the licence
asks for attribution and nothing else, and section 3 grants you a patent licence
for it explicitly.

Contributions are taken under the [DCO](https://developercertificate.org/) —
`git commit -s`. See [CONTRIBUTING.md](https://github.com/Leo-Y-Zhang/SuiteAudit/blob/main/CONTRIBUTING.md) for the bar a new rule
has to clear.
