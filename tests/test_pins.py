"""One release, one number: the package, the action's default and the README's pins.
And every action of somebody else is taken at a fixed commit, not at a tag."""
import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


class Pins(unittest.TestCase):
    def test_every_pin_names_the_packaged_version(self):
        version = tomllib.loads(read("pyproject.toml"))["project"]["version"]
        default = re.search(r'\n  version:\n.*?default: "([^"]+)"', read("action.yml"), re.S)
        self.assertEqual(default.group(1), version)
        self.assertEqual(re.findall(r"(?:rev: |SuiteAudit@)v([\d.]+)", read("README.md")), [version] * 2)
        self.assertIn(f"\n## [{version}] - ", read("CHANGELOG.md"))

    def test_every_action_is_pinned_to_a_commit(self):
        files = [ROOT / "action.yml", *sorted((ROOT / ".github/workflows").glob("*.yml"))]
        uses = [(f.name, line.split("uses:")[1].split()[0])
                for f in files for line in f.read_text(encoding="utf-8").splitlines()
                if re.match(r"\s*(- )?uses:", line)]
        self.assertIn("action.yml", {name for name, _ in uses})
        loose = [u for u in uses if not re.fullmatch(r"\./.*|[^@]+@[0-9a-f]{40}", u[1])]
        self.assertEqual(loose, [])


if __name__ == "__main__":
    unittest.main()
