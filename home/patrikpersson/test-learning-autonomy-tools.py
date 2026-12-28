"""Offline unit tests for papercuts, workspace-agenda, pregate-run, and skill-telemetry."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(os.environ.get("TEST_SCRIPTS_DIR") or (Path(__file__).parent / "scripts"))


class LearningAndAutonomyToolsTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def run_py(self, script, *args, data="", env_extra=None, ok=True):
        env = dict(os.environ, HOME=str(self.root))
        if env_extra:
            env.update(env_extra)
        r = subprocess.run(
            [sys.executable, "-IB", str(SCRIPTS / script), *args],
            env=env,
            input=data,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r.returncode == 0, ok, f"{script} {args} -> rc={r.returncode} out={r.stdout!r} err={r.stderr!r}")
        return r

    def test_papercuts_dedup_and_hard_closure_gate(self):
        store = str(self.root / "pc.jsonl")
        r1 = json.loads(self.run_py("papercuts.py", "--store", store, "add", "Atuin returns duplicate compaction copies", "--area", "worklog", "--thread", "t1", "--skill", "worklog").stdout)
        self.assertEqual(r1["action"], "created")
        pid = r1["item"]["id"]

        # Similar title in another thread merges instead of creating duplicate
        r2 = json.loads(self.run_py("papercuts.py", "--store", store, "add", "Atuin returns duplicate compaction copies in search", "--area", "worklog", "--thread", "t2").stdout)
        self.assertEqual(r2["action"], "merged")
        self.assertEqual(r2["item"]["id"], pid)
        self.assertEqual(len(r2["item"]["threads"]), 2)

        # Cannot close before assessment
        self.run_py("papercuts.py", "--store", store, "close", pid, ok=False)
        # Cannot close when latest assessment is unchanged / worse / too-early
        for bad in ("too-early", "unchanged", "worse"):
            self.run_py("papercuts.py", "--store", store, "assess", pid, "--outcome", bad)
            self.run_py("papercuts.py", "--store", store, "close", pid, ok=False)
        # Can close only after verified improvement
        self.run_py("papercuts.py", "--store", store, "assess", pid, "--outcome", "improved", "--fix", "dedup patch")
        closed = json.loads(self.run_py("papercuts.py", "--store", store, "close", pid).stdout)
        self.assertEqual(closed["status"], "closed")

    def test_workspace_agenda_revisions_and_transport(self):
        ws1 = self.root / "repo1"
        ws2 = self.root / "repo2"
        ws1.mkdir()
        ws2.mkdir()
        ag_dir = str(self.root / "agendas")
        env = {"WORKSPACE_AGENDA_DIR": ag_dir}

        a1 = json.loads(self.run_py("workspace-agenda.py", "--workspace", str(ws1), "add", "Ship goal gates", "--status", "doing", "--expected-revision", "0", env_extra=env).stdout)
        self.assertEqual(a1["revision"], 1)
        # Stale revision rejected
        self.run_py("workspace-agenda.py", "--workspace", str(ws1), "add", "Stale write", "--expected-revision", "0", env_extra=env, ok=False)
        # Render includes active item
        rendered = self.run_py("workspace-agenda.py", "--workspace", str(ws1), "render", env_extra=env).stdout
        self.assertIn("Ship goal gates", rendered)
        # Transport move to ws2
        tr = json.loads(self.run_py("workspace-agenda.py", "--workspace", str(ws1), "transport", "move", str(ws2), env_extra=env).stdout)
        self.assertEqual(tr["transferred"], 1)
        self.assertEqual(self.run_py("workspace-agenda.py", "--workspace", str(ws1), "render", env_extra=env).stdout.strip(), "")
        self.assertIn("Ship goal gates", self.run_py("workspace-agenda.py", "--workspace", str(ws2), "render", env_extra=env).stdout)

    def test_pregate_run_skips_unchanged_and_passes_diff_on_change(self):
        state = str(self.root / "pregate")
        src = self.root / "status.txt"
        marker = self.root / "woke.txt"
        src.write_text("v1\n", encoding="utf-8")
        action = [sys.executable, "-c", f"import os, pathlib; pathlib.Path({str(marker)!r}).write_text(pathlib.Path(os.environ['PREGATE_DIFF_FILE']).read_text())"]

        # Initial run records baseline without waking
        r1 = json.loads(self.run_py("pregate-run.py", "--state-dir", state, "--name", "j1", "--probe", f"cat {src}", "--json", "--", *action).stdout)
        self.assertFalse(r1["woke"])
        self.assertFalse(marker.exists())

        # Unchanged -> skips cheaply
        r2 = json.loads(self.run_py("pregate-run.py", "--state-dir", state, "--name", "j1", "--probe", f"cat {src}", "--json", "--", *action).stdout)
        self.assertFalse(r2["woke"])
        self.assertEqual(r2["reason"], "unchanged")

        # Changed -> wakes and injects unified diff
        src.write_text("v2\n", encoding="utf-8")
        r3 = json.loads(self.run_py("pregate-run.py", "--state-dir", state, "--name", "j1", "--probe", f"cat {src}", "--json", "--", *action).stdout)
        self.assertTrue(r3["woke"])
        self.assertIn("+v2", marker.read_text(encoding="utf-8"))

        # wakeAgent:false suppresses even if content differs
        r4 = json.loads(self.run_py("pregate-run.py", "--state-dir", state, "--name", "j1", "--probe", "echo '{\"wakeAgent\":false}'", "--json", "--", *action).stdout)
        self.assertFalse(r4["woke"])
        self.assertEqual(r4["reason"], "suppressed_by_probe")

    def test_skill_telemetry_skips_background_and_subagents(self):
        log = str(self.root / "skill-usage.jsonl")
        env = {"SKILL_TELEMETRY_LOG": log, "T3CODE_THREAD_ID": "t-main"}
        # Foreground read -> logged
        self.run_py(
            "skill-telemetry.py", "hook", "claude",
            data=json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/home/u/.agents/skills/browser/SKILL.md"}}),
            env_extra=env,
        )
        # Subagent read -> MUST be ignored (no observer effect!)
        self.run_py(
            "skill-telemetry.py", "hook", "claude",
            data=json.dumps({"agent_id": "sub-1", "tool_name": "Read", "tool_input": {"file_path": "/home/u/.agents/skills/browser/SKILL.md"}}),
            env_extra=env,
        )
        # Background review / fork -> MUST be ignored
        self.run_py(
            "skill-telemetry.py", "hook", "agy",
            data=json.dumps({"source": "background_review", "toolCall": {"name": "read_file", "args": {"Path": "/home/u/.agents/skills/worklog/SKILL.md"}}}),
            env_extra=env,
        )
        rep = json.loads(self.run_py("skill-telemetry.py", "--log", log, "report", "--json").stdout)
        self.assertEqual(len(rep["skills"]), 1)
        self.assertEqual(rep["skills"][0]["skill"], "browser")
        self.assertEqual(rep["skills"][0]["foreground_uses"], 1)


if __name__ == "__main__":
    unittest.main()
