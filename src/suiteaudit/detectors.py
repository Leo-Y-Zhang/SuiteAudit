# SPDX-License-Identifier: Apache-2.0
"""Find tests that cannot fail.

Mutation testing answers this properly but pays for the answer by running the
suite once per mutant, which is why almost nobody runs it. Most lying tests do
not need that: they can be identified from the syntax tree alone, in
milliseconds, because the reason they cannot fail is written down in them.

The four shapes below cover the failure modes that matter, and the third is the
one that matters most in 2026: a test that builds a mock, hands it to nothing,
and then asserts on the mock. It exercises no system code at all. Assistants
produce this constantly, because a passing test is the reward signal and a mock
always passes.

Every detector here is written to be quiet rather than thorough. A linter that
cries wolf gets switched off, and a switched-off linter finds nothing, so where
a construct is ambiguous the rule is to say nothing.
"""
from __future__ import annotations

import ast
import builtins
import functools
import io
import operator
import os
import re
import tokenize
from dataclasses import dataclass, field, replace

# Names that construct a test double. Matching on the constructor rather than
# on a naming convention: `client = MagicMock()` is a mock whatever it is
# called, and a variable called `mock_total` holding a real integer is not.
MOCK_FACTORIES = frozenset({
    "Mock", "MagicMock", "AsyncMock", "NonCallableMock", "NonCallableMagicMock",
    "create_autospec", "patch", "mock_open", "sentinel", "PropertyMock",
    "stub", "fake", "Spy", "Stub", "Fake",
})

# Attributes of `patch` that still construct a double: `patch.object(...)`,
# `patch.dict(...)`, `patch.multiple(...)`.
PATCH_VARIANTS = frozenset({"object", "dict", "multiple"})

# Objects whose attributes are the mock library's own: `mock.patch`,
# `unittest.mock.MagicMock`, and pytest-mock's `mocker.patch`. A factory name
# hanging off anything else is NOT a mock -- `httpx.patch(url)` and
# `requests.patch(url)` are HTTP requests, and the second measurement of the
# 0.1.0 candidate flagged one of them as a mock. Extended per file by the
# imports it actually makes (see `mock_context`).
DEFAULT_MOCK_ROOTS = frozenset({"mock", "mocker", "unittest"})
MOCK_MODULES = frozenset({"mock", "unittest.mock"})

# Decorators that cannot turn an empty body into a test that fails: markers,
# skips, patches and settings overrides. A decorator NOT in this set may run
# the real test around the empty body -- Django's `@test_mutation(raises=False)`
# does exactly that -- so an empty body under one is reported at low severity,
# because the line alone cannot decide it.
INERT_DECORATORS = frozenset({
    "mark", "skip", "skipIf", "skipUnless", "expectedFailure", "parametrize",
    "usefixtures", "patch", "override_settings", "modify_settings",
    "staticmethod", "classmethod", "filterwarnings", "ignore_warnings",
})

# Assertion helpers that carry a real expectation about behaviour.
UNITTEST_ASSERTIONS = frozenset({
    "assertEqual", "assertNotEqual", "assertTrue", "assertFalse", "assertIs",
    "assertIsNot", "assertIsNone", "assertIsNotNone", "assertIn", "assertNotIn",
    "assertIsInstance", "assertNotIsInstance", "assertRaises", "assertRaisesRegex",
    "assertAlmostEqual", "assertNotAlmostEqual", "assertGreater", "assertGreaterEqual",
    "assertLess", "assertLessEqual", "assertCountEqual", "assertListEqual",
    "assertDictEqual", "assertSetEqual", "assertTupleEqual", "assertMultiLineEqual",
    "assertSequenceEqual", "assertWarns", "assertLogs", "assertNoLogs",
    "assertRegex", "assertNotRegex", "fail",
})

# Assertions that only inspect a mock's own call record. They verify that the
# test called the mock, which the test did, so they cannot fail for any reason
# to do with the code under test.
MOCK_SELF_ASSERTIONS = frozenset({
    "assert_called", "assert_called_once", "assert_called_with",
    "assert_called_once_with", "assert_any_call", "assert_has_calls",
    "assert_not_called", "assert_awaited", "assert_awaited_once",
    "assert_awaited_with", "assert_awaited_once_with",
})

# pytest's own assertions about what a run printed, and the fixtures that run it:
# `result = pytester.runpytest()`, `result.stdout.fnmatch_lines(["*1 passed*"])`.
LINE_MATCHERS = frozenset({
    "fnmatch_lines", "fnmatch_lines_random", "no_fnmatch_line",
    "re_match_lines", "re_match_lines_random", "no_re_match_line",
})
PYTEST_RUNNERS = frozenset({"pytester", "testdir"})

# Builtins that cannot be the system under test. Calling one of these in a
# test body is not evidence that production code ran.
BUILTIN_CALLS = frozenset({
    "len", "str", "int", "float", "bool", "list", "dict", "set", "tuple",
    "frozenset", "range", "print", "isinstance", "issubclass", "getattr",
    "hasattr", "sorted", "reversed", "enumerate", "zip", "min", "max", "sum",
    "abs", "any", "all", "iter", "next", "repr", "type", "id", "format",
    "round", "map", "filter", "bytes", "bytearray", "divmod", "hash",
})
BUILTIN_NAMES = frozenset(dir(builtins))

# Arguments that make a mock CALL what it is given, instead of recording it:
# `Mock(wraps=parse)` runs `parse` every time the mock is called.
RUN_BY_A_MOCK = frozenset({"wraps", "side_effect"})

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}

# `# suiteaudit: ignore` or `# suiteaudit: ignore[rule, rule]` on the flagged
# line or on the test's `def` line. Matched on real comment tokens, never on
# the text of a string literal, and anywhere in the comment, since a line
# carrying another tool's pragma too has only one comment token:
# `# noqa: B011  # suiteaudit: ignore[tautology]`.
SUPPRESS_RE = re.compile(r"#\s*suiteaudit:\s*ignore(?:\[([^\]]*)\])?")

# Limits on what a constant expression may contain before the tool will
# evaluate it to learn whether it is true. `assert 2 ** 10 ** 9 == 0` is a
# constant expression; computing it is not the tool's job.
_BIG_NUMBER = 10 ** 9
_LONG_LITERAL = 10_000
_UNBOUNDED_OPS = (ast.Pow, ast.LShift, ast.Mult, ast.MatMult)
_SINGLETONS = (type(None), bool, type(Ellipsis))


@dataclass
class Finding:
    """One reason a test cannot fail."""
    rule: str
    severity: str
    test: str
    file: str
    line: int
    detail: str
    evidence: str = ""

    def as_dict(self) -> dict:
        return {
            "rule": self.rule, "severity": self.severity, "test": self.test,
            "file": self.file, "line": self.line, "detail": self.detail,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class MockContext:
    """What this file calls the mock library.

    `roots` are names whose attributes are mock factories (`mock.patch`,
    `mocker.patch`); `factories` are bare names bound to a factory by an
    import (`from unittest.mock import patch as p`). `elsewhere` are names the
    file defines itself or imports from any other module, which are not mock
    factories however much they look like one (`from httpx import patch`).
    """
    roots: frozenset[str] = DEFAULT_MOCK_ROOTS
    factories: frozenset[str] = frozenset()
    elsewhere: frozenset[str] = frozenset()


DEFAULT_MOCK_CONTEXT = MockContext()


@dataclass
class TestFunction:
    name: str
    node: ast.FunctionDef | ast.AsyncFunctionDef
    file: str
    class_name: str | None = None
    mocks: MockContext = DEFAULT_MOCK_CONTEXT
    helpers: Helpers | None = None
    runs_doctests: bool = False

    @property
    def qualified(self) -> str:
        return f"{self.class_name}.{self.name}" if self.class_name else self.name


@dataclass
class SuiteReport:
    findings: list[Finding] = field(default_factory=list)
    n_tests: int = 0
    n_files: int = 0

    @property
    def failing_tests(self) -> set[str]:
        return {f"{f.file}::{f.test}" for f in self.findings}

    def sorted_findings(self) -> list[Finding]:
        return sorted(self.findings,
                      key=lambda f: (SEVERITY_ORDER.get(f.severity, 9),
                                     f.file, f.line))


def _is_test(node) -> bool:
    """A function a test runner would collect. `@pytest.fixture def
    test_client():` is named like a test but is a fixture, and pytest does
    not collect it."""
    return (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test")
            and not any(_dotted(d)[-1:] == ["fixture"] for d in node.decorator_list))


def _opts_out(node: ast.ClassDef) -> bool:
    """`__test__ = False` in the class body: pytest's switch for a helper
    class whose name happens to start with `Test`."""
    return any(isinstance(s, ast.Assign)
               and any(isinstance(t, ast.Name) and t.id == "__test__" for t in s.targets)
               and isinstance(s.value, ast.Constant) and s.value.value is False
               for s in node.body)


def _dotted(node: ast.AST) -> list[str]:
    """The names of a dotted expression, calls and subscripts stripped:
    `unittest.mock.patch.object(...)` -> ['unittest', 'mock', 'patch', 'object'].
    Empty when the expression is not rooted in a plain name."""
    parts: list[str] = []
    while True:
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Subscript):
            node = node.value
        elif isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        elif isinstance(node, ast.Name):
            parts.append(node.id)
            break
        else:
            return []
    parts.reverse()
    return parts


def _is_test_class(node: ast.ClassDef, module_classes: dict[str, ast.ClassDef],
                   seen: frozenset[str] = frozenset()) -> bool:
    """Would a test runner collect methods from this class?

    pytest collects classes named `Test*`; unittest collects subclasses of
    `TestCase`, whatever they are called. A plain helper class that happens to
    have a `test_method` -- Django keeps one as fixture data -- is collected by
    neither, so its methods are not tests and must not be reported as such.

    A base is taken to be a test class when its name carries `Test`
    (`unittest.TestCase`, `SimpleTestCase`, `IsolatedAsyncioTestCase`) or when
    it is a class in the same file that is itself a test class
    (`class Base(LiveServerTestCase)` then `class Checks(Base)`). A base
    imported from elsewhere under a name without `Test` in it is not
    recognised, and its methods are missed rather than guessed at.
    """
    if _opts_out(node):
        return False
    if node.name.startswith("Test") or node.name.endswith(("Test", "Tests", "TestCase")):
        return True
    for base in node.bases:
        names = _dotted(base)
        if "Test" in ".".join(names):
            return True
        if len(names) == 1 and names[0] in module_classes and names[0] not in seen:
            if _is_test_class(module_classes[names[0]], module_classes,
                              seen | {node.name}):
                return True
    return False


def mock_context(tree: ast.AST) -> MockContext:
    """Read the file's imports to learn what it calls the mock library."""
    roots = set(DEFAULT_MOCK_ROOTS)
    factories: set[str] = set()
    elsewhere: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in MOCK_MODULES:
                    # `import mock`, `import unittest.mock`, `import unittest.mock as m`
                    roots.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module in MOCK_MODULES:
                # `from unittest.mock import patch as p`
                factories.update(alias.asname or alias.name for alias in node.names)
            elif node.module == "unittest":
                # `from unittest import mock as m`
                roots.update(alias.asname or alias.name
                             for alias in node.names if alias.name == "mock")
            else:
                elsewhere.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            elsewhere.add(node.name)
    return MockContext(frozenset(roots), frozenset(factories), frozenset(elsewhere))


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_Function = ast.FunctionDef | ast.AsyncFunctionDef
# How many functions are read to find the one that asserts for a test.
_FOLLOWED = 50


class Helpers:
    """The functions of one file and the methods of its classes, to name the one
    that holds the assertion a test does not make itself.

    It names a place to read and proves nothing. Whether an assertion in a helper
    runs, and can fail, depends on every line around it, on what the helper is
    handed and on who else binds its name. The first two versions of this rule
    worked that out from the syntax tree and called the test honest. Each let
    through dozens of tests that cannot fail, so the finding stays.
    """

    def __init__(self, tree: ast.Module) -> None:
        self._tree = tree
        self._holds: dict[_Function, bool] = {}

    @functools.cached_property
    def _classes(self) -> dict[str | None, tuple[list[str], dict[str, _Function]]]:
        """Bases and methods by the name of the class; None holds the functions.
        Only when a test asserts nothing itself is the file searched."""
        def functions(node: ast.Module | ast.ClassDef) -> dict[str, _Function]:
            return {f.name: f for f in node.body if isinstance(f, _FUNCTIONS)}

        found: dict[str | None, tuple[list[str], dict[str, _Function]]] = {
            None: ([], functions(self._tree))}
        for n in ast.walk(self._tree):
            if isinstance(n, ast.ClassDef):
                # `checks.Base` is a class of another file, whatever this one calls Base
                bases = [d[0] for d in map(_dotted, n.bases) if len(d) == 1]
                found[n.name] = (bases, functions(n))
        return found

    def _find(self, func: ast.AST, cls: str | None) -> _Function | None:
        """The function of this file that a call in a method of `cls` means."""
        if isinstance(func, ast.Name):
            return self._classes[None][1].get(func.id)
        todo: list[str | None] = []
        if isinstance(func, ast.Attribute) and cls is not None:
            if _dotted(func.value) in (["self"], ["cls"]):
                todo = [cls]
            elif _dotted(func.value) == ["super"]:
                todo = list(self._classes[cls][0])
        for c in todo:  # grows by the bases while it is read
            bases, methods = self._classes.get(c, ((), {}))
            if func.attr in methods:
                return methods[func.attr]
            todo.extend(b for b in bases if b not in todo)
        return None

    def asserting(self, test: TestFunction) -> _Function | None:
        """The nearest function of this file that `test` calls, itself or through
        another one, and that holds an assertion."""
        cls = test.class_name.split(".")[-1] if test.class_name else None
        todo: list[_Function] = [test.node]
        for fn in todo:  # grows by the functions they call
            for call in _calls(fn):
                # `self` is an object of the test's class, in a method of a base as well.
                helper = self._find(call.func, cls)
                if helper is None or helper in todo or len(todo) > _FOLLOWED:
                    continue
                if helper not in self._holds:
                    asserted = _assertion_nodes(helper)
                    try:
                        dead = detect_tautology(TestFunction(helper.name, helper, ""))
                    except RecursionError:  # too deep to be read: no reason to name it
                        dead = asserted
                    self._holds[helper] = len(asserted) > len(dead)
                if self._holds[helper]:
                    return helper
                todo.append(helper)
        return None


def _runs_its_doctests(tree: ast.Module, path: str) -> bool:
    """Does the file hand its own docstrings to unittest, the way the manual of
    doctest shows? `load_tests` says `tests.addTests(doctest.DocTestSuite())` and
    returns `tests`. That doctest is imported proves nothing."""
    loader = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                   and n.name == "load_tests"), None)
    if loader is None or sum("load_tests" in (getattr(n, "name", None), getattr(n, "id", None))
                             for n in ast.walk(tree)) > 1:  # who knows which one is used
        return False
    own = {"__name__", os.path.basename(path).removesuffix(".py")}
    filled: set[str] = set()
    for s in loader.body:
        if isinstance(s, ast.Return):
            return isinstance(s.value, ast.Name) and s.value.id in filled
        if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
                and _dotted(s.value.func)[1:] in (["addTest"], ["addTests"])):
            continue
        for suite in s.value.args:
            if isinstance(suite, ast.Call) and _attr_name(suite.func) == "DocTestSuite":
                module = suite.args[:1] + [k.value for k in suite.keywords if k.arg == "module"]
                if all(_attr_name(m) in own for m in module) and not any(
                        _attr_name(n) == "SKIP" for n in ast.walk(suite)):
                    filled.add(_dotted(s.value.func)[0])
    return False


def collect_tests(tree: ast.AST, path: str) -> list[TestFunction]:
    ctx = mock_context(tree)
    module_classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    out: list[TestFunction] = []
    for node in tree.body:
        if _is_test(node):
            out.append(TestFunction(node.name, node, path, mocks=ctx))
        elif isinstance(node, ast.ClassDef) and _is_test_class(node, module_classes):
            _collect_class(node, node.name, path, ctx, out)
    helpers, runs_doctests = Helpers(tree), _runs_its_doctests(tree, path)
    for test in out:
        test.helpers, test.runs_doctests = helpers, runs_doctests
    return out


def _collect_class(node: ast.ClassDef, qualified: str, path: str,
                   ctx: MockContext, out: list[TestFunction]) -> None:
    """The tests in a collected class, and in the classes nested in it that
    pytest also collects (reported by pytest as `TestOuter::TestInner::test_x`).

    pytest looks inside a plain class for nested `Test*` classes, but not
    inside a unittest.TestCase, and unittest never does. A class with any
    base might be a TestCase, so only a class with no base (or `object`) is
    searched; a nested class there without the `Test` prefix is collected by
    neither runner."""
    plain = (all(_dotted(b) == ["object"] for b in node.bases)
             and not node.keywords)
    for sub in node.body:
        if _is_test(sub):
            out.append(TestFunction(sub.name, sub, path, qualified, mocks=ctx))
        elif (plain and isinstance(sub, ast.ClassDef)
              and sub.name.startswith("Test") and not _opts_out(sub)):
            _collect_class(sub, f"{qualified}.{sub.name}", path, ctx, out)


def _calls(node: ast.AST):
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            yield n


def _attr_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _root_name(node: ast.AST) -> str | None:
    """The leftmost name of a dotted expression: a.b.c() -> 'a'."""
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.value if isinstance(node, (ast.Attribute, ast.Subscript)) \
            else node.func
    return node.id if isinstance(node, ast.Name) else None


def _is_mock_factory_call(func: ast.AST, ctx: MockContext) -> bool:
    """Does this call construct a test double?

    `MagicMock()`, `patch(...)`, `patch.object(...)` and any name imported from
    the mock library count on their own, unless the file took that name from
    somewhere else (`from httpx import patch`). A factory name reached through an
    attribute counts only when the object it hangs off is the mock library
    (`mock.patch`, `unittest.mock.MagicMock`, `mocker.patch`); `httpx.patch(url)`
    is an HTTP request and is not a mock.
    """
    names = [n for n in _dotted(func) if n not in PATCH_VARIANTS]
    if not names:
        return False
    last = names[-1]
    if last not in MOCK_FACTORIES and last not in ctx.factories:
        return False
    if len(names) == 1:
        return last in ctx.factories or last not in ctx.elsewhere
    return names[0] in ctx.roots


def _is_assertion_name(name: str | None) -> bool:
    """Does a callable's name mark it as an assertion?

    The prefix test matters more than the whitelist. numpy, pandas and most
    scientific libraries expose `assert_allclose`, `assert_array_equal`,
    `assert_frame_equal` and dozens more, and a checker that knows only
    unittest's names declares all of them "not an assertion". That was not a
    hypothetical: the first real run of this tool reported false positives
    against three numeric codebases for exactly that reason, which is how a
    checker earns the reputation that gets it switched off.
    """
    if not name:
        return False
    return (name in UNITTEST_ASSERTIONS
            or name in MOCK_SELF_ASSERTIONS
            or name.startswith("assert"))


def _assertion_nodes(fn) -> list[ast.AST]:
    """Every real assertion in a test: bare `assert`, `raise AssertionError`,
    any assert-named helper from any library, and pytest.raises/warns."""
    found: list[ast.AST] = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Assert):
            found.append(n)
        elif isinstance(n, ast.Raise) and n.exc is not None:
            if _dotted(n.exc) == ["AssertionError"]:
                found.append(n)
        elif isinstance(n, ast.Call):
            name = _attr_name(n.func)
            if _is_assertion_name(name):
                found.append(n)
            elif name in {"raises", "warns", "deprecated_call"}:
                # pytest.raises(...) as a context manager is a real expectation
                found.append(n)
    return found


def _matches_the_output(test: TestFunction) -> bool:
    """Does the test check what pytest printed: `result.stdout.fnmatch_lines([...])`?

    Only a statement of the test itself counts, on something that the fixture
    `pytester` ran, with nothing before it that could end the test and a text to
    look for: `[]` and `["*"]` match every output.
    """
    fn = test.node
    given = {a.arg for a in fn.args.args + fn.args.kwonlyargs}
    ran = (PYTEST_RUNNERS & given) - test.mocks.elsewhere  # a fixture of the file's own
    if not all(map(_is_inert_decorator, fn.decorator_list)):
        return False
    for s in fn.body:
        if isinstance(s, (*_FUNCTIONS, ast.ClassDef)):
            continue
        if any(isinstance(n, (ast.Return, ast.Raise)) for n in ast.walk(s)) or _is_skip(s):
            return False
        value = getattr(s, "value", None)
        if (isinstance(s, ast.Expr) and isinstance(value, ast.Call)
                and _attr_name(value.func) in LINE_MATCHERS and _root_name(value.func) in ran
                and any(isinstance(n, ast.Constant) and isinstance(n.value, str)
                        and n.value.strip(" .*+?") for a in value.args[:1] for n in ast.walk(a))):
            return True
        bound = {n.id for n in ast.walk(s)
                 if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        if isinstance(s, ast.Assign) and _root_name(value) in ran:
            ran = ran | bound
        else:
            ran = ran - bound
    return False


# The part of an example that is sure to run. A body may never be entered, and what
# goes wrong in a `try` may be caught. Of anything not named here, every part runs.
_SURE_TO_RUN = {
    ast.If: "test", ast.IfExp: "test", ast.While: "test", ast.Match: "subject",
    ast.For: "iter", ast.AsyncFor: "iter", ast.comprehension: "iter",
    ast.With: "items", ast.AsyncWith: "items", ast.BoolOp: "values", ast.Compare: "left",
    ast.ListComp: "generators", ast.SetComp: "generators", ast.DictComp: "generators",
    ast.GeneratorExp: None, ast.Lambda: None, ast.Try: None, ast.TryStar: None,
    ast.FunctionDef: None, ast.AsyncFunctionDef: None,
}
_SWALLOWS = frozenset({"suppress", "contextlib"})


def _examples_can_fail(doc: str) -> bool:
    """Does doctest run an example in `doc` that is sure to use something from
    outside the docstring? `>>> # TODO` is no example, one marked `+SKIP` is not
    run, and `>>> 1` with a 1 below it is as true as `assert True`."""
    if ">>>" not in doc:
        return False
    import doctest  # few files need it, and it brings a dozen other modules along
    try:
        tree = ast.parse("".join(e.source for e in doctest.DocTestParser().get_examples(doc)
                                 if not e.options.get(doctest.SKIP)))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        # not to be read by doctest, no Python, or nested too deeply
        return False
    own = {getattr(n, "name", None) or n.id for n in ast.walk(tree)
           if isinstance(n, (*_FUNCTIONS, ast.ClassDef))
           or isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)}
    todo: list[ast.AST] = [tree]
    while todo:
        n = todo.pop()
        if isinstance(n, ast.Name) and n.id not in own | BUILTIN_NAMES | _SWALLOWS:
            return True
        if type(n) not in _SURE_TO_RUN:
            todo.extend(ast.iter_child_nodes(n))
        elif part := _SURE_TO_RUN[type(n)]:
            runs = getattr(n, part)  # of several, only the first is sure
            todo.append(runs[0] if isinstance(runs, list) else runs)
    return False


def _mock_variables(fn, ctx: MockContext) -> set[str]:
    """Names bound to a test double inside this test.

    Only direct construction counts. Something returned from a fixture or an
    argument is not assumed to be a mock, because guessing there is how a
    detector starts producing findings nobody believes.
    """
    names: set[str] = set()
    for node in ast.walk(fn):
        targets = []
        value = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            targets, value = [node.optional_vars], node.context_expr
        if value is None:
            continue
        if not isinstance(value, ast.Call):
            continue
        if not _is_mock_factory_call(value.func, ctx):
            continue
        for t in targets:
            if isinstance(t, ast.Name):
                names.add(t.id)
            elif isinstance(t, ast.Tuple):
                names.update(e.id for e in t.elts if isinstance(e, ast.Name))
    return names


def _is_constant_expr(node: ast.AST) -> bool:
    """True when an expression's value cannot depend on anything under test."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_constant_expr(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        # ast.Dict guarantees keys and values are the same length -- a `**x`
        # entry contributes a None key rather than a missing one -- so strict
        # documents the invariant instead of hiding a mismatch.
        return all(_is_constant_expr(k) and _is_constant_expr(v)
                   for k, v in zip(node.keys, node.values, strict=True)
                   if k is not None)
    if isinstance(node, ast.BinOp):
        return _is_constant_expr(node.left) and _is_constant_expr(node.right)
    if isinstance(node, ast.UnaryOp):
        return _is_constant_expr(node.operand)
    if isinstance(node, ast.Compare):
        return (_is_constant_expr(node.left)
                and all(_is_constant_expr(c) for c in node.comparators))
    return False


def _constant_value(node: ast.AST) -> tuple[bool, object]:
    """(True, value) for a constant expression that is cheap to evaluate;
    (False, None) for anything else.

    The value decides whether an assertion is a tautology (`assert 1 == 1`) or
    a fail-marker (`assert False, "unreachable"`, `assert 0`). The two look the
    same to a syntax check and mean the opposite: a fail-marker is how a test
    says "reaching this line IS the failure", so a test that carries one can
    fail and is not vacuous. The second measurement of the 0.1.0 candidate
    flagged nine of them across four popular suites.

    Only Python's own constant folding is trusted here, and only on inputs
    small enough that folding is free. An expression that would take real work
    to evaluate is left undecided, and an undecided assertion is not reported.
    """
    if not _is_constant_expr(node):
        return False, None
    for n in ast.walk(node):
        if isinstance(n, ast.BinOp) and isinstance(n.op, _UNBOUNDED_OPS):
            return False, None
        if isinstance(n, ast.Constant):
            v = n.value
            if isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) > _BIG_NUMBER:
                return False, None
            if isinstance(v, (str, bytes)) and len(v) > _LONG_LITERAL:
                return False, None
    try:
        return True, _fold(node)
    except Exception:  # noqa: BLE001 - `'a' < 1`, `1 / 0`, `{[]: 1}`: undecided, not reported
        return False, None


# The folding is written out rather than handed to eval(): the input is a
# syntax tree from a file the tool was pointed at, and a tool that evaluates
# strangers' files is a tool nobody should run in CI. Only the node types
# `_is_constant_expr` admits are handled; anything else raises and the
# assertion stays undecided.
_BIN_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.BitOr: operator.or_,
    ast.BitAnd: operator.and_, ast.BitXor: operator.xor, ast.RShift: operator.rshift,
}
_UNARY_OPS = {
    ast.Not: operator.not_, ast.USub: operator.neg, ast.UAdd: operator.pos,
    ast.Invert: operator.invert,
}
_COMPARE_OPS = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
    ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
}


def _fold(node: ast.AST) -> object:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Tuple):
        return tuple(_fold(e) for e in node.elts)
    if isinstance(node, ast.List):
        return [_fold(e) for e in node.elts]
    if isinstance(node, ast.Set):
        return {_fold(e) for e in node.elts}
    if isinstance(node, ast.Dict):
        if any(k is None for k in node.keys):
            raise ValueError("** in a dict display")
        return {_fold(k): _fold(v) for k, v in zip(node.keys, node.values, strict=True)}
    if isinstance(node, ast.BinOp):
        return _BIN_OPS[type(node.op)](_fold(node.left), _fold(node.right))
    if isinstance(node, ast.UnaryOp):
        return _UNARY_OPS[type(node.op)](_fold(node.operand))
    if isinstance(node, ast.Compare):
        left = _fold(node.left)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _fold(comparator)
            if isinstance(op, (ast.Is, ast.IsNot)):
                # `1 is 1` is an implementation detail of CPython's constant
                # table; only the language's singletons are decidable here.
                if not (isinstance(left, _SINGLETONS) and isinstance(right, _SINGLETONS)):
                    raise ValueError("identity of non-singleton constants")
                result = (left is right) if isinstance(op, ast.Is) else (left is not right)
            else:
                result = _COMPARE_OPS[type(op)](left, right)
            if not result:
                return False
            left = right
        return True
    raise ValueError(f"not a constant expression: {type(node).__name__}")


def _truth(node: ast.AST) -> bool | None:
    """True / False for a decidable constant expression, None otherwise."""
    ok, value = _constant_value(node)
    if not ok:
        return None
    try:
        return bool(value)
    except Exception:  # noqa: BLE001
        return None


def _same_name(a: ast.AST, b: ast.AST) -> bool:
    """Both sides are the same plain variable.

    Only a bare name qualifies. `f(1) is f(1)` runs `f` twice and may well get
    two objects; `a.b is a.b` may run a property; `x[0] is x[0]` runs
    `__getitem__`. Each of those is user code and can legitimately differ, so
    none of them is a tautology.
    """
    return isinstance(a, ast.Name) and isinstance(b, ast.Name) and a.id == b.id


def _constants_agree(helper: str, a: ast.AST, b: ast.AST) -> bool:
    """Would `helper(a, b)` pass for these two constant arguments?

    False when it would fail (`assertEqual(2, 3)` always fails, so the test can
    fail and is not a tautology) and when the tool cannot tell. `assertIs` on
    constants is a tautology only for values the language makes unique --
    `None`, `True`, `False`, `...` -- and for equal immutable literals, which
    every CPython compiles to one constant per code object.
    """
    ok_a, va = _constant_value(a)
    ok_b, vb = _constant_value(b)
    if not (ok_a and ok_b):
        return False
    try:
        if helper == "assertIs":
            if type(va) is not type(vb):
                return False
            return (isinstance(va, _SINGLETONS + (int, float, str, bytes))
                    and va == vb)
        if helper == "assertAlmostEqual":
            return (isinstance(va, (int, float)) and isinstance(vb, (int, float))
                    and va == vb)
        return bool(va == vb)
    except Exception:  # noqa: BLE001
        return False


def _calls_outside_mocks(fn, mocks: set[str], assertions: list[ast.AST],
                         ctx: MockContext) -> bool:
    """Does the test body call anything that is not a mock, a mock factory, an
    assertion helper or a plain builtin?

    If it does, production code may have run, and an assertion on the mock
    afterwards may be a genuine contract test. Decorators are not scanned:
    `@pytest.mark.parametrize` is not production code either.
    """
    assertion_ids = {id(a) for a in assertions}
    for stmt in fn.body:
        for n in ast.walk(stmt):
            if not isinstance(n, ast.Call) or id(n) in assertion_ids:
                continue
            name = _attr_name(n.func)
            root = _root_name(n.func)
            if _is_mock_factory_call(n.func, ctx):
                continue
            if root in mocks:
                continue
            if root == "self" and _is_assertion_name(name):
                continue
            if isinstance(n.func, ast.Name) and n.func.id in BUILTIN_CALLS:
                continue
            return True
    return False


def _uses_outside_objects(fn, mocks: set[str], assertions: list[ast.AST],
                          ctx: MockContext) -> bool:
    """Does the test body do anything with an object it did not make, other
    than hand it to a mock?

    Production code does not need a call to run. `widget.value = 3` runs a
    property setter; `store["k"] = 1`, `len(store)`, `for _ in stream`,
    `with pool:`, `await task` and `signal << 3` run dunder methods; `import
    plugin` runs a module. Any of them may be what drove the mock, so a name
    from outside the test (a fixture, a module global, an attribute of `self`)
    is taken as production code.

    Handing such a name to a mock is not: `m(user)`, `m.return_value = user`
    and `m.assert_called_with(user)` only record it. `Mock(wraps=parse)` and
    `side_effect=parse` do run it.
    """
    nodes = [n for stmt in fn.body for n in ast.walk(stmt)]
    assertion_ids = {id(a) for a in assertions}
    rebound = {id(n.target) for n in nodes if isinstance(n, ast.AugAssign)}
    known = (mocks | {"self", "cls"} | ctx.roots | ctx.factories
             | ((BUILTIN_NAMES | MOCK_FACTORIES) - ctx.elsewhere))
    recorded: set[int] = set()
    for n in nodes:
        only_recorded: list[ast.AST] = []
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            modules = ([a.name for a in n.names] if isinstance(n, ast.Import)
                       else [n.module])
            if any(m != "unittest" and m not in MOCK_MODULES for m in modules):
                return True
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            if id(n) not in rebound:
                known.add(n.id)
        elif isinstance(n, ast.arg):
            known.add(n.arg)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            known.add(n.name)
        elif id(n) in assertion_ids:
            only_recorded = [n]  # judged by the rule itself
        elif isinstance(n, ast.AnnAssign):
            only_recorded = [n.annotation]
        elif isinstance(n, ast.Assign):
            if all(isinstance(t, (ast.Attribute, ast.Subscript))
                   and _root_name(t) in mocks
                   and _attr_name(t) not in RUN_BY_A_MOCK for t in n.targets):
                only_recorded = [n.value]
        elif isinstance(n, ast.Call) and (_root_name(n.func) in mocks
                                          or _is_mock_factory_call(n.func, ctx)):
            only_recorded = n.args + [k.value for k in n.keywords
                                      if k.arg not in RUN_BY_A_MOCK]
        for part in only_recorded:
            recorded.update(id(x) for x in ast.walk(part))
    for n in nodes:
        if id(n) in recorded:
            continue
        if isinstance(n, ast.Name) and n.id not in known:
            return True
        if (isinstance(n, ast.Attribute) and not isinstance(n.ctx, ast.Store)
                and isinstance(n.value, ast.Name) and n.value.id in {"self", "cls"}):
            return True
    return False


def _suppressions(source: str) -> dict[int, frozenset[str] | None]:
    """Line number -> rules suppressed there (None means every rule)."""
    out: dict[int, frozenset[str] | None] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT:
                continue
            m = SUPPRESS_RE.search(tok.string)
            if not m:
                continue
            spec = m.group(1)
            if spec is None or not spec.strip():
                out[tok.start[0]] = None
            else:
                out[tok.start[0]] = frozenset(
                    r.strip() for r in spec.split(",") if r.strip())
    except (tokenize.TokenError, SyntaxError):
        # The source already parsed as Python, so this is a tokenizer corner
        # case; treating it as "no suppressions" is the conservative reading.
        pass
    return out


def _is_suppressed(finding: Finding, test: TestFunction,
                   sup: dict[int, frozenset[str] | None]) -> bool:
    for line in (finding.line, test.node.lineno):
        if line in sup:
            rules = sup[line]
            if rules is None or finding.rule in rules:
                return True
    return False


def _always_skipped(fn) -> bool:
    """`@pytest.mark.skip` or `@unittest.skip("why")`: the runner reports the
    test as skipped, never as passed. The conditional forms do not count."""
    return any(_dotted(d)[-1:] == ["skip"] for d in fn.decorator_list)


def _is_inert_decorator(node: ast.AST) -> bool:
    names = _dotted(node)
    return bool(names) and any(n in INERT_DECORATORS for n in names)


# Calls and exceptions that end a test as skipped or expected-to-fail:
# `pytest.skip()`, `self.skipTest()`, `pytest.xfail()`, `raise SkipTest`.
SKIP_CALLS = frozenset({("pytest", "skip"), ("self", "skipTest"), ("pytest", "xfail")})
SKIP_EXCEPTIONS = frozenset({"SkipTest"})


def _is_skip(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        # By receiver as well as name: `stream.skip(4)` is production code.
        return tuple(_dotted(stmt.value.func)) in SKIP_CALLS
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        names = _dotted(stmt.exc)
        return bool(names) and names[-1] in SKIP_EXCEPTIONS
    return False


# ---------------------------------------------------------------- detectors

def detect_no_assertion(test: TestFunction) -> list[Finding]:
    """A test in which no assertion is found.

    Only reports when the body does something, since an empty or `pass` body is
    caught by the stronger rule below. A test that merely calls the system is
    still a smoke test -- it fails if the call raises -- so this is medium, not
    high, and says so.

    When the test calls a function of the same file that holds an assertion, the
    finding names it and is a low note: `check(got)` may well be the assertion,
    and the reader sees with one look what the tool cannot prove, see `Helpers`.
    """
    fn = test.node
    if _assertion_nodes(fn) or _matches_the_output(test):
        return []
    body = [s for s in fn.body if not isinstance(s, ast.Pass)]
    body = [s for s in body
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
    if not body or all(_is_skip(s) for s in body):
        # A test that does nothing but skip reports as skipped (or xfailed),
        # never as passed, which is what `explain empty-test` recommends.
        return []
    helper = test.helpers.asserting(test) if test.helpers else None
    if helper:
        return [Finding(
            rule="no-assertion", severity="low", test=test.qualified,
            file=test.file, line=fn.lineno,
            detail=f"asserts nothing itself; {helper.name}() in line {helper.lineno} holds an "
                   "assertion, and only reading it shows whether that one can fail",
            evidence=f"calls {helper.name}(), line {helper.lineno}")]
    return [Finding(
        rule="no-assertion", severity="medium", test=test.qualified,
        file=test.file, line=fn.lineno,
        detail="no assertion found here or in a function of this file that it calls; "
               "unless code from another file asserts for it, it can only fail by raising",
        evidence=f"{len(body)} statement(s), 0 assertions")]


def detect_empty_test(test: TestFunction) -> list[Finding]:
    """A test whose body does nothing at all. It cannot fail, ever.

    A placeholder marked skipped is not reported: it shows up as skipped, never
    as passed, which is what `explain empty-test` tells the reader to do. Neither
    is a docstring with examples in a file that has doctest run them.

    Unless a decorator the tool does not know is wrapped around it: a project
    can write `@checks_that(...)` and put the whole test in the decorator, and
    Django does. An empty body under such a decorator is reported at low
    severity, since the line alone cannot say whether the test runs.
    """
    fn = test.node
    meaningful = [s for s in fn.body
                  if not isinstance(s, ast.Pass)
                  and not (isinstance(s, ast.Expr)
                           and isinstance(s.value, ast.Constant))]
    if meaningful or _always_skipped(fn):
        return []
    unknown = [d for d in fn.decorator_list if not _is_inert_decorator(d)]
    if unknown:
        return [Finding(
            rule="empty-test", severity="low", test=test.qualified,
            file=test.file, line=fn.lineno,
            detail="body is empty, but a decorator the tool does not know may "
                   "run the test around it",
            evidence=f"decorated by @{ast.unparse(unknown[0])[:70]}")]
    doc = ast.get_docstring(fn, clean=False) or ""
    if test.runs_doctests and _examples_can_fail(doc):
        return []
    return [Finding(
        rule="empty-test", severity="high", test=test.qualified,
        file=test.file, line=fn.lineno,
        detail="body is empty or only a docstring; this test always passes" + (
            "" if ">>>" not in doc else
            "; no example in it that runs uses anything from outside it"
            if test.runs_doctests else "; nothing in this file runs its examples"),
        evidence="no executable statements")]


def _tautology(test: TestFunction, node: ast.AST, detail: str,
               evidence: ast.AST) -> Finding:
    return Finding(rule="tautology", severity="high", test=test.qualified,
                   file=test.file, line=node.lineno, detail=detail,
                   evidence=ast.unparse(evidence)[:80])


def detect_tautology(test: TestFunction) -> list[Finding]:
    """Assertions whose truth is fixed by the language before any code under
    test runs: `assert True`, `assert 1 == 1`, `assertEqual(2, 2)`,
    `assert x is x`, `assert (x == 1, "msg")`.

    `assert x == x` is deliberately NOT here. Equality calls `x.__eq__`, which
    is user code and can legitimately return False (float NaN does), and a
    project that generates `__eq__` tests exactly that reflexivity. The first
    release candidate flagged 26 such assertions in one popular suite and
    failed its gate; the rule now stops at what the language itself
    guarantees, which is identity.

    A constant assertion that is FALSE is not here either. `assert False,
    "did not raise"` in an `else:` branch and `assert 0` behind an exhausted
    `if/elif` are fail-markers: the test fails if the line is reached, so the
    test can fail. The second measurement flagged nine of them; the rule now
    evaluates the constant and reports only the true ones.

    Severity is high only when EVERY assertion in the test is a tautology,
    because only then can the test not fail. A dead `assert True` inside a
    test with real assertions is reported at low severity: worth removing,
    not worth failing a gate over.
    """
    out: list[Finding] = []
    fn = test.node
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            t = node.test
            if _is_constant_expr(t):
                if _truth(t) is True:
                    out.append(_tautology(
                        test, node, "assertion is a constant expression that "
                        "is true; it cannot fail", t))
            elif (isinstance(t, ast.Compare) and len(t.comparators) == 1
                  and isinstance(t.ops[0], ast.Is)
                  and _same_name(t.left, t.comparators[0])):
                out.append(_tautology(
                    test, node, "a name is compared to itself with `is`; "
                    "identity is reflexive by definition", t))
            elif (isinstance(t, ast.Tuple)
                  and any(not isinstance(e, ast.Starred) for e in t.elts)):
                # `assert (got == 4, "msg")`: a non-empty tuple is true
                # whatever it holds. `(*xs,)` may be empty, so it is left.
                out.append(_tautology(
                    test, node, "assertion is a non-empty tuple, which is "
                    "always true; the parentheses probably belong around "
                    "the condition only", t))
        elif isinstance(node, ast.Call):
            name = _attr_name(node.func)
            if name in {"assertEqual", "assertIs", "assertAlmostEqual"} \
                    and len(node.args) >= 2:
                a, b = node.args[0], node.args[1]
                if _is_constant_expr(a) and _is_constant_expr(b):
                    if _constants_agree(name, a, b):
                        out.append(_tautology(
                            test, node, "both arguments are equal constants; "
                            "it cannot fail", node))
                elif name == "assertIs" and _same_name(a, b):
                    out.append(_tautology(
                        test, node, "a name is compared to itself with "
                        "assertIs; identity is reflexive by definition", node))
            elif name in {"assertTrue", "assertFalse"} and node.args \
                    and _is_constant_expr(node.args[0]):
                truth = _truth(node.args[0])
                if truth is not None and truth == (name == "assertTrue"):
                    out.append(_tautology(
                        test, node, "argument is a constant that satisfies "
                        "the assertion; it cannot fail", node))
    if out and len(_assertion_nodes(fn)) > len(out):
        # The test also carries assertions that CAN fail, so the test itself
        # is not vacuous; the tautology is dead weight inside a real test.
        # That is worth a note, not a failed gate.
        for f in out:
            f.severity = "low"
            f.detail += "; the test can still fail through its other assertions"
    return out


def detect_mock_only(test: TestFunction) -> list[Finding]:
    """Every assertion in the test inspects a mock the test itself built.

    This is the characteristic shape of a machine-written test: construct a
    double, assert the double was called, go green. It exercises no production
    code, so no change to the system can ever break it.

    Reported only when *all* assertions are of this kind, and only when the
    body calls nothing but mocks, mock factories, assertion helpers and plain
    builtins. A test that checks a mock's call record and then also checks a
    real result is doing something; so is a test that hands the mock to the
    system under test and then asserts the collaborator was called. That
    second shape is a contract test, and the first release candidate flagged
    one in a popular suite because it only looked at the assertions. If any
    other callable runs, or an object from outside the test is used in any way
    but being handed to a mock, production code may have run, and the rule
    says nothing.
    """
    fn = test.node
    assertions = _assertion_nodes(fn)
    if not assertions:
        return []
    # A parameter is a fixture, whatever it is called.
    params = {a.arg for a in ast.walk(fn.args) if isinstance(a, ast.arg)}
    ctx = replace(test.mocks, elsewhere=test.mocks.elsewhere | params)
    mocks = _mock_variables(fn, ctx)
    if not mocks:
        return []
    if _calls_outside_mocks(fn, mocks, assertions, ctx):
        return []
    if _uses_outside_objects(fn, mocks, assertions, ctx):
        return []

    def touches_only_mocks(node: ast.AST) -> bool:
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        # ignore the assertion helper's own receiver (`self` in unittest) and
        # plain builtins: `len(m.calls)` still inspects nothing but the mock.
        names.discard("self")
        names.difference_update(BUILTIN_CALLS)
        if not names:
            return False
        return names.issubset(mocks)

    for a in assertions:
        if isinstance(a, ast.Call):
            recv = _root_name(a.func)
            name = _attr_name(a.func)
            if name in MOCK_SELF_ASSERTIONS and recv in mocks:
                continue
            args_only_mocks = a.args and all(touches_only_mocks(x) for x in a.args)
            if args_only_mocks:
                continue
            return []
        if isinstance(a, ast.Assert):
            if touches_only_mocks(a.test):
                continue
            return []
        return []

    return [Finding(
        rule="mock-only", severity="high", test=test.qualified,
        file=test.file, line=fn.lineno,
        detail="every assertion inspects a mock created in this test; "
               "no production code is exercised",
        evidence=f"mocks: {', '.join(sorted(mocks))}")]


DETECTORS = (detect_empty_test, detect_tautology, detect_mock_only,
             detect_no_assertion)


@dataclass
class FileReport:
    """What one test file yielded: the findings that stand, the findings a
    `# suiteaudit: ignore` comment set aside, how many tests were checked, and
    the names of those that are nested too deeply to be read."""
    findings: list[Finding] = field(default_factory=list)
    suppressed: list[Finding] = field(default_factory=list)
    n_tests: int = 0
    too_deep: list[str] = field(default_factory=list)


def analyse_file(source: str, path: str) -> FileReport:
    """Analyse one test file. Raises SyntaxError if it does not parse, and
    RecursionError or MemoryError if Python's parser gives up on its nesting."""
    tree = ast.parse(source, filename=path)
    tests = collect_tests(tree, path)
    sup = _suppressions(source) if "suiteaudit" in source else {}
    report = FileReport()
    for test in tests:
        try:
            found = detect_empty_test(test)
            if not found:
                # An empty test is already the strongest verdict; the weaker
                # rules would only restate it.
                for detector in DETECTORS[1:]:
                    found.extend(detector(test))
        except RecursionError:
            # Only this test: a deep line must not hide the rest of the file.
            report.too_deep.append(test.qualified)
            continue
        report.n_tests += 1
        for f in found:
            if sup and _is_suppressed(f, test, sup):
                report.suppressed.append(f)
            else:
                report.findings.append(f)
    return report


def analyse_source(source: str, path: str) -> tuple[list[Finding], int]:
    """Return (findings, number of tests) for one test file.

    Suppressed findings are not in the list; use `analyse_file` to see them.
    """
    report = analyse_file(source, path)
    return report.findings, report.n_tests
