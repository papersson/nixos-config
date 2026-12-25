#!/usr/bin/env python3
"""Claude Code hook: remind an agent that Patrik hasn't been in this T3 thread.

Patrik often returns to a thread without having read it. On 14-23 December
2026, 21 of 42 of their next messages asked to be caught up when an agent had
replied more than an hour after they last wrote there, against 45 of 963
within the hour.

Runs on UserPromptSubmit (a worker or timer woke the thread) and PostToolUse
(a long run passed the hour). Reads T3's database read-only. Says nothing
outside T3, in delegated child threads, in scripts started from a tab, and inside subagents, whose reader is
another agent. Any problem means silence: a hook must never disturb a run.

Log, for judging whether it helps: ~/.local/state/patrik-away-note/log.jsonl
"""

import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

AWAY_S = 3600
REPEAT_S = 3 * 3600  # long runs get compacted, so say it again now and then


def last_wrote(db, thread, session):
    """(is a top-level thread's own session, when Patrik last wrote there or None)

    Scripts started from a tab inherit its T3CODE_THREAD_ID, and some of them
    run blind agents, so the session must also be the one T3 has for the tab."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
    try:
        row = con.execute(
            "select json_extract(t.payload_json, '$.lineage.relationshipToParent'),"
            " json_extract(p.payload_json, '$.nativeThreadRef.nativeId')"
            " from orchestration_v2_projection_threads t"
            " join orchestration_v2_projection_provider_threads p"
            " on p.provider_thread_id = json_extract(t.payload_json, '$.activeProviderThreadId')"
            " where t.thread_id = ?",
            (thread,),
        ).fetchone()
        if row is None or row[0] == "subagent" or not session or row[1] != session:
            return False, None
        (at,) = con.execute(
            "select max(created_at) from orchestration_v2_projection_messages"
            " where thread_id = ? and role = 'user'"
            " and json_extract(payload_json, '$.createdBy') = 'user'",
            (thread,),
        ).fetchone()
        return True, at
    finally:
        con.close()


def note(away_s):
    if away_s is None:
        since = "Patrik has never written in this thread, so assume they don't know what it is for."
    else:
        h = away_s / 3600
        ago = f"{h / 24:.0f} days" if h >= 48 else f"{h:.0f} hours" if h >= 1.5 else "an hour"
        since = f"Patrik last wrote here about {ago} ago. Assume they have read nothing since."
    return (
        f"{since} When you next write to Patrik, start with the big picture: what this"
        " thread is for, how close it is to that, what changed and what they need to do."
        " Use words that make sense without the earlier messages, and leave small results"
        " for later in the reply or out of it. This doesn't ask you to write now: if your instructions say"
        " to handle a worker's update quietly, stay quiet."
    )


def main():
    thread = os.environ.get("T3CODE_THREAD_ID")
    home = os.environ.get("T3CODE_HOME")
    event = json.load(sys.stdin)
    name = event.get("hook_event_name")
    if not thread or not home or event.get("agent_id"):
        return
    if name not in ("UserPromptSubmit", "PostToolUse"):
        return
    top_level, at = last_wrote(Path(home) / "userdata" / "statev2.sqlite", thread, event.get("session_id"))
    if not top_level:
        return
    now = datetime.now(timezone.utc)
    away = None if at is None else (now - datetime.fromisoformat(at)).total_seconds()
    if away is not None and away < AWAY_S:
        return

    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "patrik-away-note"
    state.mkdir(parents=True, exist_ok=True)
    seen = state / hashlib.sha256(thread.encode()).hexdigest()[:16]
    if name == "PostToolUse" and seen.exists():
        told_at, told_for = seen.read_text().split("\n")
        if told_for == str(at) and now.timestamp() - float(told_at) < REPEAT_S:
            return
    seen.write_text(f"{now.timestamp()}\n{at}")
    with (state / "log.jsonl").open("a") as f:
        f.write(json.dumps({"at": now.isoformat(), "thread": thread, "event": name, "away_s": away}) + "\n")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": name, "additionalContext": note(away)}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
