#!/usr/bin/env -S uv run --quiet --no-config --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pillow==12.3.0"]
# ///
"""Exercise the SSH worker offline. No real CLI, keys or provider requests."""
import base64
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from PIL import Image

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location(
    "host", Path(__file__).parent / "scripts" / "nano-banana-host.py"
)
host = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)


def png(color):
    data = io.BytesIO()
    Image.new("RGB", (4, 3), color).save(data, format="PNG")
    return data.getvalue()


class Host(unittest.TestCase):
    def setUp(self):
        mock = patch.object(host.agy_client, "invoke", side_effect=AssertionError("unexpected CLI"))
        mock.start()
        self.addCleanup(mock.stop)
        self.refs = [png("yellow"), png("green")]
        self.job = {
            "protocol": 1,
            "aspect": "4:3",
            "prompt": "keep the sign • åäö\r\n",
            "refs": [base64.b64encode(raw).decode() for raw in self.refs],
        }

    def run_job(self, job, args=("--send",)):
        return host.handle(list(args), io.BytesIO(json.dumps(job).encode()))

    def test_explicit_send_and_exact_request(self):
        with patch.object(host.agy_client, "generate") as gen:
            for args in ((), ("--send", "--send"), ("--allow-metered",)):
                self.assertIn("error", self.run_job(self.job, args))
            for invalid in ({"protocol": 2}, {"prompt": "  "}, {"prompt": "🌳" * 17000},
                            {"aspect": "bad"}, {"refs": ["!bad"]}, {"refs": ["MTIz"]},
                            {"refs": self.job["refs"] * 8}, {"apiKey": "never"}, {"out": "../x"}):
                self.assertIn("error", self.run_job(self.job | invalid))
            gen.assert_not_called()

    def test_check_does_not_generate(self):
        with patch("shutil.which", return_value="/fake/agy"), \
                patch.object(host.agy_client, "eligible", return_value=True) as eligible, \
                patch.object(host.agy_client, "generate") as gen:
            reply = self.run_job(self.job, ["--check"])
            self.assertTrue(reply["ready"])
            self.assertFalse(reply["sent"])
            eligible.assert_called_once()
            gen.assert_not_called()

    def test_reference_order_and_unmodified_output(self):
        def generate(prompt, refs, aspect, report, save):
            self.assertEqual(prompt, self.job["prompt"])
            self.assertEqual(aspect, "4:3")
            self.assertEqual(refs, [("image/png", data) for data in self.refs])
            save("/private/path.PnG", self.refs[1], None, "")
        with patch.object(host.agy_client, "generate", side_effect=generate) as gen:
            reply = self.run_job(self.job)
        gen.assert_called_once()
        self.assertNotIn("/private", json.dumps(reply))
        self.assertEqual(reply["images"], [[".png", hashlib.sha256(self.refs[1]).hexdigest(),
                                           self.job["refs"][1]]])

    def test_incomplete_preserves_files_and_redacts_errors(self):
        def stop(prompt, refs, aspect, report, save):
            report["clientAttempts"] = 1
            save("one.png", self.refs[0], None, "")
            raise RuntimeError("private-message")
        with patch.object(host.agy_client, "generate", side_effect=stop) as gen:
            reply = self.run_job(self.job)
        gen.assert_called_once()
        self.assertEqual(len(reply["images"]), 1)
        self.assertIn("history", reply["error"])
        self.assertNotIn("private-message", json.dumps(reply))


if __name__ == "__main__":
    unittest.main()
