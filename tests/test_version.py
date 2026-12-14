import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class VersionTest(unittest.TestCase):
    def test_reads_the_installed_version_without_setuptools(self):
        # setuptools 81 and later don't ship pkg_resources, and setuptools isn't a runtime dependency: reading the
        # version must need neither. A fresh interpreter, so other tests' imports can't hide a regression.
        code = (
            "import sys; sys.modules['pkg_resources'] = None; sys.modules['setuptools'] = None; "
            "from abxr.version import version; print(version)"
        )
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

        version = result.stdout.strip()
        if version == "unknown":
            self.skipTest("abxrfpt isn't installed (pip install -e .), so there's no version to read")
        self.assertEqual(declared_version(), version)

    def test_the_version_is_set_only_in_pyproject(self):
        # setup.py once still said 0.7.0 when 0.8.0 shipped: setuptools took pyproject's, but the two drift.
        self.assertIsNone(re.search(r"\bversion\s*=", (ROOT / "setup.py").read_text()))

    def test_the_release_build_uses_pyprojects_version(self):
        # The publish workflow builds with `python setup.py sdist bdist_wheel`.
        try:
            import setuptools  # noqa: F401
        except ImportError:
            self.skipTest("setuptools isn't installed, so setup.py can't run")
        result = subprocess.run([sys.executable, "setup.py", "--version"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(declared_version(), result.stdout.strip().splitlines()[-1])


def declared_version():
    return re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.M).group(1)


if __name__ == "__main__":
    unittest.main()
