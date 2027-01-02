import io
import json
import subprocess as sp
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import labjob as lab
import source
import worker


def git(root, *args):
    return (
        sp.check_output(
            [
                "git",
                "-c",
                "user.name=Tests",
                "-c",
                "user.email=tests@localhost",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=root,
        )
        .decode()
        .strip()
    )


class Portable(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.root = self.d / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        self.base = self.commit("old")
        self.head = self.commit("new")

    def commit(self, value):
        f = self.root / "file"
        f.write_text(value)
        git(self.root, "add", "file")
        git(self.root, "commit", "-qm", value)
        return git(self.root, "rev-parse", "HEAD")

    def pack(self, history, rev="HEAD"):
        d = Path(tempfile.mkdtemp(dir=self.d))
        p = d / "source.tar"
        spec = source.pack(self.root, p, history, rev)
        return p, spec

    def test_isolated_committed_revision_and_binary_patch(self):
        (self.root / "file").write_text("private change")
        (self.root / "ignored").write_text("private")
        for history, rev in ((False, self.base), (True, self.head)):
            p, spec = self.pack(history, rev)
            self.assertNotIn(b"private", p.read_bytes())
            spec["argv"] = [
                sys.executable,
                "-c",
                'open("binary","wb").write(b"abc\\x00")',
            ]
            lab.write(p.parent / "job.json", spec)
            with patch.object(worker.socket, "gethostname", return_value="t14"):
                self.assertEqual(
                    worker.main(p.parent), 0, (p.parent / "output.log").read_text()
                )
            w = p.parent / "work"
            self.assertEqual(git(w, "rev-parse", "HEAD"), rev)
            self.assertEqual(
                git(w, "rev-parse", "HEAD^{tree}"),
                git(self.root, "rev-parse", rev + "^{tree}"),
            )
            self.assertEqual(
                git(w, "rev-list", "--count", "HEAD"), "2" if history else "1"
            )
            if history:
                self.assertEqual(git(w, "show", self.base + ":file"), "old")
            self.assertFalse((w / "ignored").exists())
            self.assertIn(
                b"GIT binary patch", (p.parent / "changes.patch").read_bytes()
            )
        self.assertEqual((self.root / "file").read_text(), "private change")

    def prepare(self, rev, adopt=False):
        p, spec = self.pack(True, rev)
        with p.open("rb") as stream:
            return source.prepare(self.d / "copy", stream, dict(spec, adopt=adopt))

    def test_prepare_only_fast_forwards_and_preserves_local_work(self):
        self.prepare(self.base)
        copy = self.d / "copy"
        self.assertEqual(self.prepare(self.head)["revision"], self.head)
        self.assertEqual(git(copy, "show", "HEAD~1:file"), "old")
        with self.assertRaises(sp.CalledProcessError):
            self.prepare(self.base)
        (copy / "file").write_text("edits")
        with self.assertRaises(ValueError):
            self.prepare(self.commit("third"))
        self.assertEqual((copy / "file").read_text(), "edits")
        self.assertEqual(git(copy, "rev-parse", "HEAD"), self.head)

    def test_locate_server_inputs_without_rewriting_scripts(self):
        for command in [
            ["cat", "/tank/archive/data"],
            ["program", "--dir=/srv/project"],
            ["bash", "-c", "cd /tank/work && pwd"],
        ]:
            self.assertTrue(lab.server_paths(command))
        self.assertFalse(lab.server_paths(["env", "TMPDIR=/tank/work/tmp", "true"]))
        self.assertFalse(lab.server_paths(["cat", "/tmp/tank/item"]))

    def test_pressure_explains_the_position_without_reordering(self):
        r = self.d / "a"
        r.mkdir()
        lab.write(r / "state.json", {"phase": "queued", "submitted_at": 42})
        lab.write(r / "job.json", {"primary": False, "revision": self.head})
        p = {
            "ac": True,
            "cpu_wait_pct": 30,
            "free_gib": 22,
            "memory_wait_pct": 0,
            "disk_gib": 22,
        }
        with (
            patch.object(lab, "JOBS", self.d),
            patch.object(lab, "stats", return_value={"z840": p, "t14": None}),
        ):
            lab.tick()
            item = lab.report(lab.active())[0]
            self.assertEqual(item["submitted_at"], 42)
            self.assertEqual(
                item["waiting_for"],
                {"z840": "CPU pressure", "t14": "worker unreachable"},
            )

    def test_existing_checkout_requires_explicit_adoption(self):
        git(self.d, "clone", "-q", str(self.root), "copy")
        with self.assertRaises(ValueError):
            self.prepare(self.head)
        self.assertFalse(self.prepare(self.head, True)["dirty"])
        git(self.d / "copy", "switch", "-qc", "feature")
        with self.assertRaises(ValueError):
            self.prepare(self.head, True)

    def test_bad_transfer_or_submodule_rejected(self):
        with self.assertRaises(ValueError):
            source.receive(
                io.BytesIO(b"X"), self.d / "bad", {"size": 1, "digest": "wrong"}
            )
        git(
            self.root,
            "update-index",
            "--add",
            "--cacheinfo",
            "160000," + self.base + ",sub",
        )
        git(self.root, "commit", "-qm", "gitlink")
        with self.assertRaises(ValueError):
            self.pack(False)

    def test_offline_preflight_only_for_direct_development_shell(self):
        self.assertIsNone(worker.offline_check(["bash", "-c", "nix develop --offline"]))
        self.assertIsNone(
            worker.offline_check(["nix", "develop", "-c", "prog", "--offline"])
        )
        self.assertIsNone(worker.offline_check(["nix", "develop", "-c", "prog"]))
        check = worker.offline_check(
            ["env", "TMPDIR=a", "nix", "develop", "--offline", ".#tests", "-c", "never"]
        )
        self.assertIn(".#tests", check)
        self.assertNotIn("never", check)
        self.assertIn("--no-substitute", check)
        self.assertEqual(check[check.index("--max-jobs") + 1], "0")

    def test_cold_shell_never_starts_test(self):
        p, spec = self.pack(False)
        spec["argv"] = ["nix", "develop", "--offline", "-c", "touch", "unexpected"]
        lab.write(p.parent / "job.json", spec)
        with patch.object(worker.socket, "gethostname", return_value="t14"):
            self.assertEqual(worker.main(p.parent), 125)
        r = lab.read(p.parent / "result.json")
        self.assertTrue(r["preflight_failed"])
        self.assertNotIn("command_started", r)
        self.assertFalse((p.parent / "work/unexpected").exists())

    def test_queued_or_running_duplicates_share_one_id_only(self):
        p, spec = self.pack(False)
        j = self.d / "jobs"
        j.mkdir()
        req = dict(spec, argv=["true"], primary=False)

        def submit(**kwargs):
            with (
                p.open("rb") as f,
                patch.object(sys, "stdin", type("Stream", (), {"buffer": f})),
            ):
                return lab.enqueue(dict(req, **kwargs))

        with patch.object(lab, "JOBS", j):
            one = submit()
            self.assertEqual(one, submit())
            self.assertNotEqual(one, submit(primary=True))
            self.assertNotEqual(one, submit(argv=["false"]))
            self.assertNotEqual(one, submit(repeat=True))
            self.assertEqual(
                [x["queue_position"] for x in lab.report(lab.active())], [1, 2, 3, 4]
            )
            path = j / one / "state.json"
            lab.write(path, dict(lab.read(path), phase="running", node="t14"))
            self.assertEqual(one, submit())
            lab.write(path, dict(lab.read(path), phase="finished"))
            self.assertNotEqual(one, submit())

    def test_preflight_is_the_only_automatic_retry(self):
        with (
            patch.object(lab, "JOBS", self.d),
            patch.object(lab, "start") as start,
            patch.object(
                lab,
                "stats",
                return_value={
                    "z840": {
                        "ac": True,
                        "cpu_wait_pct": 0,
                        "memory_wait_pct": 0,
                        "free_gib": 30,
                        "disk_gib": 20,
                    },
                    "t14": None,
                },
            ),
        ):
            root = self.d / ("a" * 16)
            root.mkdir()
            lab.write(root / "job.json", {"revision": self.head, "primary": False})
            lab.write(
                root / "state.json",
                {"phase": "running", "node": "t14", "revision": self.head},
            )
            with patch.object(
                lab, "send_data", side_effect=RuntimeError("test disconnect")
            ):
                lab.tick()
            start.assert_not_called()
            self.assertEqual(lab.read(root / "state.json")["node"], "t14")
            done = {"preflight_failed": True, "revision": self.head, "exit_code": 125}
            with patch.object(lab, "send_data", return_value=json.dumps(done).encode()):
                lab.tick()
            start.assert_called_once_with(root)
            state = lab.read(root / "state.json")
            self.assertEqual(state["node"], "z840")
            self.assertTrue(state["primary_only"])
