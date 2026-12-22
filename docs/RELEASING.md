# Releasing

Publishing is the owner's step, every time. The pipeline builds, checks and
publishes on a version tag; nothing is published without one.

## One-time setup (before the first tag)

1. **PyPI account.** Sign in or register at https://pypi.org, then enable
   two-factor authentication under Account settings. PyPI requires 2FA for
   every account before it will accept an upload.
2. **Pending trusted publisher.** On PyPI open Account settings, then
   Publishing, and add a pending publisher with exactly these values:

   | field | value |
   |---|---|
   | PyPI project name | `suiteaudit` |
   | Owner | `Leo-Y-Zhang` |
   | Repository name | `SuiteAudit` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

   A pending publisher does not reserve the name; it becomes real on the
   first successful publish. Nothing else on PyPI needs an API token.
3. **GitHub environment.** In the repository, Settings, then Environments,
   create an environment named `pypi`. Optionally add yourself as a required
   reviewer so every publish waits for one click.

## Each release

1. Update `version` in `pyproject.toml`, the `version` default in `action.yml`
   and the two pins in `README.md`, and add the section to `CHANGELOG.md`
   (`tests/test_pins.py` compares them). Commit on `main`; CI must be green.
2. Tag and push the tag:

   ```
   git tag v0.1.1
   git push origin v0.1.1
   ```

   The Release workflow then: checks the tag matches the version, runs the
   unit tests, builds the sdist and wheel, runs `twine check`, installs the
   wheel into a fresh environment and runs it, publishes to PyPI through the
   `pypi` environment, and creates the GitHub release with the artifacts
   attached.
3. Confirm: `pip install suiteaudit==0.1.1` in a fresh environment, then
   `suiteaudit --version`.

The workflow's actions are pinned to commit SHAs, with the tag each was
taken from in a comment. To move one, resolve the new tag with
`git ls-remote https://github.com/<owner>/<action> 'refs/tags/<tag>*'` and
replace both the SHA and the comment. An annotated tag prints two lines: use
the one ending in `^{}`, which is the commit; the other is the SHA of the
tag object, not of a commit (`pypa/gh-action-pypi-publish` tags are
annotated).

## GitHub Marketplace (the action)

The listing follows a release only when it is told to: after each release, open it on GitHub, choose Edit, tick "Publish this
Action to the GitHub Marketplace", accept the terms, pick a category
(Continuous integration or Code quality) and publish. This needs two-factor
authentication on the GitHub account. The action's `version` input default in
`action.yml` should match the release being listed.

## pre-commit

Consumers pin an immutable `rev`, so the tag above is what makes the hook
usable:

```yaml
repos:
  - repo: https://github.com/Leo-Y-Zhang/SuiteAudit
    rev: v0.1.1
    hooks:
      - id: suiteaudit
```
