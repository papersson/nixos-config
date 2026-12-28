"""Offline checks for goal-bookmark.py using invented conversations only."""
import hashlib
import sqlite3
import time
import json
import os
from pathlib import Path
from datetime import datetime, timezone
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).parent / "scripts/goal-bookmark.py"
ENTRY = {"words": "Keep the whole page", "reading": "Create a poster.", "reference": "sample.pdf"}
WHY = "Can the converter produce a usable page without manual repairs?"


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

    def test_purpose_survives_a_new_step_but_not_a_new_goal(self):
        record = dict(ENTRY, purpose=WHY)
        self.cli("set", data=json.dumps(record))
        update = self.cli("now", data="Inspect the first export.")
        self.assertEqual(json.loads(update.splitlines()[-1]),
                         dict(record, reading="Inspect the first export."))
        for action in ("show", "handoff", "check"):
            message = self.cli(action)
            self.assertIn(WHY, message)
            self.assertIn(ENTRY["words"], message)
            self.assertIn(ENTRY["reference"], message)
        self.cli("set", data=json.dumps(dict(ENTRY, purpose="Teach a reader to use the page.")))
        self.assertNotIn(WHY, self.cli("check"))

    def test_legacy_record_and_invalid_purpose(self):
        self.cli("set", data=json.dumps(ENTRY))
        self.assertIn("recover", self.cli("handoff").lower())
        self.assertIn("unanswered", self.cli("handoff"))
        self.assertIn("establish", self.cli("check"))
        for bad in (False, None, "two\nlines", "x" * 801):
            self.cli("set", data=json.dumps(dict(ENTRY, purpose=bad)), ok=False)
        self.assertEqual(json.loads(self.cli("show").splitlines()[-1]), ENTRY)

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



class Hooks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        root = self.home / ".t3"
        (root / "userdata").mkdir(parents=True)
        self.env = dict(HOME=str(self.home), T3CODE_HOME=str(root), T3CODE_THREAD_ID="one")
        self.db = sqlite3.connect(root / "userdata/statev2.sqlite")
        self.addCleanup(self.db.close)
        for name, columns in [
            ("threads", "thread_id, active_provider_thread_id, payload_json, deleted_at, archived_at"),
            ("provider_threads", "thread_id, provider_thread_id, driver, payload_json"),
            ("messages", "thread_id, role, created_at, payload_json"),
            ("subagents", "thread_id, status"),
        ]:
            self.sql(f"CREATE TABLE orchestration_v2_projection_{name} ({columns})")
        self.sql("INSERT INTO orchestration_v2_projection_threads VALUES ('one','p','{}',NULL,NULL)")
        self.sql("""INSERT INTO orchestration_v2_projection_provider_threads
                    VALUES ('one','p','codex','{"nativeThreadRef":{"nativeId":"ours"}}')""")
        self.cli("set", data=json.dumps(ENTRY))
        self.path, = (self.home / ".local/state/goal-bookmarks").glob("*.json")

    def sql(self, stmt, params=()):
        self.db.execute(stmt, params)
        self.db.commit()

    def cli(self, *args, data=""):
        r = subprocess.run([sys.executable, "-IB", SCRIPT, *args], env=self.env, input=data,
                           capture_output=True, text=True, timeout=4, check=True)
        self.assertEqual(r.stderr, "")
        return r.stdout

    def event(self, name="SessionStart", app="codex", **kw):
        if app == "agy":
            event = dict(hookEventName=name, conversationId="ours")
        else:
            event = dict(hook_event_name=name, session_id="ours",
                         transcript_path="rollout-date-ours.jsonl" if app == "codex" else "ours.jsonl")
        event.update(kw)
        out = self.cli("hook", app, data=json.dumps(event))
        return json.loads(out or "{}")

    def age(self, seconds):
        at = time.time() - seconds
        os.utime(self.path, (at, at))

    def test_codex_compact_resume_and_isolation(self):
        self.env.pop("T3CODE_THREAD_ID")
        self.assertIn(ENTRY["words"], str(self.event(source="compact")))
        self.assertIn("sample.pdf", str(self.event(source="resume")))
        for bad in (dict(agent_id="a"), dict(agentId="b"), dict(source="fork"),
                    dict(transcript_path=None), dict(transcript_path="rollout-notours.jsonl"),
                    dict(session_id="script", transcript_path="rollout-script.jsonl")):
            self.assertFalse(self.event(**bad))
        self.env["T3CODE_THREAD_ID"] = "other"
        self.assertFalse(self.event())
        self.env["T3CODE_THREAD_ID"] = "one"
        self.sql("""UPDATE orchestration_v2_projection_threads
                    SET payload_json='{"lineage":{"relationshipToParent":"subagent"}}'""")
        self.assertFalse(self.event())
        self.sql("UPDATE orchestration_v2_projection_threads SET payload_json='{}', archived_at='now'")
        self.assertFalse(self.event())
        self.sql("UPDATE orchestration_v2_projection_threads SET archived_at=NULL, active_provider_thread_id='new'")
        self.assertFalse(self.event())

    def test_cadence_handoff_and_correction(self):
        self.age(44 * 60)
        self.assertFalse(self.event("PostToolUse"))
        self.age(46 * 60)
        self.assertIn(ENTRY["words"], str(self.event("PostToolUse")))
        self.assertFalse(self.event("UserPromptSubmit"))
        self.assertIn("handoff", str(self.event("PostToolUse", tool_name="mcp__t3__delegate_task")))
        self.sql("""INSERT INTO orchestration_v2_projection_messages VALUES
                    ('one','user','2099-12-01T10:01:00Z','{"createdBy":"user"}')""")
        out = self.event(source="compact")
        self.assertIn("newer request", str(out))
        self.assertNotIn(ENTRY["words"], str(out))
        self.assertFalse(self.event("Stop"))

    def test_recent_assent_withholds_previous_interpretation_on_all_providers(self):
        for app, driver, kind in (("codex", "codex", "UserPromptSubmit"),
                                  ("claude", "claudeAgent", "UserPromptSubmit"),
                                  ("agy", "antigravity", "PreInvocation")):
            with self.subTest(app=app):
                self.sql("UPDATE orchestration_v2_projection_provider_threads SET driver=?", (driver,))
                self.sql("DELETE FROM orchestration_v2_projection_messages")
                self.cli("set", data=json.dumps(dict(ENTRY, purpose=WHY)))
                self.age(12)
                self.assertIn(WHY, str(self.event(app=app)))
                os.utime(self.path.with_suffix(".shown"), (time.time()-7,)*2)
                stamp = datetime.fromtimestamp(time.time()-2, timezone.utc).isoformat()
                self.sql("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?)",
                         ("one", "user", stamp, '{"createdBy":"agent"}'))
                self.assertFalse(self.event(kind, app))
                self.sql("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?)",
                         ("one", "user", stamp, '{"createdBy":"user"}'))
                out = str(self.event(kind, app))
                self.assertIn("short approval", out)
                self.assertIn("proposal", out)
                self.assertNotIn(WHY, out)
                self.assertFalse(self.event(kind, app))
                self.cli("set", data='{"reading":"Latest choice", "purpose":"Measure readability"}')
                self.assertIn("Measure readability", str(self.event(app=app)))

    def test_purpose_in_handoff_and_stop_without_marking_it_done(self):
        for app, driver, tool in (("codex", "codex", "mcp__t3__delegate_task"),
                                  ("claude", "claudeAgent", "Agent"),
                                  ("agy", "antigravity", "invoke_subagent")):
            with self.subTest(app=app):
                self.sql("UPDATE orchestration_v2_projection_provider_threads SET driver=?", (driver,))
                self.cli("set", data=json.dumps(dict(ENTRY, purpose=WHY)))
                self.assertIn("unanswered", self.cli("handoff"))
                event = self.event("PostToolUse", app, tool_name=tool, toolCall={"name": tool})
                if app == "agy":
                    self.assertFalse(event)
                    event = self.event("PreInvocation", app)
                self.assertIn("handoff", str(event))
                self.assertIn(WHY, str(event))
                self.age(1250)
                final = self.event("Stop", app)
                self.assertIn("establish", final["reason"])
                self.assertIn(WHY, final["reason"])
                self.assertFalse(self.event("Stop", app))

    def test_once_only_stop_and_check(self):
        self.assertFalse(self.event("Stop"))
        self.age(1250)
        self.assertFalse(self.event("Stop", stop_hook_active=True))
        self.assertFalse(self.event("Stop", terminationReason="USER_CANCELED"))
        self.sql("INSERT INTO orchestration_v2_projection_subagents VALUES ('one','running')")
        self.assertFalse(self.event("Stop"))
        self.sql("DELETE FROM orchestration_v2_projection_subagents")
        self.assertEqual(self.event("Stop")["decision"], "block")
        self.assertFalse(self.event("Stop"))
        self.cli("now", data="New goal")
        self.age(1250)
        self.assertIn("New goal", self.cli("check"))
        self.assertFalse(self.event("Stop"))

    def test_claude_and_antigravity(self):
        self.assertFalse(self.event(app="claude"))
        self.sql("UPDATE orchestration_v2_projection_provider_threads SET driver='claudeAgent'")
        self.assertIn("additionalContext", self.event(app="claude")["hookSpecificOutput"])
        self.assertFalse(self.event(app="claude", transcript_path="child.jsonl"))
        self.sql("UPDATE orchestration_v2_projection_provider_threads SET driver='antigravity'")
        self.assertFalse(self.event("PreInvocation", "agy", conversationId="script"))
        self.assertFalse(self.event("PostToolUse", "agy", toolCall={"name": "invoke_subagent"}))
        msg = self.event("PreInvocation", "agy")["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("handoff", msg)
        self.assertFalse(self.event("PreInvocation", "agy"))
        self.age(1400)
        self.assertEqual(self.event("Stop", "agy")["decision"], "continue")
        self.assertFalse(self.event("Stop", "agy"))

    def test_project_opt_out_and_missing_state(self):
        self.env["FIND_HIDE"] = "restricted"
        self.assertFalse(self.event())
        self.env.pop("FIND_HIDE")
        key = hashlib.sha256(str(self.home / "Code/transcripts").encode()).hexdigest()
        file = self.home / ".local/state/transcripts/continuity" / (key + ".json")
        file.parent.mkdir(parents=True)
        file.write_text('{"thread":"one"}')
        self.assertFalse(self.event())
        file.write_text('{"thread":"two"}')
        self.assertTrue(self.event())
        self.assertEqual(self.cli("hook", "codex", data="{"), "")
        self.cli("clear")
        self.assertFalse(self.event())
        self.assertEqual(self.cli("hook", "agy", data="{").strip(), "{}")

    def test_install_preserves_existing_hooks_and_is_idempotent(self):
        script = SCRIPT.with_name("install-goal-hooks.py")
        file = self.home / ".codex/hooks.json"
        file.parent.mkdir()
        original = {"hooks": [{"type": "command", "command": "existing"}]}
        file.write_text(json.dumps({"hooks": {"SessionStart": [original]}}))
        profile = self.home / ".t3/userdata/providers/antigravity/example/config"
        profile.mkdir(parents=True)
        for _ in range(2):
            subprocess.run([sys.executable, "-IB", script], env=self.env, check=True)
        handlers = json.loads(file.read_bytes())["hooks"]
        self.assertEqual(handlers["SessionStart"][0], original)
        self.assertEqual(sum(map(len, handlers.values())), 5)
        self.assertTrue((profile / "plugins/goal-bookmark/hooks.json").exists())
        self.assertFalse((profile / "hooks.json").exists())


if __name__ == "__main__":
    unittest.main()
