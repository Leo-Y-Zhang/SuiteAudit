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
import re
import tokenize
from collections.abc import Callable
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

# pytest's own matchers for the output of a run, which is how the tests of a
# plugin assert: `result.stdout.fnmatch_lines(["*1 passed*"])`.
LINE_MATCHERS = frozenset({
    "fnmatch_lines", "fnmatch_lines_random", "no_fnmatch_line",
    "re_match_lines", "re_match_lines_random", "no_re_match_line",
})

# How assertions are spelled. `assertion_for(user)` is an ordinary noun.
ASSERTION_NAME = re.compile(r"assert(?:_|[A-Z])")

# Assertions about a block, and how many arguments they take before a function to
# call. `pytest.raises(E)` without `with` and without a function checks nothing.
NEEDS_A_BLOCK = {
    "raises": 1, "warns": 1, "deprecated_call": 0, "assertRaises": 1, "assertWarns": 1,
    "assertRaisesRegex": 2, "assertWarnsRegex": 2, "assertLogs": 2, "assertNoLogs": 2,
}

# Methods that call what they are given, and how many of their first arguments:
# the callbacks of Twisted's Deferred, and unittest's own `addCleanup`.
CALLS_WHAT_IT_GETS = {
    "addCallback": 1, "addCallbacks": 2, "addErrback": 1, "addBoth": 1, "addCleanup": 1,
}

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
    helpers: Callable[[], Helpers] | None = None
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


# A function of the file: (the class it is a method of or None, its name).
_Key = tuple[str | None, str]
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
# What stands behind one of these in the same block never runs.
_JUMPS = (ast.Return, ast.Raise, ast.Continue, ast.Break)
# What `except` has to name to catch a failed assertion; None is a bare `except:`.
_CATCH_A_FAILURE = frozenset({None, "AssertionError", "Exception", "BaseException"})
# An inner function runs when it is called, and that is where it is read. Whether
# anybody reads a generator expression to its end, the tool does not work out.
_NOT_RUN_HERE = _FUNCTIONS + (ast.Lambda, ast.GeneratorExp)


class _Reading:
    """What one function does when it is called, as far as its own text proves it.

    `nodes` is what runs, `called` the names that are called. An inner function is
    part of it once it is called. Left out is what never runs or cannot fail the
    test: the lines behind a `return`, a branch under `if False:`, a `try` that
    swallows the failure.
    """

    def __init__(self, fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.nodes: list[ast.AST] = []
        # the name, the call if there is one, and whether what it gives is awaited
        self.called: list[tuple[ast.Name | ast.Attribute, ast.Call | None, bool]] = []
        self.values = _values_bound_in(fn)
        self._seen: set[tuple[int, int, bool]] = set()
        self._run(fn.body)

    def _run(self, body: list[ast.stmt]) -> None:
        todo = _until_a_jump(body)
        while todo:
            n = todo.pop()
            if isinstance(n, _NOT_RUN_HERE):
                continue
            self.nodes.append(n)
            if isinstance(n, ast.Call):
                self._call(n.func, n)
                name = _attr_name(n.func)
                for arg in n.args[:CALLS_WHAT_IT_GETS.get(name, 0)]:
                    self._call(arg, None)
                if name == "run_until_complete" or _dotted(n.func) == ["asyncio", "run"]:
                    for arg in n.args:
                        self._await(arg)
            elif isinstance(n, (ast.Await, ast.YieldFrom)):
                self._await(n.value)
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
                self._await(n.iter)
            elif isinstance(n, ast.withitem):
                self._await(n.context_expr)
            todo.extend(_children_that_run(n))

    def _await(self, given: ast.AST) -> None:
        """What a call gives back is run as well: `await check(x)`, `with check(x):`."""
        if isinstance(given, ast.Call):
            self._call(given.func, given, awaited=True)

    def _call(self, func: ast.AST | None, call: ast.Call | None, awaited: bool = False) -> None:
        # A body is read once; a name again for each call, whose arguments differ.
        key = (id(func), id(call) if isinstance(func, (ast.Name, ast.Attribute)) else 0, awaited)
        if key in self._seen:
            return
        self._seen.add(key)
        if isinstance(func, ast.Name) and func.id in self.values:
            values = self.values[func.id]
            if len(values) == 1:  # bound twice, it may be either
                self._call(values[0], call, awaited)
        elif isinstance(func, _FUNCTIONS):
            if awaited or not _waits(func):
                self._run(func.body)
        elif isinstance(func, (ast.Name, ast.Attribute)):
            self.called.append((func, call, awaited))
        elif isinstance(func, ast.Lambda):
            self._run([ast.Expr(func.body)])
        elif isinstance(func, ast.Call) and _attr_name(func.func) == "partial":
            for arg in func.args[:1]:
                self._call(arg, None, awaited)


def _until_a_jump(body: list[ast.stmt]) -> list[ast.stmt]:
    end = next((i for i, s in enumerate(body, 1) if isinstance(s, _JUMPS)), len(body))
    return body[:end]


def _children_that_run(n: ast.AST):
    dead = None
    if isinstance(n, (ast.If, ast.While, ast.IfExp)):
        dead = {True: "orelse", False: "body"}.get(_truth(n.test))
    elif isinstance(n, (ast.Try, ast.TryStar)) and any(map(_swallows, n.handlers)):
        dead = "body"
    elif isinstance(n, (ast.With, ast.AsyncWith)) and any(
            isinstance(c, ast.Call) and _attr_name(c.func) == "suppress"
            and any(_attr_name(a) in _CATCH_A_FAILURE for a in c.args)
            for c in (i.context_expr for i in n.items)):
        dead = "body"
    for name, value in ast.iter_fields(n):
        if name == dead:
            continue
        if isinstance(value, ast.AST):
            yield value
        elif isinstance(value, list):
            yield from _until_a_jump([v for v in value if isinstance(v, ast.AST)])


def _swallows(handler: ast.ExceptHandler) -> bool:
    """Does this `except` catch a failed assertion and let the test go on?"""
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return (any(_attr_name(k) in _CATCH_A_FAILURE for k in kinds)
            and not any(isinstance(n, ast.Raise) for n in ast.walk(handler)))


def _waits(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """`async def` and generators: calling one runs nothing of its body yet."""
    todo: list[ast.AST] = list(fn.body)
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.Yield, ast.YieldFrom)):
            return True
        if not isinstance(n, _NOT_RUN_HERE):
            todo.extend(ast.iter_child_nodes(n))
    return isinstance(fn, ast.AsyncFunctionDef)


def _values_bound_in(fn: ast.AST) -> dict[str | None, list[ast.AST | None]]:
    """The names `fn` binds itself and what to, None for all but a plain
    `name = value` and an inner `def`. Such a name is not the helper of that name."""
    values: dict[str | None, list[ast.AST | None]] = {}
    assigned: dict[int, ast.AST] = {}
    members: set[int] = set()

    def bind(name: str | None, value: ast.AST | None = None) -> None:
        values.setdefault(name, []).append(value)

    for n in ast.walk(fn):  # a parent comes before its children
        if isinstance(n, ast.Assign):
            assigned.update((id(t), n.value) for t in n.targets)
        elif isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            bind(n.id, assigned.get(id(n)))
        elif isinstance(n, ast.arg):
            bind(n.arg)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                bind((a.asname or a.name).split(".")[0])
        elif isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            bind(n.name)
        elif isinstance(n, _FUNCTIONS + (ast.ClassDef,)):
            if isinstance(n, ast.ClassDef):
                members.update(id(m) for m in n.body)
            if n is not fn and id(n) not in members:
                bind(n.name, n if isinstance(n, _FUNCTIONS) else None)
    return values


class Helpers:
    """The functions and methods of one file, to find the assertion a test leaves
    to them: whole suites end their tests in `self.check(got)`.

    One rule: a helper counts when the test calls it and an assertion that can fail
    runs in it, or in a helper that it calls in turn. Both have to be seen in this
    file. A name that is only mentioned, a helper from another file, a coroutine
    nobody awaits prove nothing, and the finding stays.
    """

    def __init__(self, tree: ast.Module, mocks: MockContext) -> None:
        self.mocks = mocks
        self.defs: dict[_Key, ast.AST | None] = {}
        self.bases: dict[str, list[str]] = {}
        self.heirs: dict[str, list[str]] = {}
        self._define(tree.body, None)
        todo: list[ast.AST] = [tree]
        while todo:
            node = todo.pop()
            if isinstance(node, ast.ClassDef):
                # `checks.Base` is a class of another file, whatever this one calls Base
                self.bases[node.name] = [n[0] for n in map(_dotted, node.bases) if len(n) == 1]
                self._define(node.body, node.name)
            if not isinstance(node, _FUNCTIONS):  # a class in a function is its own affair
                todo.extend(n for n in ast.iter_child_nodes(node)
                            if isinstance(n, (ast.stmt, ast.ExceptHandler)))
        for name, bases in self.bases.items():
            for base in bases:
                self.heirs.setdefault(base, []).append(name)
        self._waits = functools.cache(_waits)
        self._read: dict[_Key, tuple[bool, list[_Key]]] = {}
        self._asserts: dict[_Key, bool] = {}

    def _define(self, body: list[ast.stmt], cls: str | None) -> None:
        """The last binding of a name holds. None stands for one that is no `def`."""
        for n in body:
            if isinstance(n, _FUNCTIONS):
                self.defs[cls, n.name] = n
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                self.defs.update(((cls, (a.asname or a.name).split(".")[0]), None)
                                 for a in n.names)
            elif isinstance(n, ast.Assign):
                self.defs.update(((cls, t.id), None) for t in n.targets
                                 if isinstance(t, ast.Name))

    def _inherited(self, classes: list[str], name: str) -> list[_Key]:
        """The nearest definition of `name` in these classes or their bases."""
        seen: set[str] = set()
        while classes:
            here = [(c, name) for c in classes if (c, name) in self.defs]
            if here:
                return here
            seen.update(classes)
            classes = [b for c in classes for b in self.bases.get(c, ())
                       if b not in seen]
        return []

    def _from_an_heir(self, cls: str, name: str) -> list[_Key]:
        """A mixin's helper lives in a class that mixes it in, or in its bases."""
        seen, todo = {cls}, [cls]
        while todo:
            for heir in self.heirs.get(todo.pop(), ()):
                if heir not in seen:
                    seen.add(heir)
                    todo.append(heir)
        return self._inherited(sorted(seen - {cls}), name)

    def _meant(self, func: ast.AST, cls: str | None, own) -> list[_Key]:
        """The functions of this file that a called name stands for."""
        if isinstance(func, ast.Name):
            return [(None, func.id)] if (None, func.id) in self.defs else []
        owner, name = func.value, func.attr
        made = isinstance(owner, ast.Call)
        owner = owner.func if made else owner  # `super().check`, `Checker(x).check`
        if not isinstance(owner, ast.Name):
            return []
        if owner.id in {"self", "cls"} and cls is not None:
            return self._inherited([cls], name) or self._from_an_heir(cls, name)
        if owner.id == "super" and cls is not None:
            return self._inherited(self.bases[cls], name)
        if owner.id in self.bases and owner.id not in own:
            return self._inherited([owner.id], name)
        return []

    def _look(self, test: TestFunction, cls: str | None) -> tuple[bool, list[_Key]]:
        """Does an assertion that can fail run in this function itself, and which
        helpers does it call?"""
        read = _Reading(test.node)
        holds = any(_asserts(n) for n in read.nodes)
        helpers: list[_Key] = []
        calls: list[ast.AST] = []
        for func, call, awaited in read.called:
            keys = [k for k in self._meant(func, cls, read.values) if self.defs[k]]
            if keys:
                helpers += [k for k in keys if awaited or not self._waits(self.defs[k])]
                calls += [call] if call else []
            elif _is_named_like_an_assertion(func):
                name = _attr_name(func)
                checks = awaited or not call or len(call.args) > NEEDS_A_BLOCK.get(name, -1)
                holds = holds or checks and not (call and _cannot_fail(call, name))
        if holds and detect_mock_only(test):
            holds = False
        if helpers and _mocks_alone(test, calls + _assertion_nodes(test.node)):
            helpers = []  # they are handed a mock, and no production code ran
        return holds, helpers

    def _known(self, key: _Key) -> tuple[bool, list[_Key]]:
        if key not in self._read:
            fn = self.defs[key]
            try:
                self._read[key] = self._look(
                    TestFunction(fn.name, fn, "", mocks=self.mocks), key[0])
            except RecursionError:
                self._read[key] = False, []  # too deep to be read proves nothing
        return self._read[key]

    def assert_for(self, test: TestFunction) -> bool:
        """Does an assertion run for this test that `_assertion_nodes` cannot see?"""
        cls = test.class_name.split(".")[-1] if test.class_name else None
        holds, helpers = self._look(test, cls)
        return holds or any(self._leads_to_one(k) for k in helpers)

    def _leads_to_one(self, start: _Key) -> bool:
        came_from: dict[_Key, _Key | None] = {start: None}
        todo = [start]
        while todo:
            key = todo.pop()
            if key in self._asserts:
                found = self._asserts[key]
            else:
                found, helpers = self._known(key)
                for k in helpers:
                    if not found and k not in came_from:
                        came_from[k] = key
                        todo.append(k)
            if found:
                step: _Key | None = key
                while step is not None:
                    self._asserts[step] = True
                    step = came_from[step]
                return True
        self._asserts.update(dict.fromkeys(came_from, False))
        return False


def _asserts(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return not _cannot_fail(node)
    return isinstance(node, ast.Raise) and _dotted(node.exc) == ["AssertionError"]


def _is_named_like_an_assertion(func: ast.AST) -> bool:
    """Is this the name of an assertion from another file? `assert_equal` and
    `self.assertEqual` are; `assertion_for(user)`, `job.fail()` and
    `alarm.raises()` only look like one."""
    names, name = _dotted(func), _attr_name(func)
    if name in {"raises", "warns", "deprecated_call"}:
        return names in ([name], ["pytest", name])
    if name == "fail":
        return names in ([name], ["pytest", name], ["self", name], ["cls", name])
    return name in LINE_MATCHERS or bool(
        ASSERTION_NAME.match(name)) and name != "assert_type"  # typing's runs nothing


def _imports_doctest(tree: ast.AST) -> bool:
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in n.names]
            if isinstance(n, ast.ImportFrom):
                names.append(n.module or "")
            if any("doctest" in name.split(".") for name in names):
                return True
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
    # Only when a test asserts nothing itself is the file searched for helpers,
    # and then once for the whole file.
    helpers = functools.cache(lambda: Helpers(tree, ctx))
    runs_doctests = _imports_doctest(tree)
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
            or name in LINE_MATCHERS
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


def _doctest_runs(doc: str) -> bool:
    """Is there an example in `doc` that doctest would run?

    doctest's own parser is the judge, so `>>> # TODO` is none. It is imported
    here because few files need it and it brings a dozen other modules along."""
    if ">>>" not in doc:
        return False
    import doctest
    try:
        examples = doctest.DocTestParser().get_examples(doc)
    except ValueError:  # doctest refuses to read it, so it runs nothing
        return False
    return any(not e.options.get(doctest.SKIP) for e in examples)


def _helper_asserts(test: TestFunction) -> bool:
    """Does a helper defined in the same file make an assertion for the test?"""
    return test.helpers is not None and test.helpers().assert_for(test)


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


def _mocks_alone(test: TestFunction, judged: list[ast.AST]) -> set[str]:
    """The mocks a test builds, when beside the `judged` calls nothing else runs."""
    fn = test.node
    # A parameter is a fixture, whatever it is called.
    params = {a.arg for a in ast.walk(fn.args) if isinstance(a, ast.arg)}
    ctx = replace(test.mocks, elsewhere=test.mocks.elsewhere | params)
    mocks = _mock_variables(fn, ctx)
    if (not mocks or _calls_outside_mocks(fn, mocks, judged, ctx)
            or _uses_outside_objects(fn, mocks, judged, ctx)):
        return set()
    return mocks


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

    An assertion made by a helper in the same file is the test's own, see
    `Helpers`. One made by code from another file cannot be seen, and the
    finding says so. Only reports when the body does something, since an empty
    or `pass` body is caught by the stronger rule below. A test that merely calls
    the system is still a smoke test -- it fails if the call raises -- so this is
    medium, not high.
    """
    fn = test.node
    if _assertion_nodes(fn) or _helper_asserts(test):
        return []
    body = [s for s in fn.body if not isinstance(s, ast.Pass)]
    body = [s for s in body
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
    if not body or all(_is_skip(s) for s in body):
        # A test that does nothing but skip reports as skipped (or xfailed),
        # never as passed, which is what `explain empty-test` recommends.
        return []
    return [Finding(
        rule="no-assertion", severity="medium", test=test.qualified,
        file=test.file, line=fn.lineno,
        detail="no assertion here or in a helper of this file; unless code from "
               "another file asserts for it, it can only fail by raising",
        evidence=f"{len(body)} statement(s), 0 assertions")]


def detect_empty_test(test: TestFunction) -> list[Finding]:
    """A test whose body does nothing at all. It cannot fail, ever.

    A placeholder marked skipped is not reported: it shows up as skipped, never
    as passed, which is what `explain empty-test` tells the reader to do.

    A docstring with `>>>` examples is a doctest and can fail. In a file that
    imports doctest it is left alone; elsewhere it is a low note, because a
    plain test runner calls the function and passes it.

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
    if _doctest_runs(ast.get_docstring(fn, clean=False) or ""):
        if test.runs_doctests:
            return []
        return [Finding(
            rule="empty-test", severity="low", test=test.qualified,
            file=test.file, line=fn.lineno,
            detail="body is only a docstring; its examples are a test when "
                   "doctest is run on this file, and nothing here says that it is",
            evidence="docstring with a >>> example")]
    unknown = [d for d in fn.decorator_list if not _is_inert_decorator(d)]
    if unknown:
        return [Finding(
            rule="empty-test", severity="low", test=test.qualified,
            file=test.file, line=fn.lineno,
            detail="body is empty, but a decorator the tool does not know may "
                   "run the test around it",
            evidence=f"decorated by @{ast.unparse(unknown[0])[:70]}")]
    return [Finding(
        rule="empty-test", severity="high", test=test.qualified,
        file=test.file, line=fn.lineno,
        detail="body is empty or only a docstring; this test always passes",
        evidence="no executable statements")]


def _cannot_fail(node: ast.AST, name: str | None = None) -> tuple[str, ast.AST] | None:
    """Why this assertion is true before any code under test runs, and the part of
    it that shows so; None for one that can fail. `name` is the name of a call."""
    if isinstance(node, ast.Assert):
        t = node.test
        if _is_constant_expr(t):
            if _truth(t) is True:
                return "assertion is a constant expression that is true; it cannot fail", t
        elif (isinstance(t, ast.Compare) and len(t.comparators) == 1
              and isinstance(t.ops[0], ast.Is)
              and _same_name(t.left, t.comparators[0])):
            return ("a name is compared to itself with `is`; "
                    "identity is reflexive by definition"), t
        elif (isinstance(t, ast.Tuple)
              and any(not isinstance(e, ast.Starred) for e in t.elts)):
            # `assert (got == 4, "msg")`: a non-empty tuple is true
            # whatever it holds. `(*xs,)` may be empty, so it is left.
            return ("assertion is a non-empty tuple, which is "
                    "always true; the parentheses probably belong around "
                    "the condition only"), t
    elif isinstance(node, ast.Call):
        name = name or _attr_name(node.func)
        if name in {"assertEqual", "assertIs", "assertAlmostEqual"} \
                and len(node.args) >= 2:
            a, b = node.args[0], node.args[1]
            if _is_constant_expr(a) and _is_constant_expr(b):
                if _constants_agree(name, a, b):
                    return "both arguments are equal constants; it cannot fail", node
            elif name == "assertIs" and _same_name(a, b):
                return ("a name is compared to itself with "
                        "assertIs; identity is reflexive by definition"), node
        elif name in {"assertTrue", "assertFalse"} and node.args \
                and _is_constant_expr(node.args[0]):
            truth = _truth(node.args[0])
            if truth is not None and truth == (name == "assertTrue"):
                return ("argument is a constant that satisfies "
                        "the assertion; it cannot fail"), node
    return None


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
        why = _cannot_fail(node)
        if why:
            detail, shown = why
            out.append(Finding(
                rule="tautology", severity="high", test=test.qualified, file=test.file,
                line=node.lineno, detail=detail, evidence=ast.unparse(shown)[:80]))
    if out and (len(_assertion_nodes(fn)) > len(out) or _helper_asserts(test)):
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
    mocks = _mocks_alone(test, assertions) if assertions else set()
    if not mocks:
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
