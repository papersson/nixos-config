#!/usr/bin/env python3
"""Safe SHA-256 agent-write ledger & conflict-preserving workspace revert.

Distilled from Hermes Agent's ``agent/checkpoints/manager.py`` (SHA-256 agent-write
ledger, oversize file preservation, pre-rollback backup) while fixing all four
flaws identified in Study #7:
  1. Captures BOTH explicit tool writes AND shell diffs (``sed -i``, ``mv``,
     ``rm``, ``>``, new untracked files) by diffing against the pre-turn manifest.
  2. Uses blocking ``fcntl.flock`` with timeout and fails loudly if busy (never
     silently drops a snapshot on lock contention).
  3. Consistently removes agent-created untracked files on revert (when still
     matching agent SHA-256) and restores agent-deleted files.
  4. Stores lightweight per-workspace metadata + content-addressed blobs (using
     immutable git blob OIDs for clean tracked files), avoiding global bare-git
     bloat and nested-gitlink lockouts.

Zero external dependencies — Python 3.11+ stdlib only.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Sequence

DEFAULT_MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MiB (Hermes default)
DEFAULT_MAX_FILES = 50_000
DEFAULT_LOCK_TIMEOUT = 10.0
EXIT_CONFLICTS = 3


class SafeRevertError(Exception):
    """Base error for safe_revert operations."""


class LockTimeoutError(SafeRevertError):
    """Raised when the workspace ledger lock cannot be acquired within timeout."""


# ---------------------------------------------------------------------------
# Filesystem, locking, hashing, and git helpers
# ---------------------------------------------------------------------------

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None and tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, stat.S_IMODE(mode))
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None and tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


@contextlib.contextmanager
def workspace_lock(state_dir: Path, *, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[None]:
    """Acquire an exclusive advisory lock with polling timeout (never silent-drop)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + max(0.0, float(timeout))
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.monotonic() >= deadline:
                    raise LockTimeoutError(
                        f"Timed out after {timeout:.1f}s waiting for safe_revert lock {lock_path}"
                    ) from exc
                time.sleep(0.02)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _run_git(workspace: Path, args: Sequence[str]) -> tuple[bool, bytes, bytes]:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, b"", str(exc).encode("utf-8")
    return proc.returncode == 0, proc.stdout, proc.stderr


def detect_git_dir(workspace: Path) -> Path | None:
    ok, out, _ = _run_git(workspace, ["rev-parse", "--git-dir"])
    if not ok:
        return None
    raw = out.decode("utf-8", errors="replace").strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_absolute() else (workspace / p).resolve()


def resolve_state_dir(workspace: Path, explicit: str | Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit).resolve()
    git_dir = detect_git_dir(workspace)
    if git_dir is not None:
        return (git_dir / "safe-revert").resolve()
    return (workspace / ".safe-revert").resolve()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _git_head_blob_oids(workspace: Path) -> dict[str, str]:
    """Return ``{rel_posix_path: git_blob_oid}`` for regular files in HEAD."""
    ok, out, _ = _run_git(workspace, ["ls-tree", "-r", "-z", "HEAD"])
    if not ok or not out:
        return {}
    blobs: dict[str, str] = {}
    for rec in out.split(b"\x00"):
        if not rec or b"\t" not in rec:
            continue
        meta, raw_path = rec.split(b"\t", 1)
        parts = meta.decode("ascii", errors="replace").split()
        if len(parts) >= 3 and parts[1] == "blob" and parts[0] in ("100644", "100755"):
            rel = raw_path.decode("utf-8", errors="surrogateescape")
            blobs[rel] = parts[2]
    return blobs


def _git_dirty_paths(workspace: Path) -> set[str]:
    """Return paths differing from HEAD (staged, unstaged, or untracked)."""
    dirty: set[str] = set()
    ok, out, _ = _run_git(workspace, ["status", "--porcelain=v1", "-z", "-uall"])
    if not ok or not out:
        return dirty
    tokens = out.split(b"\x00")
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        idx += 1
        if len(tok) < 4:
            continue
        status = tok[:2].decode("ascii", errors="replace")
        rel = tok[3:].decode("utf-8", errors="surrogateescape")
        dirty.add(rel)
        # Rename/copy entries consume one extra NUL-terminated source path.
        if "R" in status or "C" in status:
            if idx < len(tokens):
                src = tokens[idx].decode("utf-8", errors="surrogateescape")
                dirty.add(src)
                idx += 1
    return dirty


def _enumerate_workspace_files(
    workspace: Path,
    state_dir: Path,
    *,
    use_git: bool,
    max_files: int = DEFAULT_MAX_FILES,
) -> list[str]:
    """List workspace-relative POSIX paths for all non-ignored regular files."""
    rel_paths: list[str] = []
    if use_git:
        ok, out, _ = _run_git(
            workspace,
            ["ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        )
        if ok:
            seen: set[str] = set()
            for raw in out.split(b"\x00"):
                if not raw:
                    continue
                rel = raw.decode("utf-8", errors="surrogateescape")
                if rel in seen:
                    continue
                seen.add(rel)
                full = workspace / rel
                if full.is_symlink() or not full.is_file():
                    continue
                if _is_within(full, state_dir):
                    continue
                rel_paths.append(rel)
            if len(rel_paths) > max_files:
                raise SafeRevertError(
                    f"Workspace exceeds max_files cap ({len(rel_paths):,} > {max_files:,})"
                )
            rel_paths.sort()
            return rel_paths

    # Non-git fallback walk.
    for dirpath, dirnames, filenames in os.walk(workspace, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in (".git", ".safe-revert") and not _is_within(current / d, state_dir)
        ]
        for fname in sorted(filenames):
            full = current / fname
            if full.is_symlink() or not full.is_file():
                continue
            if _is_within(full, state_dir):
                continue
            rel_paths.append(full.relative_to(workspace).as_posix())
            if len(rel_paths) > max_files:
                raise SafeRevertError(
                    f"Workspace exceeds max_files cap (> {max_files:,})"
                )
    rel_paths.sort()
    return rel_paths


# ---------------------------------------------------------------------------
# Core Manager: begin / record / revert / status / list
# ---------------------------------------------------------------------------

@dataclass
class RevertReport:
    turn_id: str
    dry_run: bool
    restored: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    already_clean: list[str] = field(default_factory=list)
    skipped_oversize: list[str] = field(default_factory=list)
    backup_dir: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "dry_run": self.dry_run,
            "restored": self.restored,
            "deleted": self.deleted,
            "conflicts": self.conflicts,
            "already_clean": self.already_clean,
            "skipped_oversize": self.skipped_oversize,
            "backup_dir": self.backup_dir,
            "summary": {
                "restored_count": len(self.restored),
                "deleted_count": len(self.deleted),
                "conflict_count": len(self.conflicts),
                "already_clean_count": len(self.already_clean),
                "skipped_oversize_count": len(self.skipped_oversize),
            },
        }


class SafeRevertManager:
    """Turn-scoped SHA-256 snapshot, agent-write ledger, and safe reverter."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        state_dir: str | Path | None = None,
        max_file_size_bytes: int = DEFAULT_MAX_FILE_SIZE_BYTES,
        max_files: int = DEFAULT_MAX_FILES,
        lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        if not self.workspace.is_dir():
            raise SafeRevertError(f"Workspace is not a directory: {self.workspace}")
        self.git_dir = detect_git_dir(self.workspace)
        self.is_git = self.git_dir is not None
        self.state_dir = resolve_state_dir(self.workspace, state_dir)
        self.blobs_dir = self.state_dir / "blobs"
        self.turns_dir = self.state_dir / "turns"
        self.max_file_size_bytes = int(max_file_size_bytes)
        self.max_files = int(max_files)
        self.lock_timeout = float(lock_timeout)

    def _turn_dir(self, turn_id: str) -> Path:
        safe = Path(turn_id).name
        if safe != turn_id or not safe or safe in (".", ".."):
            raise SafeRevertError(f"Invalid turn_id: {turn_id!r}")
        return self.turns_dir / safe

    def _store_blob(self, src_path: Path, digest: str) -> str:
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        blob_path = self.blobs_dir / digest
        if blob_path.is_file() and sha256_file(blob_path) == digest:
            return digest
        data = src_path.read_bytes()
        if sha256_bytes(data) != digest:
            digest = sha256_bytes(data)
            blob_path = self.blobs_dir / digest
        _atomic_write_bytes(blob_path, data)
        return digest

    def _load_baseline_bytes(self, rel: str, entry: dict[str, Any]) -> bytes:
        """Retrieve exact pre-turn bytes verified against ``entry['sha256']``."""
        expected = entry["sha256"]
        blob_ref = entry.get("blob")
        if blob_ref:
            bp = self.blobs_dir / blob_ref
            if bp.is_file():
                data = bp.read_bytes()
                if sha256_bytes(data) == expected:
                    return data

        git_oid = entry.get("git_blob_oid")
        if git_oid and self.is_git:
            ok, data, err = _run_git(self.workspace, ["cat-file", "blob", git_oid])
            if ok and sha256_bytes(data) == expected:
                return data
            raise SafeRevertError(
                f"Git blob {git_oid} for {rel} failed SHA-256 verification: "
                f"{err.decode('utf-8', errors='replace').strip()}"
            )

        raise SafeRevertError(
            f"Missing verified pre-turn baseline content for {rel} (sha256={expected[:12]})"
        )

    def _latest_turn_id(self) -> str:
        latest_file = self.state_dir / "latest.json"
        if not latest_file.is_file():
            raise SafeRevertError("No turns recorded for this workspace (run 'begin' first)")
        data = json.loads(latest_file.read_text(encoding="utf-8"))
        turn_id = data.get("turn_id")
        if not turn_id:
            raise SafeRevertError("Corrupt latest.json: missing turn_id")
        return str(turn_id)

    def _resolve_rel_path(self, raw_path: str | Path) -> str:
        p = Path(raw_path)
        full = p.resolve() if p.is_absolute() else (self.workspace / p).resolve()
        try:
            return full.relative_to(self.workspace).as_posix()
        except ValueError as exc:
            raise SafeRevertError(f"Path escapes workspace: {raw_path}") from exc

    def begin(self, *, turn_id: str | None = None, label: str = "") -> dict[str, Any]:
        """Capture a pre-turn workspace SHA-256 manifest and baseline blobs."""
        with workspace_lock(self.state_dir, timeout=self.lock_timeout):
            tid = turn_id or f"turn-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:6]}"
            tdir = self._turn_dir(tid)
            if tdir.exists():
                raise SafeRevertError(f"Turn already exists: {tid}")

            rel_files = _enumerate_workspace_files(
                self.workspace, self.state_dir, use_git=self.is_git, max_files=self.max_files
            )
            head_oids = _git_head_blob_oids(self.workspace) if self.is_git else {}
            dirty = _git_dirty_paths(self.workspace) if self.is_git else set()

            manifest: dict[str, dict[str, Any]] = {}
            blobs_saved = 0
            oversize_count = 0

            for rel in rel_files:
                full = self.workspace / rel
                st = full.stat()
                size = st.st_size
                mode = stat.S_IMODE(st.st_mode)
                oversize = size > self.max_file_size_bytes
                if oversize:
                    oversize_count += 1
                    manifest[rel] = {
                        "sha256": None,
                        "size": size,
                        "mode": mode,
                        "mtime_ns": st.st_mtime_ns,
                        "oversize": True,
                        "blob": None,
                        "git_blob_oid": None,
                    }
                    continue

                digest = sha256_file(full)
                git_oid = head_oids.get(rel) if (self.is_git and rel not in dirty) else None
                blob_ref: str | None = None
                if git_oid is None:
                    # Dirty/untracked or non-git file: persist pre-turn bytes in content-addressed blob store.
                    blob_ref = self._store_blob(full, digest)
                    blobs_saved += 1

                manifest[rel] = {
                    "sha256": digest,
                    "size": size,
                    "mode": mode,
                    "mtime_ns": st.st_mtime_ns,
                    "oversize": False,
                    "blob": blob_ref,
                    "git_blob_oid": git_oid,
                }

            turn_meta = {
                "turn_id": tid,
                "label": label,
                "workspace": str(self.workspace),
                "is_git": self.is_git,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "file_count": len(manifest),
                "blobs_saved": blobs_saved,
                "oversize_count": oversize_count,
                "max_file_size_bytes": self.max_file_size_bytes,
            }
            tdir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(tdir / "meta.json", turn_meta)
            _atomic_write_json(tdir / "begin_manifest.json", manifest)
            _atomic_write_json(tdir / "ledger.json", {"turn_id": tid, "entries": {}})
            _atomic_write_json(self.state_dir / "latest.json", {"turn_id": tid})
            return turn_meta

    def record(
        self,
        *,
        turn_id: str | None = None,
        explicit_files: Sequence[str | Path] = (),
        scan_workspace: bool = True,
    ) -> dict[str, Any]:
        """Record agent-authored changes (explicit tool writes + shell/untracked diffs)."""
        with workspace_lock(self.state_dir, timeout=self.lock_timeout):
            tid = turn_id or self._latest_turn_id()
            tdir = self._turn_dir(tid)
            begin_path = tdir / "begin_manifest.json"
            ledger_path = tdir / "ledger.json"
            if not begin_path.is_file():
                raise SafeRevertError(f"Unknown turn: {tid}")

            begin_manifest: dict[str, dict[str, Any]] = json.loads(begin_path.read_text(encoding="utf-8"))
            ledger_data: dict[str, Any] = (
                json.loads(ledger_path.read_text(encoding="utf-8"))
                if ledger_path.is_file()
                else {"turn_id": tid, "entries": {}}
            )
            entries: dict[str, dict[str, Any]] = ledger_data.setdefault("entries", {})

            explicit_set: set[str] = {self._resolve_rel_path(p) for p in explicit_files}
            candidate_paths: set[str] = set(explicit_set)

            if scan_workspace:
                current_files = set(
                    _enumerate_workspace_files(
                        self.workspace, self.state_dir, use_git=self.is_git, max_files=self.max_files
                    )
                )
                candidate_paths.update(current_files)
                candidate_paths.update(begin_manifest.keys())

            now_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            recorded_now: list[dict[str, Any]] = []

            for rel in sorted(candidate_paths):
                full = self.workspace / rel
                in_begin = rel in begin_manifest
                begin_entry = begin_manifest.get(rel)
                exists_now = (not full.is_symlink()) and full.is_file()
                is_explicit = rel in explicit_set

                if in_begin and not exists_now:
                    # File existed before turn and is now deleted.
                    source = "both" if (is_explicit and scan_workspace) else ("explicit" if is_explicit else "shell_diff")
                    entry = {
                        "path": rel,
                        "action": "deleted",
                        "begin_sha256": begin_entry["sha256"],
                        "agent_sha256": None,
                        "oversize": bool(begin_entry.get("oversize")),
                        "source": source,
                        "recorded_at": now_ts,
                    }
                    entries[rel] = entry
                    recorded_now.append(entry)
                    continue

                if not exists_now:
                    continue

                st = full.stat()
                oversize = st.st_size > self.max_file_size_bytes
                curr_sha = None if oversize else sha256_file(full)

                if not in_begin:
                    # Newly created file during the turn.
                    source = "both" if (is_explicit and scan_workspace) else ("explicit" if is_explicit else "shell_diff")
                    entry = {
                        "path": rel,
                        "action": "created",
                        "begin_sha256": None,
                        "agent_sha256": curr_sha,
                        "oversize": oversize,
                        "source": source,
                        "recorded_at": now_ts,
                    }
                    entries[rel] = entry
                    recorded_now.append(entry)
                else:
                    # Existed before turn — check if content changed.
                    begin_sha = begin_entry["sha256"]
                    changed = (
                        (not oversize and begin_sha is not None and curr_sha != begin_sha)
                        or (oversize != bool(begin_entry.get("oversize")))
                    )
                    if changed:
                        prev_source = entries.get(rel, {}).get("source")
                        if is_explicit and prev_source == "shell_diff":
                            source = "both"
                        elif is_explicit:
                            source = "explicit"
                        else:
                            source = "both" if prev_source == "explicit" else "shell_diff"
                        entry = {
                            "path": rel,
                            "action": "modified",
                            "begin_sha256": begin_sha,
                            "agent_sha256": curr_sha,
                            "oversize": oversize or bool(begin_entry.get("oversize")),
                            "source": source,
                            "recorded_at": now_ts,
                        }
                        entries[rel] = entry
                        recorded_now.append(entry)
                    elif is_explicit and rel in entries:
                        # Explicitly touched back to original baseline.
                        entries[rel]["agent_sha256"] = curr_sha
                        entries[rel]["recorded_at"] = now_ts

            ledger_data["updated_at"] = now_ts
            _atomic_write_json(ledger_path, ledger_data)
            return {
                "turn_id": tid,
                "recorded_count": len(entries),
                "entries": [entries[k] for k in sorted(entries)],
            }

    def revert(
        self,
        *,
        turn_id: str | None = None,
        dry_run: bool = False,
        remove_empty_dirs: bool = True,
    ) -> RevertReport:
        """Safely revert ONLY files whose current SHA-256 still matches the agent ledger."""
        with workspace_lock(self.state_dir, timeout=self.lock_timeout):
            tid = turn_id or self._latest_turn_id()
            tdir = self._turn_dir(tid)
            begin_path = tdir / "begin_manifest.json"
            ledger_path = tdir / "ledger.json"
            if not begin_path.is_file() or not ledger_path.is_file():
                raise SafeRevertError(f"Incomplete turn metadata for {tid}")

            begin_manifest: dict[str, dict[str, Any]] = json.loads(begin_path.read_text(encoding="utf-8"))
            ledger_data: dict[str, Any] = json.loads(ledger_path.read_text(encoding="utf-8"))
            entries: dict[str, dict[str, Any]] = ledger_data.get("entries", {})

            report = RevertReport(turn_id=tid, dry_run=dry_run)
            backup_root: Path | None = None

            def _ensure_backup(rel: str, full: Path) -> None:
                nonlocal backup_root
                if dry_run or not full.is_file():
                    return
                if backup_root is None:
                    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
                    backup_root = tdir / f"pre-revert-backup-{stamp}-{uuid.uuid4().hex[:4]}"
                    report.backup_dir = str(backup_root)
                dest = backup_root / rel
                _atomic_write_bytes(dest, full.read_bytes(), mode=full.stat().st_mode)

            for rel in sorted(entries):
                entry = entries[rel]
                action = entry["action"]
                full = self.workspace / rel
                exists_now = (not full.is_symlink()) and full.is_file()

                if entry.get("oversize"):
                    report.skipped_oversize.append(rel)
                    continue

                if action == "modified":
                    begin_entry = begin_manifest[rel]
                    begin_sha = entry["begin_sha256"]
                    agent_sha = entry["agent_sha256"]
                    if not exists_now:
                        report.conflicts.append(
                            {
                                "path": rel,
                                "action": action,
                                "reason": "deleted_after_agent",
                                "expected_agent_sha256": agent_sha,
                                "actual_sha256": None,
                            }
                        )
                        continue
                    curr_sha = sha256_file(full)
                    if curr_sha == begin_sha:
                        report.already_clean.append(rel)
                        continue
                    if curr_sha != agent_sha:
                        report.conflicts.append(
                            {
                                "path": rel,
                                "action": action,
                                "reason": "hand_edited_after_agent",
                                "expected_agent_sha256": agent_sha,
                                "actual_sha256": curr_sha,
                            }
                        )
                        continue
                    # Exact SHA-256 match with recorded agent write -> safe to restore baseline!
                    baseline_bytes = self._load_baseline_bytes(rel, begin_entry)
                    if not dry_run:
                        _ensure_backup(rel, full)
                        _atomic_write_bytes(full, baseline_bytes, mode=begin_entry.get("mode"))
                    report.restored.append(
                        {
                            "path": rel,
                            "action": "restored_modified",
                            "source": entry.get("source"),
                            "from_sha256": agent_sha,
                            "to_sha256": begin_sha,
                        }
                    )

                elif action == "created":
                    agent_sha = entry["agent_sha256"]
                    if not exists_now:
                        report.already_clean.append(rel)
                        continue
                    if full.stat().st_size > self.max_file_size_bytes:
                        report.skipped_oversize.append(rel)
                        continue
                    curr_sha = sha256_file(full)
                    if curr_sha != agent_sha:
                        report.conflicts.append(
                            {
                                "path": rel,
                                "action": action,
                                "reason": "hand_edited_after_agent",
                                "expected_agent_sha256": agent_sha,
                                "actual_sha256": curr_sha,
                            }
                        )
                        continue
                    if not dry_run:
                        _ensure_backup(rel, full)
                        full.unlink()
                        if remove_empty_dirs:
                            parent = full.parent
                            while parent != self.workspace and _is_within(parent, self.workspace):
                                try:
                                    parent.rmdir()
                                except OSError:
                                    break
                                parent = parent.parent
                    report.deleted.append(
                        {
                            "path": rel,
                            "action": "deleted_created",
                            "source": entry.get("source"),
                            "agent_sha256": agent_sha,
                        }
                    )

                elif action == "deleted":
                    begin_entry = begin_manifest[rel]
                    begin_sha = entry["begin_sha256"]
                    if exists_now:
                        curr_sha = sha256_file(full)
                        if curr_sha == begin_sha:
                            report.already_clean.append(rel)
                        else:
                            report.conflicts.append(
                                {
                                    "path": rel,
                                    "action": action,
                                    "reason": "recreated_after_agent",
                                    "expected_agent_sha256": None,
                                    "actual_sha256": curr_sha,
                                }
                            )
                        continue
                    baseline_bytes = self._load_baseline_bytes(rel, begin_entry)
                    if not dry_run:
                        _atomic_write_bytes(full, baseline_bytes, mode=begin_entry.get("mode"))
                    report.restored.append(
                        {
                            "path": rel,
                            "action": "restored_deleted",
                            "source": entry.get("source"),
                            "to_sha256": begin_sha,
                        }
                    )

            return report

    def list_turns(self) -> list[dict[str, Any]]:
        if not self.turns_dir.is_dir():
            return []
        turns: list[dict[str, Any]] = []
        for tdir in sorted(self.turns_dir.iterdir(), reverse=True):
            meta_file = tdir / "meta.json"
            if meta_file.is_file():
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                ledger_file = tdir / "ledger.json"
                if ledger_file.is_file():
                    meta["recorded_changes"] = len(
                        json.loads(ledger_file.read_text(encoding="utf-8")).get("entries", {})
                    )
                turns.append(meta)
        return turns


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _format_revert_human(report: RevertReport) -> str:
    prefix = "[DRY RUN] " if report.dry_run else ""
    lines = [f"{prefix}safe_revert turn={report.turn_id}"]
    for item in report.restored:
        lines.append(f"  RESTORE  {item['path']} ({item['action']}, source={item.get('source')})")
    for item in report.deleted:
        lines.append(f"  DELETE   {item['path']} ({item['action']}, source={item.get('source')})")
    for item in report.conflicts:
        lines.append(
            f"  CONFLICT {item['path']} ({item['reason']}; kept untouched — "
            f"expected={str(item['expected_agent_sha256'])[:12]} actual={str(item['actual_sha256'])[:12]})"
        )
    for rel in report.skipped_oversize:
        lines.append(f"  SKIP-BIG {rel} (exceeds size cap; preserved)")
    for rel in report.already_clean:
        lines.append(f"  CLEAN    {rel} (already at baseline)")
    if report.backup_dir:
        lines.append(f"  BACKUP   {report.backup_dir}")
    lines.append(
        f"Summary: restored={len(report.restored)} deleted={len(report.deleted)} "
        f"conflicts={len(report.conflicts)} clean={len(report.already_clean)} "
        f"skipped_oversize={len(report.skipped_oversize)}"
    )
    return "\n".join(lines)


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="safe_revert",
        description="SHA-256 agent-write ledger and conflict-preserving workspace revert.",
    )
    parser.add_argument("-C", "--workspace", default=".", help="Workspace root directory")
    parser.add_argument("--state-dir", default=None, help="Override metadata/blob state directory")
    parser.add_argument("--max-file-mb", type=float, default=10.0, help="Max file size in MiB")
    parser.add_argument("--lock-timeout", type=float, default=DEFAULT_LOCK_TIMEOUT)
    parser.add_argument("--json", action="store_true", help="Output structured JSON")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_begin = sub.add_parser("begin", help="Capture pre-turn workspace SHA-256 snapshot")
    p_begin.add_argument("--turn-id", default=None)
    p_begin.add_argument("--label", default="")

    p_rec = sub.add_parser("record", help="Record explicit writes + workspace/shell diffs")
    p_rec.add_argument("--turn-id", default=None)
    p_rec.add_argument("--files", nargs="*", default=(), help="Explicit tool-written file paths")
    p_rec.add_argument("--no-scan", action="store_true", help="Only record --files; skip shell diff scan")

    p_rev = sub.add_parser("revert", help="Safely revert untouched agent edits (preserves hand-edits)")
    p_rev.add_argument("--turn-id", default=None)
    p_rev.add_argument("--dry-run", action="store_true")
    p_rev.add_argument(
        "--fail-on-conflict",
        action="store_true",
        help=f"Exit with code {EXIT_CONFLICTS} if any files had post-turn hand-edits",
    )

    sub.add_parser("list", help="List recorded turns")

    args = parser.parse_args(argv)
    mgr = SafeRevertManager(
        args.workspace,
        state_dir=args.state_dir,
        max_file_size_bytes=int(args.max_file_mb * 1024 * 1024),
        lock_timeout=args.lock_timeout,
    )

    try:
        if args.cmd == "begin":
            meta = mgr.begin(turn_id=args.turn_id, label=args.label)
            if args.json:
                print(json.dumps(meta, indent=2))
            else:
                print(
                    f"Captured begin snapshot turn={meta['turn_id']} "
                    f"(files={meta['file_count']}, blobs_saved={meta['blobs_saved']})"
                )
            return 0

        if args.cmd == "record":
            res = mgr.record(
                turn_id=args.turn_id,
                explicit_files=args.files,
                scan_workspace=not args.no_scan,
            )
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Recorded {res['recorded_count']} agent-touched file(s) for turn={res['turn_id']}")
                for e in res["entries"]:
                    print(f"  {e['action']:8s} {e['path']} (source={e['source']})")
            return 0

        if args.cmd == "revert":
            rep = mgr.revert(turn_id=args.turn_id, dry_run=args.dry_run)
            if args.json:
                print(json.dumps(rep.to_dict(), indent=2))
            else:
                print(_format_revert_human(rep))
            if args.fail_on_conflict and rep.conflicts:
                return EXIT_CONFLICTS
            return 0

        if args.cmd == "list":
            turns = mgr.list_turns()
            if args.json:
                print(json.dumps(turns, indent=2))
            else:
                for t in turns:
                    print(
                        f"{t['turn_id']}  created={t['created_at']}  "
                        f"files={t['file_count']}  changes={t.get('recorded_changes', 0)}  {t.get('label', '')}"
                    )
            return 0
    except SafeRevertError as exc:
        sys.stderr.write(f"safe_revert error: {exc}\n")
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
