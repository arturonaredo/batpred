"""Exercise the domestic release gate on real Git objects, without network access."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from check_home_release import check_release


class HomeReleaseTest(unittest.TestCase):
    """A detached update must retain both the release history and its regression cases."""

    def test_release_history_and_registered_cases(self):
        """Catch a missing parent, dropped test and retained but unregistered test."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                """Create temporary, unsigned history independent of the operator identity."""
                return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", *args], cwd=root).decode().strip()

            git("init", "-q")
            git("commit", "--allow-empty", "-qm", "base")
            installed = git("rev-parse", "HEAD")
            test = root / "apps/predbat/tests/test_feature.py"
            test.parent.mkdir(parents=True)
            cases = {"feature": ["test_behaviour"]}
            test.write_text("def test_behaviour(): pass\ndef run_feature_tests(): test_behaviour()\n")
            git("add", "apps/predbat/tests/test_feature.py")
            git("commit", "-qm", "feature")
            canonical = git("rev-parse", "HEAD")
            check_release(root, canonical, installed, canonical, cases)
            with self.assertRaises(ValueError):
                check_release(root, installed, installed, canonical, cases)
            with self.assertRaises(ValueError):
                check_release(root, installed, canonical, installed, cases)
            for content in ("def run_feature_tests(): test_behaviour()\n", "def test_behaviour(): pass\ndef run_feature_tests(): pass\n"):
                test.write_text(content)
                git("commit", "-qam", "missing regression")
                with self.assertRaises(ValueError):
                    check_release(root, git("rev-parse", "HEAD"), installed, canonical, cases)
