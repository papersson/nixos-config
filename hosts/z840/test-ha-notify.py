"""Offline unit tests for hosts/z840/ha-notify.py (quiet hours, digest flush, [SILENT] filter)."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

SCRIPT = Path(os.environ.get("HA_NOTIFY_SCRIPT") or (Path(__file__).parent / "ha-notify.py"))


class _CaptureServer:
    def __init__(self):
        self.received = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8")
                parent.received.append(json.loads(body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *_args):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/api/webhook/z840_notify"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class HaNotifyTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.queue = self.root / "queue.jsonl"
        self.srv = _CaptureServer()
        self.addCleanup(self.srv.close)

    def run_notify(self, *args, ok=True):
        r = subprocess.run(
            [sys.executable, "-IB", str(SCRIPT), "--webhook", self.srv.url, "--queue", str(self.queue), *args],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        return r

    def test_silent_tokens_suppressed(self):
        for msg in ("[SILENT]", "NO_REPLY", "  \u200b[SILENT]\u200b ", "[SLENT]", "[静默]", "   "):
            self.run_notify("--now", "2026-12-28T14:00:00+01:00", "Agent", msg)
        self.assertEqual(self.srv.received, [])
        self.assertFalse(self.queue.exists())

    def test_daytime_sends_immediately_and_backward_compatible(self):
        self.run_notify("--now", "2026-12-28T14:00:00+01:00", "Build green")
        self.run_notify("--now", "2026-12-28T14:05:00+01:00", "CI", "Tests passed")
        self.assertEqual(len(self.srv.received), 2)
        self.assertEqual(self.srv.received[0], {"title": "z840", "message": "Build green"})
        self.assertEqual(self.srv.received[1], {"title": "CI", "message": "Tests passed"})

    def test_quiet_hours_queues_and_urgent_bypasses_and_flush_digests(self):
        # 23:15 Stockholm -> queued
        self.run_notify("--now", "2026-12-28T23:15:00+01:00", "Jobs", "Report 1 ready")
        self.run_notify("--now", "2026-12-29T02:10:00+01:00", "Jobs", "Report 2 ready")
        self.assertEqual(self.srv.received, [])
        self.assertTrue(self.queue.exists())

        # --urgent at 02:15 bypasses quiet hours immediately
        self.run_notify("--urgent", "--now", "2026-12-29T02:15:00+01:00", "ZFS", "Pool degraded")
        self.assertEqual(len(self.srv.received), 1)
        self.assertEqual(self.srv.received[0]["title"], "ZFS")

        # 07:30 flush delivers one combined digest and clears queue
        self.run_notify("--flush", "--now", "2026-12-29T07:30:00+01:00")
        self.assertEqual(len(self.srv.received), 2)
        self.assertIn("morning digest (2 notices)", self.srv.received[1]["title"])
        self.assertIn("Report 1 ready", self.srv.received[1]["message"])
        self.assertIn("Report 2 ready", self.srv.received[1]["message"])
        self.assertFalse(self.queue.exists())


if __name__ == "__main__":
    unittest.main()
