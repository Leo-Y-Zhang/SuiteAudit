# SPDX-License-Identifier: Apache-2.0
"""Walk a project, analyse its tests, and return a verdict.

The verdict is default-deny in one specific sense: a suite is not called sound
because nothing was found, it is called sound because tests were found, parsed,
and checked. A run that parsed nothing reports that, rather than a clean bill
of health -- an empty result and a passing result look identical otherwise, and
that is exactly how a broken checker goes unnoticed.
"""
from __future__ import annotations

import fnmatch
import io
import json
import os
import tokenize
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from .detectors import Finding, analyse_file

DEFAULT_SKIP = {".git", ".venv", "venv", "__pycache__", "node_modules",
                ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache",
                "build", "dist", "site-packages", ".eggs"}


@dataclass
class AuditResult:
    findings: list[Finding] = field(default_factory=list)
    suppressed: list[Finding] = field(default_factory=list)
    n_tests: int = 0
    n_files: int = 0
    unparsed: list[tuple[str, str]] = field(default_factory=list)
    roots: list[str] = field(default_factory=list)

    @property
    def n_failing_tests(self) -> int:
        return len({(f.file, f.test) for f in self.findings})

    @property
    def high(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "high"]

    @property
    def score(self) -> float | None:
        """Share of tests with no finding against them. None if nothing parsed.

        Deliberately not called a pass rate: a test with no finding has not
        been proven to work, only found not to be obviously vacuous.
        """
        if self.n_tests == 0:
            return None
        return 1.0 - (self.n_failing_tests / self.n_tests)

    def verdict(self) -> tuple[str, str]:
        """Suppressed findings never enter the verdict, and a suppression can
        never turn NO DATA into anything else: the two NO DATA checks come
        first and look only at what was parsed. PASS means every test file
        was checked, so one that did not parse makes it WARN at best."""
        if self.n_files == 0:
            if self.unparsed:
                return "NO DATA", (f"none of the {len(self.unparsed)} test file(s) "
                                   f"found could be read")
            return "NO DATA", "no test files were found to analyse"
        if self.n_tests == 0:
            readable = " that could be read" if self.unparsed else ""
            return "NO DATA", f"{self.n_files} file(s) parsed, but no tests in them{readable}"
        if self.high:
            n = len({(f.file, f.test) for f in self.high})
            return "FAIL", (f"{n} test(s) cannot fail for any "
                            f"reason to do with the code under test")
        reasons = []
        if self.findings:
            reasons.append(f"{self.n_failing_tests} test(s) carry a finding "
                           f"below high severity: they assert nothing, "
                           f"leave it to a helper, or carry a dead assertion "
                           f"beside real ones")
        if self.unparsed:
            reasons.append(f"{len(self.unparsed)} file(s) could not be parsed "
                           f"or read in full")
        if reasons:
            return "WARN", "; ".join(reasons)
        return "PASS", f"none of the {self.n_tests} test(s) carries a finding"

    def as_dict(self) -> dict:
        verdict, reason = self.verdict()
        return {
            "verdict": verdict, "reason": reason,
            "files_analysed": self.n_files, "tests_found": self.n_tests,
            "tests_with_findings": self.n_failing_tests,
            "score": self.score,
            "unparsed": [{"file": f, "error": e} for f, e in self.unparsed],
            "findings": [f.as_dict() for f in self.findings],
            "suppressed_count": len(self.suppressed),
            "suppressed": [f.as_dict() for f in self.suppressed],
        }

    def merge(self, other: AuditResult) -> None:
        self.findings.extend(other.findings)
        self.suppressed.extend(other.suppressed)
        self.n_tests += other.n_tests
        self.n_files += other.n_files
        self.unparsed.extend(other.unparsed)
        self.roots.extend(other.roots)


def looks_like_tests(path: str) -> bool:
    base = os.path.basename(path)
    return base.startswith("test_") or base.endswith("_test.py")


def excluded(rel: str, exclude: Sequence[str]) -> bool:
    """Does a glob in `exclude` match this file?

    `rel` is the path relative to the audited root, with forward slashes on
    every platform. A pattern is tried against the whole relative path, against
    each directory prefix of it, and against the bare file name, so
    `example_scripts/*`, `example_scripts` and `test_fixture.py` all work the
    way a person writing them would expect. `*` matches across `/`.
    """
    if not exclude:
        return False
    rel = rel.replace(os.sep, "/")
    parts = rel.split("/")
    candidates = [rel, parts[-1]] + ["/".join(parts[:i]) for i in range(1, len(parts))]
    return any(fnmatch.fnmatchcase(c, pat) for pat in exclude for c in candidates)


def iter_test_files(root: str, skip: set[str] | None = None,
                    exclude: Sequence[str] = ()):
    skip = skip or DEFAULT_SKIP
    if os.path.isfile(root):
        if not excluded(os.path.basename(root), exclude):
            yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for name in sorted(filenames):
            if not (name.endswith(".py") and looks_like_tests(name)):
                continue
            path = os.path.join(dirpath, name)
            if excluded(os.path.relpath(path, root), exclude):
                continue
            yield path


def read_source(path: str) -> str:
    """Decode a Python file the way the interpreter does: a UTF-8 byte order
    mark or a PEP 263 coding declaration (`# -*- coding: latin-1 -*-`) picks
    the encoding, and UTF-8 is the default. Raises SyntaxError for a bad
    declaration, LookupError for a codec that is no text encoding (rot13), and
    UnicodeError for bytes the encoding cannot read."""
    with open(path, "rb") as fh:
        raw = fh.read()
    # Python ends every line in \n, the last one too, before it looks for the
    # declaration. Without this, one after a bare \r is seen by Python only.
    raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if not raw.endswith(b"\n"):
        raw += b"\n"
    encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    # "utf-8-sig" when a BOM is present, so the BOM is stripped here; left in,
    # ast.parse rejects it as a stray character.
    return raw.decode(encoding)


def audit(root: str, skip: set[str] | None = None,
          exclude: Sequence[str] = ()) -> AuditResult:
    """Audit one file or directory tree. `exclude` holds globs, matched by
    :func:`excluded` against each file's path relative to `root`."""
    result = AuditResult(roots=[root])
    for path in iter_test_files(root, skip, exclude):
        shown = os.path.relpath(path, root) if os.path.isdir(root) else path
        try:
            source = read_source(path)
        except OSError as exc:
            result.unparsed.append((path, str(exc)))
            continue
        except (LookupError, UnicodeError, SyntaxError) as exc:
            # A file Python itself could not decode is a file the tool did not
            # check, and the report says so. It is not a reason to abandon
            # every other file in the run.
            result.unparsed.append((path, f"cannot decode: {exc}"))
            continue
        try:
            report = analyse_file(source, shown)
        except SyntaxError as exc:
            # Recorded, never swallowed. A file that failed to parse is not a
            # file with no problems.
            result.unparsed.append((path, f"syntax error: {exc}"))
            continue
        except ValueError as exc:
            # ast.parse raises ValueError for source containing null bytes.
            result.unparsed.append((path, f"unparseable: {exc}"))
            continue
        except (RecursionError, MemoryError) as exc:
            # Python's own parser gives up on very deep nesting.
            result.unparsed.append((path, f"too deep to read: {exc}"))
            continue
        if report.too_deep:
            result.unparsed.append((path, f"too deep to read: {', '.join(report.too_deep)} "
                                          f"({report.n_tests} other test(s) checked)"))
        result.findings.extend(report.findings)
        result.suppressed.extend(report.suppressed)
        result.n_tests += report.n_tests
        result.n_files += 1
    return result


def audit_paths(paths: Iterable[str], skip: set[str] | None = None,
                exclude: Sequence[str] = ()) -> AuditResult:
    """Audit several files or trees and merge the results into one verdict."""
    paths = list(paths)
    total = AuditResult()
    for path in paths:
        result = audit(path, skip, exclude)
        if len(paths) > 1 and os.path.isdir(path):
            # Relative to which path? Two trees can both hold a test_api.py.
            for f in result.findings + result.suppressed:
                f.file = os.path.join(path, f.file)
        total.merge(result)
    return total


def to_json(result: AuditResult, indent: int = 1) -> str:
    return json.dumps(result.as_dict(), indent=indent)
