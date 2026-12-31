# Principles
Checked: 2026-12-31

## Product principles
- Names the tests of a Python project that cannot fail, whatever the code does. Every high finding can be confirmed by
  reading the line it points to.
- Reads and never runs: no test and no program of the project is started, so it can be pointed at code nobody trusts.
- Quiet rather than thorough. When the line alone cannot decide, it says nothing. A checker with false alarms is switched
  off, and then it finds nothing.
- Checking nothing is no success: a run without tests ends with `NO DATA` and an error.
- It never says that a test is good. No finding means only that the test is not plainly unable to fail.

## Design principles
- Everything is decided from the syntax tree (`src/suiteaudit/detectors.py`). Constants are worked out by a short list of
  operations written out there, never by handing text to Python.
- No dependencies (`pyproject.toml`): it has to install in somebody else's pipeline at the first try, and nobody else's
  package runs there with it.
- Finding and judging are apart: `src/suiteaudit/detectors.py` reports, `src/suiteaudit/audit.py` gives the verdict. What
  was set aside by a comment is counted and listed, and never changes `NO DATA`.
- The tool must pass its own check, and the pipeline proves each time that the check can also fail
  (`.github/workflows/ci.yml`).
- A finding is only set aside on evidence. A helper counts when the test calls it, it is in the same file, and an assertion
  that can fail runs in it (`Helpers` in `src/suiteaudit/detectors.py`); a name that looks like an assertion is none.
- Every table of measurements in the README comes from `tools/case_study.py`, which fetches thirteen projects at fixed
  commits and measures again. What we found by reading findings one by one, the README says so.

## Threat model
Worth protecting: the pipelines of the people who install it, and their trust in the verdict. Who could do harm: the author
of a pull request that is being checked, somebody who gets hold of the release, and our own next rule that flags honest
tests. Left out on purpose: tests that run and could fail but check too little; finding those needs the tests to be run
against changed code.

| What could go wrong | What stops it | Proof |
| :-- | :-- | :-- |
| A stranger's test file runs code on the machine that checks it | Files are parsed, never loaded, and constants are worked out by our own list of operations | `tests/test_audit.py::test_nothing_in_an_audited_folder_is_ever_executed` |
| A suite passes although nothing was looked at | `NO DATA` is an error, also when a comment or `--exclude` took everything away | `tests/test_audit.py::test_suppression_cannot_turn_no_data_into_pass` and `tests/test_cli.py::test_no_data_exits_1_by_default` |
| A pull request hides an empty test behind an ignore comment | The report names every finding that was set aside and counts them | `tests/test_cli.py::test_text_report_mentions_set_aside_findings` |
| An empty test passes because something in it looks like an assertion | A helper has to be called and an assertion that can fail has to run in it; mentions, nouns, dead code and unawaited coroutines count for nothing | `tests/test_detectors.py::test_a_helper_that_is_not_called` and `tests/test_detectors.py::test_a_helper_whose_assertion_cannot_fail` |
| Honest tests are called unable to fail, and the tool is switched off | About half of the tests hold shapes that must stay without a finding, most of them met in real projects | `tests/test_detectors.py::test_contract_test_that_calls_the_system_is_not_flagged` and `tests/test_detectors.py::test_a_helper_reached_through_other_helpers` |
| One very deeply nested line stops the whole run with a traceback, and the other files are never checked | That test is listed as too deep to read; the rest of its file and the other files are checked, and the verdict is no pass | `tests/test_audit.py::test_a_deeply_nested_line_is_recorded_not_fatal` and `tests/test_audit.py::test_a_deep_line_hides_only_its_own_test` |
| A changed tool or package reaches everybody who uses the GitHub Action | Every action we use, in `action.yml` and in our own workflows, is pinned to an exact commit | `tests/test_pins.py::test_every_action_is_pinned_to_a_commit` |
| Somebody else publishes a version under our name | No key is stored anywhere; only a version tag in this repository can publish, after the whole suite has passed | `.github/workflows/release.yml` |
