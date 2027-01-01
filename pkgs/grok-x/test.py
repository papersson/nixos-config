"""Offline gate for the actual grok-x command, including both observed CLI outcomes."""
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

script = Path(sys.argv.pop(1)) if len(sys.argv) > 1 else Path(__file__).with_name("search.py")
loader = importlib.machinery.SourceFileLoader("grok_x", str(script))
module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(module)

URL = "https://x.com/Example/status/123"
STATUS = dict(status="ok", plan="Plus", period="weekly", usedPercent=0.25,
              resetsAt="2027-01-05T08:54:43Z", partialFailure=None,
              payAsYouGo={"mode": "unlimited", "usedCents": 0})
CONFIG = dict(grokVersion="1.0.122", projectRoot=None, projectInstructions=[],
              skills=[{"source": {"type": "bundled"}}], hooks=[], mcpServers=[], plugins=[])
MODELS = "You are logged in with grok.com.\n\nAvailable models:\n  * grok-4.7 (default)\n"


def stream(events):
    return "\n".join(map(json.dumps, events))


def trace():
    return [
        dict(type="system", subtype="init", model="grok-4.7", apiKeySource="oauth",
             permissionMode="dontAsk", mcp_servers=[]),
        dict(type="assistant", message={"content": [
            {"type": "thinking", "thinking": "discard this"},
            dict(type="tool_use", id="a", name="X search:", input={"variant": "XSearch", "backend": True})]}),
        dict(type="user", message={"content": [
            dict(type="tool_result", tool_use_id="a", is_error=False,
                 content=json.dumps({"name": "x_keyword_search", "input": "{}"}))]}),
        dict(type="result", subtype="success", is_error=False,
             usage={"server_tool_use": {"web_search_requests": 0}}, result=f"Found [one]({URL}?s=20)"),
    ]


class GrokX(unittest.TestCase):
    def test_exact_native_search_evidence(self):
        events = trace()
        methods, answer = module.parse_search(stream(events))
        self.assertEqual(methods, ["x_keyword_search"])
        self.assertEqual(module.LINK.findall(answer), [URL])
        self.assertNotIn("discard this", answer)
        for method in ("x_semantic_search", "x_thread_fetch"):
            events[2]["message"]["content"][0]["content"] = json.dumps({"name": method})
            self.assertEqual(module.parse_search(stream(events))[0], [method])

    def test_successful_process_does_not_imply_successful_search(self):
        events = trace()
        events[2]["message"]["content"][0].update(is_error=True, content="Error")
        with self.assertRaises(module.Stop):
            module.parse_search(stream(events))
        events[1]["message"]["content"][1].update(name="x_search", input={"query": "test"})
        with self.assertRaises(module.Stop):
            module.parse_search(stream(events))

    def test_incomplete_or_wrong_search_rejected(self):
        valid = trace()
        for bad in [valid[:-1], valid[1:], valid[:1]+valid[-1:], valid[:2]+valid[-1:],
                    valid[:2]+valid[2:3]*2+valid[-1:], valid+valid[-1:]]:
            with self.assertRaises(module.Stop):
                module.parse_search(stream(bad))
        for index, updates in [(0, {"apiKeySource": "user"}), (0, {"mcp_servers": ["other"]}),
                               (0, {"model": "other"}), (0, {"permissionMode": "auto"}),
                               (1, {"input": {"variant": "XSearch", "backend": False}}),
                               (1, {"type": "server_tool_use"}),
                               (2, {"tool_use_id": "wrong"}), (2, {"content": '{"name":"web_search"}'}),
                               (2, {"content": '{"name":"x_user_search"}'}),
                               (3, {"usage": {"server_tool_use": {"web_search_requests": 1}}}),
                               (3, {"is_error": True})]:
            events = trace()
            target = events[index]
            if index in (1, 2):
                target = target["message"]["content"][-1]
            target.update(updates)
            with self.subTest(updates=updates), self.assertRaises(module.Stop):
                module.parse_search(stream(events))

    def test_weekly_plan_and_usage_are_reported_before_and_after_upgrade(self):
        for plan in ("Plus", "Premium"):
            with self.subTest(plan=plan):
                self.assertEqual(module.allowance(json.dumps({**STATUS, "plan": plan})), {
                    "plan": plan, "weekly_used_percent": 0.25,
                    "reset": STATUS["resetsAt"], "extra_cents": 0,
                })

    def test_no_search_if_meter_is_invalid_or_allowance_exhausted(self):
        for update in ({"plan": "Free"}, {"plan": "Super"}, {"plan": "Ultra"}, {"plan": None},
                       {"plan": "Premium", "period": "monthly"}, {"plan": "Premium", "usedPercent": 100},
                       {"period": "monthly"}, {"partialFailure": "failure"},
                       {"status": "error"}, {"usedPercent": True}, {"usedPercent": -1},
                       {"usedPercent": 101}, {"usedPercent": 100}, {"usedPercent": None},
                       {"payAsYouGo": {}}, {"payAsYouGo": {"usedCents": -1}}):
            with self.subTest(update=update), patch.object(module, "run", side_effect=[
                    json.dumps({**STATUS, **update}), MODELS, json.dumps(CONFIG)]) as run:
                with self.assertRaises(module.Stop):
                    module.search("example", ".")
                self.assertFalse(any("-p" in c.args for c in run.call_args_list))

    def test_no_prompt_if_wrong_login_or_loaded_integrations(self):
        for models, update in [("You are not authenticated.", {}), (MODELS, {"hooks": ["x"]}),
                               (MODELS, {"mcpServers": ["x"]}), (MODELS, {"projectRoot": "/repo"}),
                               (MODELS, {"skills": [{"source": {"type": "local"}}]})]:
            with patch.object(module, "run", side_effect=[json.dumps(STATUS), models, json.dumps({**CONFIG, **update})]):
                with self.assertRaises(module.Stop):
                    module.search("example", ".")

    def test_isolated_no_keys_or_configuration(self):
        with patch.dict(os.environ, {"XAI_API_KEY": "test", "CURSOR_API_KEY": "test",
                                     "GROK_AUTH_PATH": "test", "GROK_CLI_CHAT_PROXY_BASE_URL": "test"}):
            env = module.environment(Path("/dedicated"), "/empty")
        self.assertEqual(env["HOME"], "/dedicated")
        self.assertEqual(env["GROK_HOME"], "/dedicated/.grok")
        self.assertNotIn("test", env.values())
        with tempfile.TemporaryDirectory() as d, patch.dict(module.HOMES, {"search": Path(d)}):
            with patch.object(subprocess, "run") as call, self.assertRaises(module.Stop):
                module.run("search", d, "models")
            call.assert_not_called()

    def test_profile_cannot_override_oauth(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(module.HOMES, {"search": Path(d)}):
            directory = Path(d) / ".grok"
            directory.mkdir()
            (directory / "auth.json").touch()
            (directory / "config.toml").write_text('[model.fixture]\nenv_key = "USE_OTHER_PROVIDER"\n')
            with patch.object(subprocess, "run") as call, self.assertRaises(module.Stop):
                module.run("search", d, "models")
            call.assert_not_called()

    def test_multiple_calls_and_duplicate_id(self):
        data = trace()
        second = trace()[1:3]
        second[0]["message"]["content"][1]["id"] = "b"
        second[1]["message"]["content"][0].update(tool_use_id="b", content='{"name":"x_thread_fetch"}')
        methods, _ = module.parse_search(stream(data[:3] + second + data[-1:]))
        self.assertEqual(methods, ["x_keyword_search", "x_thread_fetch"])
        with self.assertRaises(module.Stop):
            module.parse_search(stream(data[:3] + data[1:3] + data[-1:]))

    def test_uncertain_send_is_not_repeated(self):
        with patch.object(module, "preflight", return_value={"weekly_used_percent": 1}), \
             patch.object(module, "run", side_effect=subprocess.TimeoutExpired("grok", 1)) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                module.search("test", "/empty")
            self.assertEqual(run.call_count, 1)

    def test_full_allowance_and_more_than_ten_originals(self):
        for plan, percent in (("Plus", 95), ("Plus", 99.9), ("Premium", 0), ("Premium", 99.9)):
            events = trace()
            urls = [f"https://x.com/A/status/{n}" for n in range(1, 13)]
            events[-1]["result"] = " ".join(urls + [urls[0].replace("/A/", "/a/")])
            def check(cmd, *, input, **kwargs):
                ids = {link.rsplit("/", 1)[1] for link in input.splitlines()}
                self.assertLessEqual(len(ids), 10)
                rows = [json.dumps({"url": urls[int(i)-1], "handle_mismatch": []}) for i in ids]
                return subprocess.CompletedProcess(cmd, 0, "\n".join(rows))
            usage = json.dumps({**STATUS, "plan": plan, "usedPercent": percent,
                                "payAsYouGo": {"usedCents": 2}})
            with patch.object(module, "run", side_effect=[usage, MODELS, json.dumps(CONFIG), stream(events)]), \
                 patch.object(subprocess, "run", side_effect=check) as verify, redirect_stdout(io.StringIO()) as out:
                module.search("test", "/empty")
                self.assertEqual(len(json.loads(out.getvalue())["posts"]), 12)
                self.assertEqual(verify.call_count, 2)
                self.assertEqual(len(verify.call_args_list[0].kwargs["input"].splitlines()), 11)

    def test_only_checked_originals_are_reported(self):
        for mismatch in ([], ["wrong"]):
            answer = trace()
            answer[-1]["result"] += " https://x.com.fake/a/status/5 https://example.net/"
            row = {"url": URL, "handle_mismatch": mismatch}
            with patch.object(module, "preflight", return_value={"weekly_used_percent": 20}), \
                 patch.object(module, "run", return_value=stream(answer)) as run, \
                 patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                     [], int(bool(mismatch)), json.dumps(row))) as verify, redirect_stdout(io.StringIO()) as out:
                if mismatch:
                    with self.assertRaises(module.Stop):
                        module.search("test", "/empty")
                else:
                    module.search("test", "/empty")
                self.assertEqual(verify.call_args.kwargs["input"], URL)
                self.assertEqual(json.loads(out.getvalue())["posts"], [] if mismatch else [row])
                self.assertIn("--no-subagents", run.call_args.args)
                self.assertNotIn("--always-approve", run.call_args.args)


if __name__ == "__main__":
    unittest.main()
