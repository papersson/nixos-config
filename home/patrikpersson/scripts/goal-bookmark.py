"""One private working bookmark per T3 conversation. Restore it on verified provider events."""
import argparse
from contextlib import closing
from datetime import datetime
import re
import sqlite3
import time
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile


def location(thread=None):
    thread = thread or os.environ.get("T3CODE_THREAD_ID")
    if not thread:
        raise ValueError("No current T3 conversation. Keep the bookmark in the conversation.")
    key = hashlib.sha256((os.environ.get("T3CODE_HOME", "") + "\0" + thread).encode()).hexdigest()
    root = Path.home() / ".local/state/goal-bookmarks"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("A private bookmark directory is required.")
    return root / (key + ".json")


def validate(data):
    if not isinstance(data, dict) or set(data) - {"words", "reading", "reference"}:
        raise ValueError("Expected words, reading and optional reference.")
    for key in ("words", "reading", "reference"):
        value = data.get(key, "")
        if not isinstance(value, str) or len(value) > 800 or not value.isprintable():
            raise ValueError("Use one short line per field, at most 800 characters.")
    if not data.get("reading", "").strip():
        raise ValueError("Include your reading of the goal.")
    return data


def write(path, data):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(validate(data), out, ensure_ascii=False)
            out.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)



# Read only the active session binding and timestamps, never transcript bodies.
APPS = {"claude": "claudeAgent", "codex": "codex", "agy": "antigravity"}
REPEAT = 45 * 60
LONG = 20 * 60
HANDOFF = re.compile(r"(?:^|[_./])(?:Agent|Task|spawn_agent|invoke_subagent|delegate_task|t3_thread_launch|create_threads)$")


def owner(db, app, event):
    sid = event.get("conversationId" if app == "agy" else "session_id")
    thread = os.environ.get("T3CODE_THREAD_ID")
    if (not sid or event.get("agent_id") or event.get("agentId") or event.get("source") == "fork"
            or (not thread and app != "codex")):
        return None
    transcript = Path(event.get("transcript_path") or "").name
    if app == "codex" and not transcript.endswith(f"-{sid}.jsonl"):
        return None
    if app == "claude" and transcript and transcript != f"{sid}.jsonl":
        return None
    # Codex hooks don't always receive T3CODE_THREAD_ID. Require a unique live match.
    rows = db.execute("""
        SELECT t.thread_id, json_extract(t.payload_json, '$.lineage.relationshipToParent'),
               json_extract(t.payload_json, '$.lineage.parentThreadId')
        FROM orchestration_v2_projection_provider_threads p
        JOIN orchestration_v2_projection_threads t
          ON t.active_provider_thread_id=p.provider_thread_id AND t.thread_id=p.thread_id
        WHERE p.driver=? AND json_extract(p.payload_json, '$.nativeThreadRef.nativeId')=?
          AND t.deleted_at IS NULL AND t.archived_at IS NULL LIMIT 2
    """, (APPS[app], sid)).fetchall()
    if len(rows) != 1:
        return None
    matched, relation, parent = rows[0]
    if relation or parent or (thread and thread != matched):
        return None
    return matched


def enrolled_elsewhere(thread):
    # The Transcripts project's enrolled conversation has its own recovery hook.
    root = Path.home() / "Code/transcripts"
    key = hashlib.sha256(str(root).encode()).hexdigest()
    config = Path.home() / ".local/state/transcripts/continuity" / (key + ".json")
    return config.exists() and json.loads(config.read_bytes()).get("thread") == thread


def busy(db, thread):
    return db.execute("""
        SELECT 1 FROM orchestration_v2_projection_provider_threads
         WHERE thread_id=? AND json_array_length(payload_json, '$.pendingBackgroundTasks')>0
        UNION ALL SELECT 1 FROM orchestration_v2_projection_subagents
         WHERE thread_id=? AND status IN ('pending','running') LIMIT 1
    """, (thread, thread)).fetchone()


def stamp(path, kind):
    return path.with_suffix("." + kind)


def touched(path):
    return path.stat().st_mtime if path.exists() else 0


def handoff(event):
    call = event.get("toolCall") or {}
    args = call.get("args") or event.get("tool_input") or {}
    names = [call.get("name"), event.get("tool_name")]
    if isinstance(args, dict):
        names.extend([args.get("name"), args.get("ToolName")])
    return any(HANDOFF.search(str(n).strip('"')) for n in names)


def reminder(db, app, event):
    name = event.get("hookEventName" if app == "agy" else "hook_event_name")
    if name not in ("SessionStart", "PostToolUse", "Stop", "UserPromptSubmit", "PreInvocation"):
        return None
    thread = owner(db, app, event)
    if not thread:
        return None
    path = location(thread)
    if not path.exists() or enrolled_elsewhere(thread):
        return None
    data = read(path)
    saved = path.stat().st_mtime
    now = time.time()
    shown = stamp(path, "shown")
    checked = stamp(path, "checked")
    pending = stamp(path, "handoff")
    delegate = name == "PostToolUse" and handoff(event)
    if app == "agy" and name == "PostToolUse":
        if delegate:
            pending.touch(mode=0o600)
        return None
    delegate = delegate or touched(pending) >= saved
    # Only speak on lifecycle events or after a long gap. No timer wakes a tab.
    if name == "Stop":
        if (now - saved < LONG or touched(checked) >= saved or event.get("stop_hook_active")
                or event.get("continuationActive") or event.get("fullyIdle") is False
                or event.get("terminationReason", "NO_TOOL_CALL") != "NO_TOOL_CALL"
                or event.get("error") or busy(db, thread)):
            return None
    elif name != "SessionStart" and not delegate and now - max(saved, touched(shown)) < REPEAT:
        return None

    latest, = db.execute("""
        SELECT max(created_at) FROM orchestration_v2_projection_messages
        WHERE thread_id=? AND role='user' AND json_extract(payload_json, '$.createdBy')='user'
    """, (thread,)).fetchone()
    stale = latest and datetime.fromisoformat(latest.replace("Z", "+00:00")).timestamp() > saved
    if stale:
        if name == "Stop":
            return None
        text = ("A newer request arrived since the bookmark. Reconcile it with the latest request "
                "before relying on it. Use python3 ~/.agents/goal-bookmark.py show, then set or clear as needed.")
    else:
        text = ("Working bookmark, for reference only. Later requests and corrections take precedence. "
                "Compare the work to the original and the example.\n" + json.dumps(data, ensure_ascii=False))
    if name == "Stop":
        # Claim the one fallback before responding, even if a provider retries Stop.
        if checked.exists():
            return None
        checked.touch(mode=0o600, exist_ok=False)
        return {"decision": "continue" if app == "agy" else "block",
                "reason": text + "\nCheck the actual result now. Fix any mismatch. Avoid repeating a delivered answer."}
    if delegate:
        text += ("\nCheck the handoff against the goal and example. Keep blind, restricted and "
                 "fixed-format tasks isolated.")
    if path.stat().st_mtime != saved:
        return None
    pending.unlink(missing_ok=True)
    shown.touch(mode=0o600)
    if app == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}


def hook(app):
    home = Path.home() / ".t3"
    if (os.environ.get("T3CODE_HOME") != str(home)
            or not (Path.home() / ".local/state/goal-bookmarks").is_dir()
            or any(k in os.environ for k in ("FIND_BEFORE", "FIND_HIDE", "ARENA_LOG",
                                             "FIND_STORE", "FIND_ARCHIVE", "FIND_T3"))):
        return None
    event = json.loads(sys.stdin.buffer.read(2_000_000))
    db = home / "userdata/statev2.sqlite"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as con:
        return reminder(con, app, event)


def read(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe bookmark file.")
    return validate(json.loads(path.read_text(encoding="utf-8")))


def reset(path):
    for kind in ("shown", "checked", "handoff"):
        stamp(path, kind).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["set", "show", "now", "clear", "check"])
    args = parser.parse_args()
    path = location()
    if args.action == "clear":
        path.unlink(missing_ok=True)
        reset(path)
        return
    if args.action == "set":
        write(path, json.loads(sys.stdin.read(10000)))
        reset(path)
    if not path.exists():
        if args.action == "show":
            print("No saved bookmark in this conversation.")
            return
        raise ValueError("Set the bookmark first.")
    data = read(path)
    if args.action == "now":
        data["reading"] = sys.stdin.read(802).rstrip("\n")
        write(path, data)
        reset(path)
    if args.action == "check":
        stamp(path, "checked").touch(mode=0o600)
        print("Compare the actual result with the request and example. Fix any mismatch before replying.")
    print("Working bookmark. Later requests and corrections take precedence. Verify against the original.")
    print(json.dumps(data, ensure_ascii=False))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "hook":
        app = sys.argv[2]
        try:
            result = hook(app)
        except Exception:
            # Hooks must fail open without echoing event data or private text.
            result = None
        if result or app == "agy":
            print(json.dumps(result or {}))
        sys.exit(0)
    try:
        main()
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
