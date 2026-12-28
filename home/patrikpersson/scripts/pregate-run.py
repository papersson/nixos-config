#!/usr/bin/env python3
"""Zero-LLM SHA-256 hash-diff pre-gate for scheduled tasks (Hermes monitor_script pattern).

Runs a cheap probe command first. Only invokes the downstream action (e.g., an LLM
agent or notifier) when:
- Probe output changed relative to the stored SHA-256 baseline (injecting a unified diff
  via PREGATE_DIFF_FILE), AND
- Probe stdout is non-empty AND does NOT return JSON `{"wakeAgent": false}`.

Exit codes:
  0: No change (skipped cheaply, 0 LLM tokens) OR downstream command succeeded.
  Non-zero: Probe failed (unless --ignore-probe-error) or downstream command failed.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

MAX_DIFF_BYTES = 32_768


def state_paths(job_name: str, state_dir: Path) -> tuple[Path, Path]:
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in job_name)
    return state_dir / f"{safe}.sha256", state_dir / f"{safe}.last.txt"


def _suppress_by_json(text: str) -> bool:
    s = text.strip()
    if not s:
        return True
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and obj.get("wakeAgent") is False:
                return True
        except json.JSONDecodeError:
            pass
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True, help="Stable job key for baseline state.")
    parser.add_argument("--probe", required=True, help="Cheap shell command to poll state.")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--wake-on-first", action="store_true",
                        help="Trigger downstream action on initial baseline creation too.")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("action", nargs=argparse.REMAINDER,
                        help="Downstream command after `--` to run only when state changed.")
    args = parser.parse_args()

    action_cmd = list(args.action)
    if action_cmd and action_cmd[0] == "--":
        action_cmd = action_cmd[1:]

    state_dir = Path(args.state_dir).expanduser() if args.state_dir else (Path.home() / ".local/state/pregate-run")
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    hash_file, prev_file = state_paths(args.name, state_dir)

    proc = subprocess.run(args.probe, shell=True, capture_output=True, text=True, timeout=args.timeout)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr or f"pregate-run: probe exited {proc.returncode}\n")
        return proc.returncode

    current = proc.stdout or ""
    if _suppress_by_json(current):
        if args.json:
            print(json.dumps({"job": args.name, "woke": False, "reason": "suppressed_by_probe"}))
        return 0

    digest = hashlib.sha256(current.encode("utf-8")).hexdigest()
    had_prev = hash_file.exists()
    prev_hash = hash_file.read_text(encoding="utf-8").strip() if had_prev else ""
    prev_text = prev_file.read_text(encoding="utf-8", errors="replace") if prev_file.exists() else ""

    if had_prev and prev_hash == digest:
        if args.json:
            print(json.dumps({"job": args.name, "woke": False, "reason": "unchanged", "sha256": digest}))
        return 0

    diff_text = "".join(
        difflib.unified_diff(
            prev_text.splitlines(keepends=True),
            current.splitlines(keepends=True),
            fromfile=f"{args.name}:previous",
            tofile=f"{args.name}:current",
            n=2,
        )
    )[:MAX_DIFF_BYTES]

    should_wake = had_prev or args.wake_on_first
    rc = 0
    if should_wake and action_cmd:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="pregate-diff-", suffix=".diff", delete=False) as tf:
            tf.write(diff_text)
            diff_path = Path(tf.name)
        try:
            env = dict(os.environ, PREGATE_JOB=args.name, PREGATE_SHA256=digest, PREGATE_DIFF_FILE=str(diff_path))
            run_p = subprocess.run(action_cmd, env=env)
            rc = run_p.returncode
        finally:
            diff_path.unlink(missing_ok=True)

    # Persist new baseline ONLY if downstream action succeeded (so failed wakes retry cleanly!).
    if rc == 0:
        hash_file.write_text(digest + "\n", encoding="utf-8")
        prev_file.write_text(current, encoding="utf-8")

    if args.json:
        print(json.dumps({
            "job": args.name,
            "woke": bool(should_wake and action_cmd),
            "changed": True,
            "initial": not had_prev,
            "sha256": digest,
            "action_rc": rc,
        }))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
