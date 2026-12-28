"""One private working bookmark per T3 conversation, with opt-in frozen executable gates.

Features:
- Plain text bookmarks (`words`, `purpose`, `reading`, `reference`) stay zero-overhead and
  100% backward compatible with existing hooks and tests.
- Implicit T3CODE_HOME resolution (`default-home` fix) so desktop launches match hooks.
- Opt-in `gates` (`command` and `artifact`) with Hermes-style frozen path SHA-256 digests,
  private `PYTHONPYCACHEPREFIX` bytecode isolation, sidecar `.gates.seal` tamper detection,
  Autolith-style cross-gate freshness revalidation, and `stale_after_verified` reuse detection.
- Epistemic `words` attribution check against read-only `statev2.sqlite` / `t3-speakers.sqlite`
  so agent prompts are not silently misattributed to Patrik.
- Bounded Autolith-style `Unfinished work` snapshot on compaction/resume (`SessionStart`)
  listing live child subagents and active T3 workflow runs.
- Hermes-style strict `&&`-only shell `receipts` extractor for verifying child test runs.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time


# ── Constants ─────────────────────────────────────────────────────────

TEXT_FIELDS = ("words", "purpose", "reading", "reference")
TOP_FIELDS = (*TEXT_FIELDS, "gates")
GATE_KINDS = ("command", "artifact")
FREEZE_SKIP_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
FREEZE_MAX_FILES = 10_000
GATE_OUTPUT_TAIL_CHARS = 3000
DEFAULT_GATE_TIMEOUT = 60
DEFAULT_GATE_MAX_RETRIES = 3
MAX_STOP_BLOCKS = 3
UNFINISHED_MAX_ITEMS = 8
UNFINISHED_MAX_CHARS = 1200

APPS = {"claude": "claudeAgent", "codex": "codex", "agy": "antigravity"}
REPEAT = 45 * 60
LONG = 20 * 60
HANDOFF = re.compile(
    r"(?:^|[_./])(?:Agent|Task|spawn_agent|invoke_subagent|delegate_task|t3_thread_launch|create_threads)$"
)

BRIEF = (
    "Could this handoff pass every check while leaving the original question unanswered? "
    "Preserve the purpose and the evidence needed. Keep blind, restricted and fixed-format work isolated."
)
FINISH = (
    "What did the result establish about the original goal? Check the actual evidence against "
    "the request and example. Fix mismatches and say what remains open."
)


# ── Storage & Default-Home Resolution ─────────────────────────────────

def home_key():
    """Resolve implicit ~/.t3 when T3CODE_HOME is omitted in desktop/thread shells."""
    given = os.environ.get("T3CODE_HOME")
    if given is not None:
        return given
    if os.environ.get("T3CODE_THREAD_ID") or os.environ.get("T3CODE_DESKTOP_HOST_SCOPE"):
        return str(Path.home() / ".t3")
    return ""


def location(thread=None):
    thread = thread or os.environ.get("T3CODE_THREAD_ID")
    if not thread:
        raise ValueError("No current T3 conversation. Keep the bookmark in the conversation.")
    key = hashlib.sha256((home_key() + "\0" + thread).encode()).hexdigest()
    root = Path.home() / ".local/state/goal-bookmarks"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("A private bookmark directory is required.")
    return root / (key + ".json")


def stamp(path, kind):
    return path.with_suffix("." + kind)


def touched(path):
    return path.stat().st_mtime if path.exists() else 0


def _atomic_write_json(path, payload):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(payload, out, ensure_ascii=False)
            out.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _check_private_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe bookmark file.")


# ── Frozen Path Hashing (Hermes-style + non-blocking safety) ──────────

def _file_sha256(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f"{path} is not a regular file")
    h = hashlib.sha256()
    with os.fdopen(fd, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _freeze_entries(root: Path, label: str, *, adding: bool):
    stack, count = [root], 0
    while stack:
        current = stack.pop()
        with os.scandir(current) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            rel = Path(entry.path).relative_to(root).as_posix()
            count += 1
            if count > FREEZE_MAX_FILES:
                raise ValueError(f"{label} holds more than {FREEZE_MAX_FILES} entries; freeze a narrower path")
            if adding and entry.name == ".git":
                raise ValueError(f"{label} contains a repository ({rel}); freeze test files, not the repo")
            if entry.is_symlink():
                if adding:
                    raise ValueError(f"{label} contains a symlink ({rel}); freeze its target instead")
                yield "link", rel, os.readlink(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                if entry.name not in FREEZE_SKIP_DIRS:
                    yield "dir", rel, ""
                    stack.append(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
                yield "file", rel, _file_sha256(Path(entry.path))
            else:
                yield "special", rel, ""


def freeze_digest(rel_or_abs: str, cwd: str, *, adding: bool = False) -> str:
    target = Path(cwd) / Path(rel_or_abs).expanduser()
    if adding and target.is_symlink():
        raise ValueError(f"{rel_or_abs} is a symlink; freeze its target instead")
    root = target.resolve()
    if root.is_file():
        return _file_sha256(root)
    if not root.is_dir():
        raise FileNotFoundError(f"no such file or directory: {rel_or_abs}")
    h = hashlib.sha256()
    for kind, rel, value in _freeze_entries(root, rel_or_abs, adding=adding):
        h.update(f"{kind}\0{rel}\0{value}\n".encode())
    return h.hexdigest()


def watch_digest(rel_or_abs: str, cwd: str) -> str:
    target = Path(cwd) / Path(rel_or_abs).expanduser()
    if not target.exists() and not target.is_symlink():
        return "missing"
    try:
        return freeze_digest(rel_or_abs, cwd, adding=False)
    except (OSError, ValueError):
        return "unreadable"


# ── Gate Schema & Tamper-Evident Sealing ──────────────────────────────

def gate_seal(gate: dict) -> str:
    canonical = {
        "id": gate["id"],
        "kind": gate["kind"],
        "cwd": gate["cwd"],
        "command": gate.get("command", ""),
        "path": gate.get("path", ""),
        "sha256": gate.get("sha256", ""),
        "min_bytes": gate.get("min_bytes", 0),
        "must_contain": gate.get("must_contain", []),
        "must_not_contain": gate.get("must_not_contain", []),
        "watch": gate.get("watch", []),
        "freeze": gate.get("freeze", {}),
        "timeout": gate.get("timeout", DEFAULT_GATE_TIMEOUT),
        "max_retries": gate.get("max_retries", DEFAULT_GATE_MAX_RETRIES),
    }
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(blob).hexdigest()


def gates_bundle_seal(gates: list) -> str:
    blob = json.dumps([gate_seal(g) for g in gates], separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()


def validate_gate(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Each gate must be a JSON object.")
    gid = raw.get("id", "")
    kind = raw.get("kind", "")
    cwd = raw.get("cwd", "")
    if not isinstance(gid, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", gid):
        raise ValueError("Gate id must be 1-64 characters of [a-zA-Z0-9._-].")
    if kind not in GATE_KINDS:
        raise ValueError(f"Gate kind must be one of {GATE_KINDS}.")
    if not isinstance(cwd, str) or not cwd.strip() or not Path(cwd).is_absolute():
        raise ValueError("Gate cwd must be an absolute path.")
    watch = raw.get("watch", [])
    if not isinstance(watch, list) or not all(isinstance(p, str) and p.strip() for p in watch):
        raise ValueError("Gate watch must be a list of non-empty path strings.")
    freeze = raw.get("freeze", {})
    if not isinstance(freeze, dict) or not all(
        isinstance(k, str) and k.strip() and isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
        for k, v in freeze.items()
    ):
        raise ValueError("Gate freeze must map path strings to 64-hex SHA-256 digests.")
    timeout = int(raw.get("timeout", DEFAULT_GATE_TIMEOUT))
    max_retries = int(raw.get("max_retries", DEFAULT_GATE_MAX_RETRIES))
    if timeout < 1 or max_retries < 1:
        raise ValueError("Gate timeout and max_retries must be positive integers.")

    gate = {
        "id": gid,
        "kind": kind,
        "cwd": cwd,
        "watch": list(dict.fromkeys(watch)),
        "freeze": dict(sorted(freeze.items())),
        "timeout": timeout,
        "max_retries": max_retries,
    }
    if kind == "command":
        cmd = raw.get("command", "")
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError("Command gate requires a non-empty command.")
        gate["command"] = cmd.strip()
    elif kind == "artifact":
        target = raw.get("path", "")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("Artifact gate requires a non-empty path.")
        gate["path"] = target.strip()
        sha = raw.get("sha256", "")
        if sha:
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
                raise ValueError("Artifact sha256 must be 64 hex characters.")
            gate["sha256"] = sha.lower()
        min_bytes = int(raw.get("min_bytes", 1))
        if min_bytes < 0:
            raise ValueError("Artifact min_bytes must be >= 0.")
        gate["min_bytes"] = min_bytes
        for key in ("must_contain", "must_not_contain"):
            vals = raw.get(key, [])
            if not isinstance(vals, list) or not all(isinstance(s, str) and s for s in vals):
                raise ValueError(f"Artifact {key} must be a list of non-empty strings.")
            if vals:
                gate[key] = vals
    gate["seal"] = gate_seal(gate)
    if "seal" in raw and raw["seal"] != gate["seal"]:
        raise ValueError(f"Gate '{gid}' seal mismatch (definition tampered).")
    return gate


def validate(data):
    if not isinstance(data, dict) or set(data) - set(TOP_FIELDS):
        raise ValueError("Expected reading and optional words, purpose, reference, and gates.")
    for key in TEXT_FIELDS:
        value = data.get(key, "")
        if not isinstance(value, str) or len(value) > 800 or not value.isprintable():
            raise ValueError("Use one short line per field, at most 800 characters.")
    if not data.get("reading", "").strip():
        raise ValueError("Include your reading of the goal.")
    out = {k: data[k] for k in TEXT_FIELDS if k in data}
    if "gates" in data:
        raw_gates = data["gates"]
        if not isinstance(raw_gates, list):
            raise ValueError("gates must be a list.")
        gates = [validate_gate(g) for g in raw_gates]
        ids = [g["id"] for g in gates]
        if len(ids) != len(set(ids)):
            raise ValueError("Gate ids must be unique.")
        if gates:
            out["gates"] = gates
    return out


def read(path):
    _check_private_file(path)
    return validate(json.loads(path.read_text(encoding="utf-8")))


def read_seal_file(path):
    seal_path = stamp(path, "gates.seal")
    if not seal_path.exists():
        return None
    _check_private_file(seal_path)
    return json.loads(seal_path.read_text(encoding="utf-8"))


def write_seal_file(path, gates):
    seal_path = stamp(path, "gates.seal")
    if not gates:
        seal_path.unlink(missing_ok=True)
        return
    payload = {
        "bundle_seal": gates_bundle_seal(gates),
        "gate_seals": {g["id"]: g["seal"] for g in gates},
        "sealed_at": time.time(),
    }
    _atomic_write_json(seal_path, payload)


def check_seal_integrity(path, data):
    gates = data.get("gates") or []
    seal = read_seal_file(path)
    if not gates:
        if seal is not None:
            return False, "Frozen gates were stripped from bookmark JSON without authorized removal."
        return True, ""
    if seal is None:
        return False, "Missing sidecar gate seal (.gates.seal); bookmark gates are unsealed."
    expected = gates_bundle_seal(gates)
    if seal.get("bundle_seal") != expected:
        return False, "Bookmark gates do not match sealed bundle digest (gate definition was edited on disk)."
    return True, ""


def write(path, data, *, update_seal=True):
    clean = validate(data)
    _atomic_write_json(path, clean)
    if update_seal:
        write_seal_file(path, clean.get("gates") or [])


def reset(path, *, keep_verify=False):
    kinds = ["shown", "checked", "handoff", "stop_blocks"]
    if not keep_verify:
        kinds.append("verify.json")
    for kind in kinds:
        stamp(path, kind).unlink(missing_ok=True)


# ── Epistemic Quote Verification (Autolith-style verified attribution) ─

def _norm_ws(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def verify_words_attribution(words: str, thread: str | None = None) -> dict:
    """Read-only check whether `words` matches a human-authored (`created_by='user'`) turn.

    Returns {"status": "verified"|"agent_authored"|"unconfirmed"|"unavailable", ...}.
    Never raises or blocks; degrades cleanly when SQLite stores are absent.
    """
    needle = _norm_ws(words)
    thread = thread or os.environ.get("T3CODE_THREAD_ID")
    if not needle or not thread:
        return {"status": "unavailable", "reason": "missing_words_or_thread"}

    # 1. Check live T3 statev2.sqlite first if available for this home.
    t3_root = Path(home_key() or (Path.home() / ".t3"))
    state_db = t3_root / "userdata/statev2.sqlite"
    saw_human = False
    matched_agent = False
    if state_db.is_file():
        try:
            with closing(sqlite3.connect(state_db.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as con:
                cols = {r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_messages)")}
                if {"thread_id", "role", "payload_json"} <= cols:
                    sel = "payload_json, search_text" if "search_text" in cols else "payload_json, NULL"
                    for payload_raw, search_text in con.execute(
                        f"SELECT {sel} FROM orchestration_v2_projection_messages WHERE thread_id=? AND role='user'",
                        (thread,),
                    ):
                        try:
                            payload = json.loads(payload_raw or "{}")
                        except json.JSONDecodeError:
                            payload = {}
                        speaker = payload.get("createdBy") or ""
                        body = _norm_ws(payload.get("text") or search_text or "")
                        if speaker == "user":
                            saw_human = True
                            if needle in body:
                                return {"status": "verified", "source": "statev2.sqlite"}
                        elif body and needle in body:
                            matched_agent = True
        except sqlite3.Error:
            pass

    # 2. Check durable t3-speakers.sqlite archive (read-only).
    speakers_path = Path(os.environ.get("FIND_SPEAKERS") or (Path.home() / ".local/share/transcripts/t3-speakers.sqlite"))
    if speakers_path.is_file():
        try:
            with closing(sqlite3.connect(speakers_path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as con:
                words_sha = hashlib.sha256(words.encode("utf-8")).hexdigest()
                rows = con.execute(
                    "SELECT created_by, opening_prefix, text_sha256 FROM messages WHERE thread_id=? AND role='user'",
                    (thread,),
                ).fetchall()
                for speaker, prefix, sha in rows:
                    norm_prefix = _norm_ws(prefix or "")
                    hit = (sha == words_sha) or (
                        bool(norm_prefix)
                        and (needle in norm_prefix or (len(norm_prefix) >= 24 and needle.startswith(norm_prefix[: min(len(norm_prefix), len(needle))])))
                    )
                    if speaker == "user":
                        saw_human = True
                        if hit:
                            return {"status": "verified", "source": "t3-speakers.sqlite"}
                    elif hit:
                        matched_agent = True
        except sqlite3.Error:
            pass

    if matched_agent:
        return {
            "status": "agent_authored",
            "reason": "Quoted `words` matched an agent-authored user-role message, not a Patrik message.",
        }
    if saw_human:
        return {
            "status": "unconfirmed",
            "reason": "Quoted `words` did not match recorded human text in this thread (may be a voice transcript or paraphrase).",
        }
    return {"status": "unavailable", "reason": "no_recorded_user_messages"}


# ── Bounded Unfinished-Work Snapshot (Autolith-style) ─────────────────

def unfinished_work_summary(db, thread: str) -> str:
    """Return a compact, bounded factual summary of active child subagents and workflow runs."""
    items = []
    try:
        cols = {r[1] for r in db.execute("PRAGMA table_info(orchestration_v2_projection_subagents)")}
        if {"thread_id", "status"} <= cols:
            extra = ", child_thread_id" if "child_thread_id" in cols else ", NULL"
            for status, child in db.execute(
                f"SELECT status{extra} FROM orchestration_v2_projection_subagents "
                "WHERE thread_id=? AND status IN ('pending','running') LIMIT ?",
                (thread, UNFINISHED_MAX_ITEMS),
            ):
                label = f"subagent:{child}" if child else "subagent"
                items.append(f"{label}({status})")
    except sqlite3.Error:
        pass

    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "workflow_runs" in tables and len(items) < UNFINISHED_MAX_ITEMS:
            rem = UNFINISHED_MAX_ITEMS - len(items)
            for run_id, wf, status in db.execute(
                "SELECT run_id, workflow, status FROM workflow_runs "
                "WHERE status IN ('running','waiting','paused') ORDER BY updated_at DESC LIMIT ?",
                (rem,),
            ):
                items.append(f"workflow:{wf}[{run_id[:8]}]({status})")
    except sqlite3.Error:
        pass

    if not items:
        return ""
    line = "Unfinished work: " + ", ".join(items)
    if len(line) > UNFINISHED_MAX_CHARS:
        line = line[: UNFINISHED_MAX_CHARS - 3] + "..."
    return line


# ── Strict &&-Only Check Receipts Extractor (Hermes-style) ────────────

_RECEIPT_MUTATING_TOOLS = frozenset({
    "write_file", "edit_file", "Write", "Edit", "MultiEdit", "NotebookEdit",
    "patch", "apply_patch", "replace_file_content", "multi_replace_file_content",
})
_RECEIPT_SHELL_TOOLS = frozenset({"Bash", "run_command", "terminal", "shell", "exec_command"})
_RECEIPT_DISQUALIFY_RE = re.compile(
    r"(?:\|\||(?<!\|)\|(?!\|)|\bexit\s+0\b|--exit-zero|\btrue\b\s*$|;\s*true\b|[A-Z0-9_]*OPTS=|`|\$\()"
)
_RECEIPT_CHECK_HINT_RE = re.compile(
    r"\b(?:pytest|unittest|nix\s+flake\s+check|cargo\s+test|go\s+test|npm\s+test|pnpm\s+test|ruff|mypy|tsc|verify\.py|test[-_]\w+\.(?:py|sh))\b"
)


def extract_check_receipts(transcript_path: Path) -> list[dict]:
    """Extract deterministic shell check receipts from a JSONL transcript.

    Strict rules ported from Hermes `agent/subagents/receipts.py`:
    - Only `&&`-chained shell commands (no pipes, `|| true`, `--exit-zero`, `*OPTS=`, command subst).
    - `passed` is boolean only when exit code is explicitly observed and command is unmasked.
    - `current` flips to False if any subsequent file-mutating tool call occurred after the check.
    """
    calls: dict[str, dict] = {}
    events: list[dict] = []
    with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
        for idx, line in enumerate(fh):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            # Support flat test/synthetic records and Claude/Codex/Agy tool blocks.
            if rec.get("type") == "tool_use" or ("tool_name" in rec and "command" in (rec.get("tool_input") or {})):
                cid = str(rec.get("id") or f"line-{idx}")
                tname = rec.get("name") or rec.get("tool_name") or ""
                tinput = rec.get("input") or rec.get("tool_input") or {}
                calls[cid] = {"idx": idx, "name": tname, "input": tinput}
                events.append({"idx": idx, "kind": "call", "id": cid, "name": tname, "input": tinput})
            elif rec.get("type") == "tool_result" or "tool_use_id" in rec:
                cid = str(rec.get("tool_use_id") or rec.get("id") or "")
                events.append({
                    "idx": idx,
                    "kind": "result",
                    "id": cid,
                    "exit_code": rec.get("exit_code"),
                    "is_error": bool(rec.get("is_error")),
                    "content": rec.get("content", ""),
                })
            # Also unwrap Claude message content arrays.
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else None
            content = msg.get("content") if msg else None
            if isinstance(content, list):
                for sub_i, block in enumerate(content):
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use":
                        cid = str(block.get("id") or f"line-{idx}-{sub_i}")
                        tname = block.get("name") or ""
                        tinput = block.get("input") or {}
                        calls[cid] = {"idx": idx, "name": tname, "input": tinput}
                        events.append({"idx": idx, "kind": "call", "id": cid, "name": tname, "input": tinput})
                    elif btype == "tool_result":
                        cid = str(block.get("tool_use_id") or "")
                        events.append({
                            "idx": idx,
                            "kind": "result",
                            "id": cid,
                            "exit_code": block.get("exit_code"),
                            "is_error": bool(block.get("is_error")),
                            "content": block.get("content", ""),
                        })

    last_mutation_idx = -1
    mutation_indices = []
    receipts = []
    for ev in events:
        if ev["kind"] == "call":
            if ev["name"] in _RECEIPT_MUTATING_TOOLS:
                last_mutation_idx = ev["idx"]
                mutation_indices.append(ev["idx"])
        elif ev["kind"] == "result" and ev["id"] in calls:
            call = calls[ev["id"]]
            if call["name"] not in _RECEIPT_SHELL_TOOLS:
                continue
            inp = call["input"] if isinstance(call["input"], dict) else {}
            cmd = str(inp.get("command") or inp.get("CommandLine") or inp.get("cmd") or "").strip()
            if not cmd or not _RECEIPT_CHECK_HINT_RE.search(cmd):
                continue
            exit_code = ev.get("exit_code")
            if exit_code is None:
                text = ev.get("content")
                if isinstance(text, str):
                    m = re.search(r"Command exited with code (\d+)", text)
                    if m:
                        exit_code = int(m.group(1))
                    elif not ev.get("is_error") and "Command exited with code" not in text:
                        exit_code = 0
                elif not ev.get("is_error"):
                    exit_code = 0
            masked = bool(_RECEIPT_DISQUALIFY_RE.search(cmd))
            if masked or exit_code is None:
                passed = None
                verdict = "inconclusive"
            else:
                passed = (int(exit_code) == 0)
                verdict = "passed" if passed else "failed"
            receipts.append({
                "call_idx": call["idx"],
                "command": cmd,
                "exit_code": exit_code,
                "passed": passed,
                "verdict": verdict,
                "masked": masked,
            })

    for r in receipts:
        later_mut = any(m_idx > r["call_idx"] for m_idx in mutation_indices)
        r["current"] = (not later_mut) and (r["passed"] is True)
        if later_mut and r["verdict"] == "passed":
            r["verdict"] = "stale_after_edit"
        r.pop("call_idx", None)
    return receipts


# ── Gate Execution, Freeze Isolation & Cross-Gate Revalidation ────────

def _gate_watched_fingerprint(gate: dict) -> dict:
    cwd = gate["cwd"]
    paths = list(gate.get("watch") or [])
    if gate["kind"] == "artifact" and gate["path"] not in paths:
        paths.append(gate["path"])
    return {p: watch_digest(p, cwd) for p in sorted(paths)}


def _changed_frozen_paths(gate: dict) -> list:
    cwd = gate["cwd"]
    changed = []
    for rel, expected in (gate.get("freeze") or {}).items():
        try:
            current = freeze_digest(rel, cwd, adding=False)
        except (OSError, ValueError):
            current = None
        if current != expected:
            changed.append(rel)
    return changed


def _run_command_gate(gate: dict) -> tuple[bool, int, str]:
    cwd = gate["cwd"]
    if not Path(cwd).is_dir():
        return False, -1, f"[gate refused: workspace {cwd} does not exist]"
    if gate.get("freeze"):
        with tempfile.TemporaryDirectory(prefix="goal-gate-pycache-") as cache_dir:
            env = dict(os.environ, PYTHONPYCACHEPREFIX=cache_dir)
            return _exec_shell(gate["command"], cwd, gate["timeout"], env)
    return _exec_shell(gate["command"], cwd, gate["timeout"], None)


def _exec_shell(command: str, cwd: str, timeout: int, env):
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1, int(timeout)),
            check=False,
        )
        combined = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        return proc.returncode == 0, proc.returncode, combined[-GATE_OUTPUT_TAIL_CHARS:]
    except subprocess.TimeoutExpired as exc:
        parts = []
        for stream in (exc.stdout, exc.stderr):
            if stream:
                parts.append(stream if isinstance(stream, str) else stream.decode("utf-8", "replace"))
        out = "".join(parts) + f"\n[gate timed out after {timeout}s]"
        return False, -1, out[-GATE_OUTPUT_TAIL_CHARS:]
    except Exception as exc:
        return False, -1, f"[gate execution error: {type(exc).__name__}: {exc}]"


def _run_artifact_gate(gate: dict) -> tuple[bool, int, str]:
    cwd = gate["cwd"]
    target = Path(cwd) / Path(gate["path"]).expanduser()
    if not target.is_file():
        return False, 1, f"Artifact missing or not a regular file: {gate['path']}"
    size = target.stat().st_size
    min_bytes = gate.get("min_bytes", 1)
    if size < min_bytes:
        return False, 1, f"Artifact {gate['path']} is too small ({size} bytes < {min_bytes} required)"
    digest = _file_sha256(target)
    expected_sha = gate.get("sha256")
    if expected_sha and digest != expected_sha:
        return False, 1, f"Artifact {gate['path']} SHA-256 {digest} != expected {expected_sha}"
    must_contain = gate.get("must_contain") or []
    must_not_contain = gate.get("must_not_contain") or []
    if must_contain or must_not_contain:
        text = target.read_text(encoding="utf-8", errors="replace")
        missing = [needle for needle in must_contain if not re.search(needle, text)]
        if missing:
            return False, 1, f"Artifact {gate['path']} missing required evidence pattern(s): {missing}"
        forbidden = [needle for needle in must_not_contain if re.search(needle, text)]
        if forbidden:
            return False, 1, f"Artifact {gate['path']} matched forbidden pattern(s): {forbidden}"
    return True, 0, f"Artifact {gate['path']} OK ({size} bytes, sha256={digest[:12]}...)"


def read_receipt(path) -> dict | None:
    receipt_path = stamp(path, "verify.json")
    if not receipt_path.exists():
        return None
    _check_private_file(receipt_path)
    return json.loads(receipt_path.read_text(encoding="utf-8"))


def check_freshness(path, data) -> tuple[str, list[str]]:
    """Fast O(files) check without running commands; safe for <3s hooks."""
    gates = data.get("gates") or []
    if not gates:
        return "no_gates", []

    ok_seal, seal_err = check_seal_integrity(path, data)
    if not ok_seal:
        return "tampered", [seal_err]

    tampered = []
    for gate in gates:
        changed = _changed_frozen_paths(gate)
        if changed:
            tampered.append(f"gate '{gate['id']}' frozen path(s) changed: {', '.join(changed)}")
    if tampered:
        return "tampered", tampered

    receipt = read_receipt(path)
    bundle = gates_bundle_seal(gates)
    if not receipt or receipt.get("bundle_seal") != bundle or receipt.get("status") != "verified":
        prev_status = receipt.get("status") if receipt else "none"
        return "unverified", [f"gates not verified for current bundle (last status: {prev_status})"]

    stale = []
    per_gate = receipt.get("gates") or {}
    for gate in gates:
        rec = per_gate.get(gate["id"])
        if not rec or rec.get("seal") != gate["seal"] or not rec.get("passed"):
            stale.append(f"gate '{gate['id']}' lacks passing receipt")
            continue
        live_fp = _gate_watched_fingerprint(gate)
        if live_fp != rec.get("watch_fingerprint"):
            changed_keys = sorted(
                k for k in set(live_fp) | set(rec.get("watch_fingerprint") or {})
                if live_fp.get(k) != (rec.get("watch_fingerprint") or {}).get(k)
            )
            stale.append(f"gate '{gate['id']}' input/artifact changed after verification: {', '.join(changed_keys)}")
    if stale:
        return "stale_after_verified", stale
    return "verified", []


def verify_gates(path, data, *, reuse: bool = False, force: bool = False) -> dict:
    gates = data.get("gates") or []
    if not gates:
        return {"status": "no_gates", "passed": True, "reasons": [], "gates": {}}

    ok_seal, seal_err = check_seal_integrity(path, data)
    if not ok_seal:
        receipt = {
            "status": "tampered",
            "passed": False,
            "bundle_seal": gates_bundle_seal(gates),
            "verified_at": time.time(),
            "reasons": [seal_err],
            "gates": {},
        }
        _atomic_write_json(stamp(path, "verify.json"), receipt)
        return receipt

    if reuse and not force:
        fresh_status, _ = check_freshness(path, data)
        if fresh_status == "verified":
            existing = read_receipt(path)
            return dict(existing, reused_fresh_receipt=True)

    prev_receipt = read_receipt(path) or {}
    prev_gates = prev_receipt.get("gates") or {}
    results = {}
    reasons = []
    all_passed = True

    for gate in gates:
        gid = gate["id"]
        prev_attempts = int((prev_gates.get(gid) or {}).get("attempts") or 0)
        if force:
            prev_attempts = 0
        changed = _changed_frozen_paths(gate)
        if changed:
            passed, code, output = (
                False,
                -1,
                f"[gate not run: frozen path(s) changed: {', '.join(changed)}. Restore them; fix code, not checks.]",
            )
            post_watch = _gate_watched_fingerprint(gate)
        else:
            if gate["kind"] == "command":
                passed, code, output = _run_command_gate(gate)
            else:
                passed, code, output = _run_artifact_gate(gate)
            post_changed = _changed_frozen_paths(gate) if passed else []
            if post_changed:
                passed, code, output = (
                    False,
                    -1,
                    f"[gate pass discarded: frozen path(s) modified during run: {', '.join(post_changed)}]",
                )
            post_watch = _gate_watched_fingerprint(gate)

        attempts = 0 if passed else prev_attempts + 1
        entry = {
            "id": gid,
            "kind": gate["kind"],
            "seal": gate["seal"],
            "passed": passed,
            "exit_code": code,
            "attempts": attempts,
            "max_retries": gate["max_retries"],
            "output_tail": output,
            "watch_fingerprint": post_watch,
            "checked_at": time.time(),
        }
        results[gid] = entry
        if not passed:
            all_passed = False
            tag = "frozen_tampered" if changed else f"exit={code}"
            if attempts > gate["max_retries"]:
                reasons.append(f"gate '{gid}' exhausted retries ({attempts - 1}/{gate['max_retries']}, {tag}): {output}")
            else:
                reasons.append(f"gate '{gid}' failed ({tag}, attempt {attempts}/{gate['max_retries']}): {output}")

    if all_passed:
        stale_cross = []
        for gate in gates:
            gid = gate["id"]
            if _changed_frozen_paths(gate):
                stale_cross.append(f"gate '{gid}' frozen path mutated by a later gate")
                results[gid]["passed"] = False
            live_watch = _gate_watched_fingerprint(gate)
            if live_watch != results[gid]["watch_fingerprint"]:
                stale_cross.append(f"gate '{gid}' watched input/artifact mutated by a later gate")
                results[gid]["passed"] = False
        if stale_cross:
            all_passed = False
            reasons.extend(stale_cross)

    status = "verified" if all_passed else ("tampered" if any("frozen" in r for r in reasons) else "failed")
    receipt = {
        "status": status,
        "passed": all_passed,
        "bundle_seal": gates_bundle_seal(gates),
        "verified_at": time.time(),
        "reasons": reasons,
        "gates": results,
    }
    _atomic_write_json(stamp(path, "verify.json"), receipt)
    if all_passed:
        stamp(path, "checked").touch(mode=0o600)
        stamp(path, "stop_blocks").unlink(missing_ok=True)
    return receipt


# ── T3 Hook Integration ───────────────────────────────────────────────

def owner(db, app, event):
    sid = event.get("conversationId" if app == "agy" else "session_id")
    thread = os.environ.get("T3CODE_THREAD_ID")
    if (
        not sid
        or event.get("agent_id")
        or event.get("agentId")
        or event.get("source") == "fork"
        or (not thread and app != "codex")
    ):
        return None
    transcript = Path(event.get("transcript_path") or "").name
    if app == "codex" and not transcript.endswith(f"-{sid}.jsonl"):
        return None
    if app == "claude" and transcript and transcript != f"{sid}.jsonl":
        return None
    rows = db.execute(
        """
        SELECT t.thread_id, json_extract(t.payload_json, '$.lineage.relationshipToParent'),
               json_extract(t.payload_json, '$.lineage.parentThreadId')
        FROM orchestration_v2_projection_provider_threads p
        JOIN orchestration_v2_projection_threads t
          ON t.active_provider_thread_id=p.provider_thread_id AND t.thread_id=p.thread_id
        WHERE p.driver=? AND json_extract(p.payload_json, '$.nativeThreadRef.nativeId')=?
          AND t.deleted_at IS NULL AND t.archived_at IS NULL LIMIT 2
        """,
        (APPS[app], sid),
    ).fetchall()
    if len(rows) != 1:
        return None
    matched, relation, parent = rows[0]
    if relation or parent or (thread and thread != matched):
        return None
    return matched


def enrolled_elsewhere(thread):
    root = Path.home() / "Code/transcripts"
    key = hashlib.sha256(str(root).encode()).hexdigest()
    config = Path.home() / ".local/state/transcripts/continuity" / (key + ".json")
    return config.exists() and json.loads(config.read_bytes()).get("thread") == thread


def busy(db, thread):
    return db.execute(
        """
        SELECT 1 FROM orchestration_v2_projection_provider_threads
         WHERE thread_id=? AND json_array_length(payload_json, '$.pendingBackgroundTasks')>0
        UNION ALL SELECT 1 FROM orchestration_v2_projection_subagents
         WHERE thread_id=? AND status IN ('pending','running') LIMIT 1
        """,
        (thread, thread),
    ).fetchone()


def handoff(event):
    call = event.get("toolCall") or {}
    args = call.get("args") or event.get("tool_input") or {}
    names = [call.get("name"), event.get("tool_name")]
    if isinstance(args, dict):
        names.extend([args.get("name"), args.get("ToolName")])
    return any(HANDOFF.search(str(n).strip('"')) for n in names)


def context(data, *, freshness=None):
    guidance = (
        "Keep the purpose visible to whoever picks up the work."
        if data.get("purpose", "").strip()
        else "For older bookmarks, recover the reason from the original exchange and include it as purpose on the next save."
    )
    visible = {k: data[k] for k in TEXT_FIELDS if k in data}
    if data.get("gates"):
        visible["gates"] = [
            {"id": g["id"], "kind": g["kind"], "frozen": sorted(g.get("freeze") or [])}
            for g in data["gates"]
        ]
        if freshness:
            visible["gate_status"] = freshness[0]
    return (
        "Working bookmark, for reference only. Later requests and corrections take precedence. "
        + guidance
        + " If the method is under test, preserve it.\n"
        + json.dumps(visible, ensure_ascii=False)
    )


def _stop_block_count(path) -> int:
    p = stamp(path, "stop_blocks")
    if not p.exists():
        return 0
    try:
        return int(p.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        return 0


def _bump_stop_block_count(path) -> int:
    count = _stop_block_count(path) + 1
    p = stamp(path, "stop_blocks")
    p.write_text(str(count), encoding="utf-8")
    p.chmod(0o600)
    return count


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
    gates = data.get("gates") or []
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
    last = max(saved, touched(shown))
    recent = name != "SessionStart" and not delegate and now - last < REPEAT

    if name == "Stop":
        if (
            event.get("stop_hook_active")
            or event.get("continuationActive")
            or event.get("fullyIdle") is False
            or event.get("terminationReason", "NO_TOOL_CALL") != "NO_TOOL_CALL"
            or event.get("error")
            or busy(db, thread)
        ):
            return None
        if gates:
            latest, = db.execute(
                """
                SELECT max(created_at) FROM orchestration_v2_projection_messages
                WHERE thread_id=? AND role='user' AND json_extract(payload_json, '$.createdBy')='user'
                """,
                (thread,),
            ).fetchone()
            latest = datetime.fromisoformat(latest.replace("Z", "+00:00")).timestamp() if latest else 0
            if latest > saved:
                return None
            fresh_status, fresh_reasons = check_freshness(path, data)
            if fresh_status == "verified":
                return None
            if _stop_block_count(path) >= MAX_STOP_BLOCKS:
                return None
            attempt = _bump_stop_block_count(path)
            detail = "; ".join(fresh_reasons)
            return {
                "decision": "continue" if app == "agy" else "block",
                "reason": (
                    f"{context(data, freshness=(fresh_status, fresh_reasons))}\n"
                    f"Executable goal gate check is {fresh_status} (block {attempt}/{MAX_STOP_BLOCKS}): {detail}. "
                    "Run `python3 ~/.agents/goal-bookmark.py check` to execute and verify all gates before stopping."
                ),
            }
        if now - saved < LONG or touched(checked) >= saved:
            return None
    elif recent and name not in ("UserPromptSubmit", "PreInvocation"):
        return None

    latest, = db.execute(
        """
        SELECT max(created_at) FROM orchestration_v2_projection_messages
        WHERE thread_id=? AND role='user' AND json_extract(payload_json, '$.createdBy')='user'
        """,
        (thread,),
    ).fetchone()
    latest = datetime.fromisoformat(latest.replace("Z", "+00:00")).timestamp() if latest else 0
    if recent and name != "Stop" and latest <= last:
        return None
    if latest > saved:
        if name == "Stop":
            return None
        text = (
            "A newer request arrived since the bookmark. Latest instructions win. "
            "For a short approval, recover what prompted the proposal before choosing a method. "
            "Reconcile the goal for multi-step work. Simple answers need no bookmark tools."
        )
    else:
        fresh = check_freshness(path, data) if gates else None
        text = context(data, freshness=fresh)
        if fresh and fresh[0] in ("tampered", "stale_after_verified"):
            text += f"\nWARNING: Gate status is {fresh[0]} ({'; '.join(fresh[1])}). Re-verify before relying on earlier results."
    if name == "SessionStart":
        unfinished = unfinished_work_summary(db, thread)
        if unfinished:
            text += "\n" + unfinished
    if name == "Stop":
        if checked.exists():
            return None
        checked.touch(mode=0o600, exist_ok=False)
        return {
            "decision": "continue" if app == "agy" else "block",
            "reason": text + "\n" + FINISH + " Avoid repeating a delivered answer.",
        }
    if delegate:
        text += "\n" + BRIEF
    if path.stat().st_mtime != saved:
        return None
    pending.unlink(missing_ok=True)
    shown.touch(mode=0o600)
    if app == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}


def hook(app):
    home = Path.home() / ".t3"
    if (
        home_key() != str(home)
        or not (Path.home() / ".local/state/goal-bookmarks").is_dir()
        or any(
            k in os.environ
            for k in ("FIND_BEFORE", "FIND_HIDE", "ARENA_LOG", "FIND_STORE", "FIND_ARCHIVE", "FIND_T3")
        )
    ):
        return None
    event = json.loads(sys.stdin.buffer.read(2_000_000))
    db = home / "userdata/statev2.sqlite"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as con:
        return reminder(con, app, event)


# ── CLI ───────────────────────────────────────────────────────────────

def _cmd_gate_add(path, args):
    if not path.exists():
        raise ValueError("Set the bookmark first.")
    data = read(path)
    ok_seal, seal_err = check_seal_integrity(path, data)
    if not ok_seal:
        raise ValueError(seal_err)
    cwd = str(Path(args.cwd or os.getcwd()).resolve())
    if not Path(cwd).is_dir():
        raise ValueError(f"Gate workspace is not a directory: {cwd}")
    frozen = {}
    for item in args.freeze or []:
        frozen[item] = freeze_digest(item, cwd, adding=True)
    raw = {
        "id": args.id,
        "kind": args.kind,
        "cwd": cwd,
        "watch": list(args.watch or []),
        "freeze": frozen,
        "timeout": args.timeout,
        "max_retries": args.max_retries,
    }
    if args.kind == "command":
        if not args.command:
            raise ValueError("--command is required for kind=command.")
        raw["command"] = args.command
    else:
        if not args.path:
            raise ValueError("--path is required for kind=artifact.")
        raw["path"] = args.path
        if args.sha256:
            raw["sha256"] = args.sha256
        raw["min_bytes"] = args.min_bytes
        if args.must_contain:
            raw["must_contain"] = list(args.must_contain)
        if args.must_not_contain:
            raw["must_not_contain"] = list(args.must_not_contain)
    gate = validate_gate(raw)
    gates = list(data.get("gates") or [])
    if any(g["id"] == gate["id"] for g in gates):
        raise ValueError(f"Gate '{gate['id']}' already exists; remove it explicitly first.")
    gates.append(gate)
    data["gates"] = gates
    write(path, data, update_seal=True)
    reset(path)
    print(json.dumps({"added": gate["id"], "kind": gate["kind"], "seal": gate["seal"], "frozen": sorted(frozen)}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    p_set = sub.add_parser("set")
    p_set.add_argument("--replace-gates", action="store_true",
                       help="Explicitly allow dropping or replacing previously sealed gates.")
    sub.add_parser("show")
    sub.add_parser("now")
    sub.add_parser("clear")

    p_handoff = sub.add_parser("handoff")
    p_handoff.add_argument("--verify", action="store_true",
                           help="Run/re-verify gates at handoff; exit non-zero on stale/failed gates.")

    p_check = sub.add_parser("check")
    p_check.add_argument("--force", action="store_true", help="Re-run all gates even if fresh.")

    p_verify = sub.add_parser("verify")
    p_verify.add_argument("--reuse", action="store_true",
                          help="Fast-path when previously verified and live digests match; rerun if drifted.")
    p_verify.add_argument("--force", action="store_true", help="Ignore prior receipts and reset attempt counts.")
    p_verify.add_argument("--json", action="store_true", help="Emit JSON receipt.")

    sub.add_parser("verify-words")

    p_receipts = sub.add_parser("receipts")
    p_receipts.add_argument("transcript", help="Path to JSONL transcript file to scan for shell check receipts.")

    p_gate = sub.add_parser("gate")
    gate_sub = p_gate.add_subparsers(dest="gate_action", required=True)
    p_ga = gate_sub.add_parser("add")
    p_ga.add_argument("--id", required=True)
    p_ga.add_argument("--kind", choices=GATE_KINDS, required=True)
    p_ga.add_argument("--cwd", default=None)
    p_ga.add_argument("--command", default=None)
    p_ga.add_argument("--path", default=None)
    p_ga.add_argument("--sha256", default=None)
    p_ga.add_argument("--min-bytes", type=int, default=1)
    p_ga.add_argument("--must-contain", action="append", default=[])
    p_ga.add_argument("--must-not-contain", action="append", default=[])
    p_ga.add_argument("--watch", action="append", default=[])
    p_ga.add_argument("--freeze", action="append", default=[])
    p_ga.add_argument("--timeout", type=int, default=DEFAULT_GATE_TIMEOUT)
    p_ga.add_argument("--max-retries", type=int, default=DEFAULT_GATE_MAX_RETRIES)

    gate_sub.add_parser("list")
    p_gr = gate_sub.add_parser("remove")
    p_gr.add_argument("id")

    args = parser.parse_args()

    if args.action == "receipts":
        p = Path(args.transcript)
        if not p.is_file():
            raise ValueError(f"Transcript file not found: {p}")
        print(json.dumps({"receipts": extract_check_receipts(p)}, ensure_ascii=False))
        return

    path = location()

    if args.action == "clear":
        path.unlink(missing_ok=True)
        stamp(path, "gates.seal").unlink(missing_ok=True)
        reset(path)
        return

    if args.action == "set":
        incoming = json.loads(sys.stdin.read(50000))
        if path.exists():
            existing = read(path)
            old_gates = existing.get("gates") or []
            new_gates = incoming.get("gates") or []
            if old_gates and not args.replace_gates:
                if not new_gates or gates_bundle_seal([validate_gate(g) for g in new_gates]) != gates_bundle_seal(old_gates):
                    raise ValueError(
                        "Existing bookmark has sealed gates. Use `now` to update reading, or pass "
                        "`set --replace-gates` / `clear` to explicitly replace gates."
                    )
        write(path, incoming, update_seal=True)
        reset(path)
        data = read(path)
        print("What should this decide or reveal? Trace a short approval back to the proposal and its purpose.")
        if data.get("words"):
            attr = verify_words_attribution(data["words"])
            if attr.get("status") == "agent_authored":
                print("WARNING: " + attr["reason"])
        print(context(data))
        return

    if args.action == "gate":
        if args.gate_action == "add":
            _cmd_gate_add(path, args)
            return
        if not path.exists():
            raise ValueError("Set the bookmark first.")
        data = read(path)
        if args.gate_action == "list":
            fresh = check_freshness(path, data)
            print(json.dumps({"status": fresh[0], "reasons": fresh[1], "gates": data.get("gates") or []}))
            return
        if args.gate_action == "remove":
            gates = data.get("gates") or []
            kept = [g for g in gates if g["id"] != args.id]
            if len(kept) == len(gates):
                raise ValueError(f"Unknown gate id: {args.id}")
            if kept:
                data["gates"] = kept
            else:
                data.pop("gates", None)
            write(path, data, update_seal=True)
            reset(path)
            print(json.dumps({"removed": args.id, "remaining": len(kept)}))
            return

    if not path.exists():
        if args.action == "show":
            print("No saved bookmark in this conversation.")
            return
        raise ValueError("Set the bookmark first.")

    data = read(path)
    gates = data.get("gates") or []

    if args.action == "verify-words":
        print(json.dumps(verify_words_attribution(data.get("words", "")), ensure_ascii=False))
        return

    if args.action == "now":
        ok_seal, seal_err = check_seal_integrity(path, data)
        if not ok_seal:
            raise ValueError(seal_err)
        data["reading"] = sys.stdin.read(802).rstrip("\n")
        write(path, data, update_seal=False)
        reset(path, keep_verify=True)
        print(context(data, freshness=check_freshness(path, data) if gates else None))
        return

    if args.action == "show":
        print(context(data, freshness=check_freshness(path, data) if gates else None))
        return

    if args.action == "handoff":
        print(BRIEF)
        if gates:
            fresh = check_freshness(path, data)
            if args.verify:
                receipt = verify_gates(path, data, reuse=True)
                print(json.dumps({"handoff_verify": receipt["status"], "passed": receipt["passed"], "reasons": receipt["reasons"]}))
                if not receipt["passed"]:
                    sys.exit(1)
            else:
                print(context(data, freshness=fresh))
                if fresh[0] in ("tampered", "stale_after_verified"):
                    print(f"WARNING: Gates are {fresh[0]}: {'; '.join(fresh[1])}")
                return
        print(context(data))
        return

    if args.action == "verify":
        receipt = verify_gates(path, data, reuse=args.reuse, force=args.force)
        if args.json:
            print(json.dumps(receipt))
        else:
            print(f"Verification: {receipt['status']} (passed={receipt['passed']})")
            for reason in receipt.get("reasons") or []:
                print(" - " + reason)
        sys.exit(0 if receipt["passed"] else 1)

    if args.action == "check":
        if gates:
            receipt = verify_gates(path, data, reuse=False, force=args.force)
            print(FINISH)
            print(context(data, freshness=(receipt["status"], receipt["reasons"])))
            print(json.dumps({"verify": receipt["status"], "passed": receipt["passed"], "reasons": receipt["reasons"]}))
            sys.exit(0 if receipt["passed"] else 1)
        stamp(path, "checked").touch(mode=0o600)
        print(FINISH)
        print(context(data))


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
