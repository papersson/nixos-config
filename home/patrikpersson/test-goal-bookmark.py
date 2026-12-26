"""Offline checks for goal-bookmark.py using invented conversations only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).parent / "scripts/goal-bookmark.py"
ENTRY = {"words": "Keep the whole page", "reading": "Create a poster.", "reference": "sample.pdf"}


class Bookmark(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)

    def cli(self, action, thread="one", data="", t3="a", ok=True):
        env = dict(HOME=str(self.home), T3CODE_HOME=t3, T3CODE_THREAD_ID=thread)
        proc = subprocess.run([sys.executable, "-IB", SCRIPT, action], env=env, input=data,
                              capture_output=True, text=True, timeout=5)
        self.assertEqual(proc.returncode == 0, ok, proc.stderr)
        return proc.stdout

    def test_resume_and_correction(self):
        self.cli("set", data=json.dumps(ENTRY))
        self.cli("now", data="Use the new title.\n")
        result = self.cli("show")
        self.assertIn("corrections take precedence", result)
        self.assertEqual(json.loads(result.splitlines()[-1]), dict(ENTRY, reading="Use the new title."))
        self.cli("set", data='{"reading":"New task"}')
        self.assertNotIn(ENTRY["words"], self.cli("show"))
        self.cli("clear")
        self.assertIn("No saved", self.cli("show"))

    def test_isolation_and_permissions(self):
        self.cli("set", data=json.dumps(ENTRY))
        self.assertIn("No saved", self.cli("show", thread="two"))
        self.assertIn("No saved", self.cli("show", t3="b"))
        self.cli("show", thread="", ok=False)
        path, = self.home.rglob("*.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        path.chmod(0o644)
        self.cli("show", ok=False)

    def test_bad_input_preserves_previous(self):
        self.cli("set", data=json.dumps(ENTRY))
        for bad in ["{", "{}", "[]", '{"reading":3}', '{"reading":"x","extra":0}']:
            self.cli("set", data=bad, ok=False)
        self.cli("now", data="x"*900, ok=False)
        self.assertIn(ENTRY["words"], self.cli("show"))


if __name__ == "__main__":
    unittest.main()
