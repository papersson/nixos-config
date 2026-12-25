"""Run: python3 home/patrikpersson/test-patrik-away-note.py"""
import json, os, sqlite3, subprocess, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOOK = Path(__file__).parent / "scripts/patrik-away-note.py"


class T(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(); self.root = Path(self.d.name)
        (self.root / "userdata").mkdir()
        self.db = sqlite3.connect(self.root / "userdata/statev2.sqlite")
        self.db.execute("create table orchestration_v2_projection_threads(thread_id, payload_json)")
        self.db.execute("create table orchestration_v2_projection_provider_threads(provider_thread_id, payload_json)")
        self.db.execute("create table orchestration_v2_projection_messages(thread_id, role, created_at, payload_json)")
        self.thread("t")

    def tearDown(self):
        self.db.close(); self.d.cleanup()

    def thread(self, t, rel=None):
        self.db.execute("insert into orchestration_v2_projection_threads values(?,?)", (t, json.dumps({"activeProviderThreadId": "p" + t, "lineage": {"relationshipToParent": rel}})))
        self.db.execute("insert into orchestration_v2_projection_provider_threads values(?,?)", ("p" + t, json.dumps({"nativeThreadRef": {"nativeId": "own"}}))); self.db.commit()

    def wrote(self, hours, by="user", t="t"):
        at = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
        self.db.execute("insert into orchestration_v2_projection_messages values(?,?,?,?)", (t, "user", at, json.dumps({"createdBy": by}))); self.db.commit()

    def run_hook(self, event="PostToolUse", t="t", raw=None, **extra):
        env = {**os.environ, "T3CODE_HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state")}
        env.pop("T3CODE_THREAD_ID", None)
        if t: env["T3CODE_THREAD_ID"] = t
        r = subprocess.run([sys.executable, HOOK], input=raw or json.dumps({"hook_event_name": event, "session_id": "own", **extra}), env=env, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout else None

    def test_recent_is_silent(self):
        self.wrote(9); self.wrote(0.9); self.assertIsNone(self.run_hook())

    def test_a_script_started_from_the_tab_is_silent(self):
        self.wrote(9); self.assertIsNone(self.run_hook("UserPromptSubmit", session_id="script")); self.assertIn("9 hours", self.run_hook("UserPromptSubmit"))

    def test_agent_messages_do_not_count(self):
        self.wrote(9); self.wrote(0.1, by="agent"); self.assertIn("9 hours", self.run_hook("UserPromptSubmit"))

    def test_never_wrote(self):
        self.wrote(0.1, by="agent"); self.assertIn("never written", self.run_hook())

    def test_long_run_told_once_until_patrik_returns(self):
        self.wrote(2); self.assertIsNotNone(self.run_hook()); self.assertIsNone(self.run_hook())
        self.wrote(1.2); self.assertIsNotNone(self.run_hook())

    def test_every_wake_is_told(self):
        self.wrote(2); self.assertIsNotNone(self.run_hook("UserPromptSubmit")); self.assertIsNotNone(self.run_hook("UserPromptSubmit"))

    def test_long_run_repeats_after_three_hours(self):
        self.wrote(5); self.run_hook(); f = next(p for p in (self.root / "state/patrik-away-note").iterdir() if p.name != "log.jsonl")
        told, at = f.read_text().split("\n"); f.write_text(f"{float(told) - 3.1 * 3600}\n{at}"); self.assertIsNotNone(self.run_hook())

    def test_silent_for_other_readers(self):
        self.thread("child", "subagent"); self.assertIsNone(self.run_hook(t="child"))
        self.wrote(9); self.assertIsNone(self.run_hook(agent_id="x")); self.assertIsNone(self.run_hook(t=None)); self.assertIsNone(self.run_hook(t="unknown"))

    def test_problems_are_silent(self):
        self.assertIsNone(self.run_hook(raw="not json"))
        (self.root / "userdata/statev2.sqlite").unlink(); self.assertIsNone(self.run_hook())


unittest.main()
