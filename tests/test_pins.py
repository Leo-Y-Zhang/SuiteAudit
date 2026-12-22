"""One release, one number: the package, the action's default and the README's pins."""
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


if __name__ == "__main__":
    unittest.main()
