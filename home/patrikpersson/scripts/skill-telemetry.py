#!/usr/bin/env python3
"""Foreground-only skill usage & outcome telemetry (fixes Hermes's observer-effect bug).

Records `SKILL.md` reads ONLY from foreground top-level turns (strictly skips
subagents, forks, and background review sessions) so usage statistics never
self-inflate or falsely reactivate stale skills. Correlates usage with open
papercuts to surface skills that need revision or retirement.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys

SKILL_PATH_RE = re.compile(r"(?:^|/)(?:\.agents|\.claude)/skills/([A-Za-z0-9._-]+)/SKILL\.md$")
READ_TOOLS = frozenset({"Read", "read_file", "view_file"})


def default_log() -> Path:
    env = os.environ.get("SKILL_TELEMETRY_LOG")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local/state/agent-learning/skill-usage.jsonl"


def is_background_or_child(event: dict) -> bool:
    if event.get("agent_id") or event.get("agentId"):
        return True
    if event.get("source") in ("fork", "background_review", "curator"):
        return True
    if os.environ.get("SKILL_TELEMETRY_IGNORE") == "1":
        return True
    return False


def extract_skill_from_event(app: str, event: dict) -> str | None:
    if is_background_or_child(event):
        return None
    if app == "agy":
        tc = event.get("toolCall") or {}
        tool = str(tc.get("name") or "")
        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        path = str(args.get("Path") or args.get("path") or "")
    else:
        tool = str(event.get("tool_name") or "")
        args = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
        path = str(args.get("file_path") or args.get("path") or "")
    if tool not in READ_TOOLS or not path:
        return None
    m = SKILL_PATH_RE.search(path)
    return m.group(1) if m else None


def log_use(log_path: Path, skill: str, app: str, thread_id: str | None = None) -> None:
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "skill": skill,
        "app": app,
        "thread_id": thread_id or os.environ.get("T3CODE_THREAD_ID") or "",
    }
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    try:
        os.chmod(log_path, 0o600)
    except OSError:
        pass


def build_report(log_path: Path, papercuts_path: Path | None = None) -> dict:
    uses: Counter[str] = Counter()
    last_seen: dict[str, str] = {}
    threads_by_skill: dict[str, set[str]] = {}
    if log_path.is_file():
        for line in log_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            sk = rec.get("skill")
            if not sk:
                continue
            uses[sk] += 1
            ts = rec.get("ts", "")
            if ts > last_seen.get(sk, ""):
                last_seen[sk] = ts
            if rec.get("thread_id"):
                threads_by_skill.setdefault(sk, set()).add(rec["thread_id"])

    pc_by_skill: Counter[str] = Counter()
    if papercuts_path and papercuts_path.is_file():
        for line in papercuts_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                pc = json.loads(line)
            except json.JSONDecodeError:
                continue
            if pc.get("status") == "closed":
                continue
            for sk in pc.get("skills") or []:
                pc_by_skill[sk] += int(pc.get("occurrences", 1))

    rows = []
    for sk in sorted(set(uses) | set(pc_by_skill), key=lambda k: (-uses[k], -pc_by_skill[k], k)):
        rows.append({
            "skill": sk,
            "foreground_uses": uses[sk],
            "distinct_threads": len(threads_by_skill.get(sk, set())),
            "open_papercut_hits": pc_by_skill[sk],
            "last_used": last_seen.get(sk, ""),
        })
    return {"skills": rows}


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "hook" and sys.argv[2] in ("claude", "codex", "agy"):
        app = sys.argv[2]
        try:
            raw = sys.stdin.buffer.read(2_000_000)
            event = json.loads(raw) if raw.strip() else {}
            skill = extract_skill_from_event(app, event)
            if skill:
                log_use(default_log(), skill, app)
        except Exception:
            pass
        if app == "agy":
            print("{}")
        return 0

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", default=None)
    parser.add_argument("--papercuts", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_rep = sub.add_parser("report")
    p_rep.add_argument("--json", action="store_true")
    args = parser.parse_args()

    log_path = Path(args.log).expanduser() if args.log else default_log()
    pc_path = Path(args.papercuts).expanduser() if args.papercuts else (Path.home() / ".local/state/agent-learning/papercuts.jsonl")
    rep = build_report(log_path, pc_path)
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        if not rep["skills"]:
            print("No foreground skill telemetry recorded yet.")
        for r in rep["skills"]:
            print(f"{r['skill']:26s} uses={r['foreground_uses']:3d} threads={r['distinct_threads']:2d} papercuts={r['open_papercut_hits']:2d} last={r['last_used'][:10]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
