#!/usr/bin/env python3
"""Materialize Claude Code plugin skills into ~/.agents/skills and wire Antigravity via skills.json.

Architecture:
- System of record: Claude Code owns ~/.claude/plugins/cache/; users/dotfiles/Nix own
  non-plugin skills outside ~/.claude/.
- Derived store: Plugin skills are materialized into content-addressed immutable directories
  under ~/.agents/.materialized/<name>-<sha256[:12]>/ and exposed at ~/.agents/skills/<name>
  via an atomic symlink swap (os.replace on a sibling temp symlink), guaranteeing glitch-free
  reads and keeping every realpath outside Antigravity's ~/.claude/ protection boundary.
- Antigravity / T3 Code integration: Instead of symlinking skills into ~/.gemini/config/skills/
  (which agy's read_file blocks whenever a symlink resolves outside <GEMINI_HOME>/config/skills/),
  this tool ensures ~/.gemini/config/skills.json registers {"path": "~/.agents/skills"} and
  prunes legacy mirror symlinks from ~/.gemini/config/skills/. Both standalone agy and T3 Code
  (which links ~/.gemini/config/skills.json into its isolated profile) discover and read every
  skill directly at ~/.agents/skills/<name>/SKILL.md.
- Ownership & GC: Managed entries are recorded in ~/.agents/.claude-plugin-sync.json so
  disabled or uninstalled plugins and stale .materialized/ generations are garbage-collected
  without touching unmanaged user or Nix-managed skills.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Literal

MANIFEST_VERSION = 3
SKIP_HASH_NAMES = frozenset({".git", "__pycache__", ".DS_Store"})
PORTABILITY_PATTERNS = (
    re.compile(r"\$\{?CLAUDE_PLUGIN_ROOT\}?"),
    re.compile(r"(?<![A-Za-z0-9_./-])\.\./[^\s\)\]\`\"']+"),
)
AGENTS_SKILLS_ENTRY_PATH = "~/.agents/skills"


class ParseError(ValueError):
    """Raised when an input JSON file is syntactically or structurally invalid."""


@dataclass(frozen=True)
class SyncPaths:
    home: Path
    claude_dir: Path
    installed_plugins: Path
    claude_settings: Path
    claude_skills: Path
    agents_dir: Path
    agents_skills: Path
    materialized_dir: Path
    manifest_file: Path
    lock_file: Path
    gemini_config_dir: Path
    gemini_skills: Path
    gemini_skills_json: Path

    @classmethod
    def from_home(cls, home: Path) -> SyncPaths:
        home = home.expanduser().resolve()
        claude_dir = home / ".claude"
        agents_dir = home / ".agents"
        gemini_config_dir = home / ".gemini" / "config"
        return cls(
            home=home,
            claude_dir=claude_dir,
            installed_plugins=claude_dir / "plugins" / "installed_plugins.json",
            claude_settings=claude_dir / "settings.json",
            claude_skills=claude_dir / "skills",
            agents_dir=agents_dir,
            agents_skills=agents_dir / "skills",
            materialized_dir=agents_dir / ".materialized",
            manifest_file=agents_dir / ".claude-plugin-sync.json",
            lock_file=agents_dir / ".sync.lock",
            gemini_config_dir=gemini_config_dir,
            gemini_skills=gemini_config_dir / "skills",
            gemini_skills_json=gemini_config_dir / "skills.json",
        )


@dataclass(frozen=True)
class PluginSkillSource:
    skill_name: str
    plugin_key: str
    install_path: Path
    source_dir: Path
    tree_hash: str

    @property
    def store_name(self) -> str:
        return f"{self.skill_name}-{self.tree_hash[:12]}"


@dataclass(frozen=True)
class ManagedEntry:
    plugin_key: str
    install_path: str
    tree_hash: str
    store_name: str


@dataclass(frozen=True)
class SyncManifest:
    version: int = MANIFEST_VERSION
    input_fingerprint: str = ""
    managed: dict[str, ManagedEntry] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "input_fingerprint": self.input_fingerprint,
            "managed": {
                name: {
                    "plugin_key": entry.plugin_key,
                    "install_path": entry.install_path,
                    "tree_hash": entry.tree_hash,
                    "store_name": entry.store_name,
                }
                for name, entry in sorted(self.managed.items())
            },
        }


@dataclass(frozen=True)
class DirEntryState:
    name: str
    path: Path
    is_symlink: bool
    link_target: str | None
    exists: bool
    is_dir: bool
    has_skill_md: bool
    resolved: Path | None


ActionKind = Literal[
    "materialize",
    "atomic_symlink",
    "write_skills_json",
    "remove_link",
    "remove_tree",
    "skip",
]


@dataclass(frozen=True)
class PlanAction:
    kind: ActionKind
    target: Path
    source: Path | None = None
    link_value: str | None = None
    json_payload: str | None = None
    reason: str = ""
    scope: str = ""


@dataclass(frozen=True)
class SyncPlan:
    actions: tuple[PlanAction, ...]
    new_managed: dict[str, ManagedEntry]
    warnings: tuple[str, ...] = ()

    @property
    def mutating_actions(self) -> tuple[PlanAction, ...]:
        return tuple(a for a in self.actions if a.kind != "skip")


@dataclass(frozen=True)
class DiagnosticIssue:
    severity: Literal["error", "warning"]
    category: str
    path: str
    message: str


# ---------------------------------------------------------------------------
# Parsing (boundary validation) & hashing
# ---------------------------------------------------------------------------


def parse_disabled_plugins(settings_path: Path) -> frozenset[str]:
    if not settings_path.is_file():
        return frozenset()
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ParseError(f"Invalid settings JSON at {settings_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ParseError(f"Expected JSON object in {settings_path}")
    enabled = raw.get("enabledPlugins", {})
    if enabled is None:
        return frozenset()
    if not isinstance(enabled, dict):
        raise ParseError(f"Expected 'enabledPlugins' object in {settings_path}")
    return frozenset(k for k, v in enabled.items() if isinstance(k, str) and v is False)


def parse_manifest(manifest_path: Path) -> SyncManifest:
    if not manifest_path.is_file():
        return SyncManifest()
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ParseError(f"Invalid manifest JSON at {manifest_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ParseError(f"Expected JSON object in {manifest_path}")
    raw_managed = raw.get("managed", {})
    if not isinstance(raw_managed, dict):
        raise ParseError(f"Expected 'managed' object in {manifest_path}")
    managed: dict[str, ManagedEntry] = {}
    for name, item in raw_managed.items():
        if not isinstance(name, str) or not isinstance(item, dict):
            raise ParseError(f"Invalid managed entry for {name!r} in {manifest_path}")
        try:
            managed[name] = ManagedEntry(
                plugin_key=str(item["plugin_key"]),
                install_path=str(item["install_path"]),
                tree_hash=str(item["tree_hash"]),
                store_name=str(item["store_name"]),
            )
        except KeyError as exc:
            raise ParseError(f"Missing key {exc} in managed entry {name!r}") from exc
    return SyncManifest(
        version=int(raw.get("version", MANIFEST_VERSION)),
        input_fingerprint=str(raw.get("input_fingerprint", "")),
        managed=managed,
    )


def parse_skills_json(skills_json_path: Path) -> dict[str, object] | None:
    if not skills_json_path.is_file():
        return None
    try:
        raw = json.loads(skills_json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ParseError(f"Invalid skills.json at {skills_json_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ParseError(f"Expected JSON object in {skills_json_path}")
    return raw


def _skills_json_has_agents_entry(raw: dict[str, object] | None, paths: SyncPaths) -> bool:
    if raw is None:
        return False
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return False
    expected = paths.agents_skills.resolve()
    for item in entries:
        if not isinstance(item, dict):
            continue
        p = item.get("path")
        if not isinstance(p, str):
            continue
        if p == AGENTS_SKILLS_ENTRY_PATH:
            return True
        expanded = Path(paths.home / p[2:]) if p.startswith("~/") else Path(p)
        try:
            if expanded.resolve() == expected:
                return True
        except OSError:
            continue
    return False


def hash_skill_tree(skill_dir: Path) -> str:
    """Compute a deterministic SHA-256 digest of a skill directory's contents."""
    hasher = hashlib.sha256()
    root = skill_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_HASH_NAMES)
        rel_dir = Path(dirpath).relative_to(root)
        for fname in sorted(f for f in filenames if f not in SKIP_HASH_NAMES):
            fpath = Path(dirpath) / fname
            rel_path = (rel_dir / fname).as_posix()
            hasher.update(rel_path.encode("utf-8"))
            hasher.update(b"\0")
            if fpath.is_symlink():
                hasher.update(b"L")
                hasher.update(os.readlink(fpath).encode("utf-8"))
            else:
                st = fpath.lstat()
                mode_tag = b"X" if (st.st_mode & 0o111) else b"F"
                hasher.update(mode_tag)
                with fpath.open("rb") as fh:
                    while chunk := fh.read(65536):
                        hasher.update(chunk)
            hasher.update(b"\0")
    return hasher.hexdigest()


def parse_installed_plugins(
    installed_path: Path,
    disabled_plugins: frozenset[str],
    exclude_plugins: frozenset[str] = frozenset(),
) -> list[PluginSkillSource]:
    if not installed_path.is_file():
        return []
    try:
        raw = json.loads(installed_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ParseError(f"Invalid installed_plugins JSON at {installed_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ParseError(f"Expected JSON object in {installed_path}")
    plugins_map = raw.get("plugins", {})
    if not isinstance(plugins_map, dict):
        raise ParseError(f"Expected 'plugins' object in {installed_path}")

    found: dict[str, PluginSkillSource] = {}
    for plugin_key, installs in sorted(plugins_map.items()):
        if not isinstance(plugin_key, str) or not isinstance(installs, list) or not installs:
            continue
        plugin_name = plugin_key.split("@", 1)[0]
        if (
            plugin_key in disabled_plugins
            or plugin_key in exclude_plugins
            or plugin_name in exclude_plugins
        ):
            continue
        first = installs[0]
        if not isinstance(first, dict):
            continue
        install_raw = first.get("installPath")
        if not isinstance(install_raw, str) or not install_raw:
            continue
        install_path = Path(install_raw)
        skills_dir = install_path / "skills"
        if not skills_dir.is_dir():
            continue
        for child in sorted(skills_dir.iterdir()):
            if child.name.startswith("."):
                continue
            if child.is_dir() and (child / "SKILL.md").is_file():
                resolved_child = child.resolve()
                found[child.name] = PluginSkillSource(
                    skill_name=child.name,
                    plugin_key=plugin_key,
                    install_path=install_path,
                    source_dir=resolved_child,
                    tree_hash=hash_skill_tree(resolved_child),
                )
    return [found[k] for k in sorted(found)]


def scan_dir_entries(directory: Path) -> dict[str, DirEntryState]:
    entries: dict[str, DirEntryState] = {}
    if not directory.is_dir():
        return entries
    for child in sorted(directory.iterdir()):
        if child.name.startswith("."):
            continue
        is_sym = child.is_symlink()
        link_target = os.readlink(child) if is_sym else None
        exists = child.exists()
        is_dir = exists and child.is_dir()
        has_skill_md = is_dir and (child / "SKILL.md").is_file()
        resolved = child.resolve() if exists else None
        entries[child.name] = DirEntryState(
            name=child.name,
            path=child,
            is_symlink=is_sym,
            link_target=link_target,
            exists=exists,
            is_dir=is_dir,
            has_skill_md=has_skill_md,
            resolved=resolved,
        )
    return entries


def is_under_dir(path: Path | None, ancestor: Path) -> bool:
    if path is None:
        return False
    try:
        path.resolve().relative_to(ancestor.resolve())
        return True
    except ValueError:
        return False


def is_nix_managed(entry: DirEntryState | None) -> bool:
    if entry is None or not entry.is_symlink or entry.link_target is None:
        return False
    return entry.link_target.startswith("/nix/store/") or (
        entry.resolved is not None and str(entry.resolved).startswith("/nix/store/")
    )


def _is_nix_store_file(path: Path) -> bool:
    if not path.is_symlink():
        return False
    try:
        return os.readlink(path).startswith("/nix/store/") or str(path.resolve()).startswith("/nix/store/")
    except OSError:
        return False


def compute_fast_fingerprint(paths: SyncPaths, exclude_plugins: frozenset[str], sync_claude: bool) -> str:
    """Cheap stat-only fingerprint for early cutoff when nothing on disk changed."""
    hasher = hashlib.sha256()
    hasher.update(f"v={MANIFEST_VERSION};sync_claude={int(sync_claude)};".encode("utf-8"))
    hasher.update(("excl=" + ",".join(sorted(exclude_plugins)) + ";").encode("utf-8"))

    for meta_file in (paths.installed_plugins, paths.claude_settings, paths.gemini_skills_json):
        try:
            st = meta_file.stat()
            hasher.update(f"{meta_file}:{st.st_mtime_ns}:{st.st_size};".encode("utf-8"))
        except OSError:
            hasher.update(f"{meta_file}:MISSING;".encode("utf-8"))

    for directory in (paths.agents_skills, paths.gemini_skills, paths.materialized_dir):
        hasher.update(f"DIR:{directory}:".encode("utf-8"))
        if directory.is_dir():
            for child in sorted(directory.iterdir()):
                if child.name.startswith("."):
                    continue
                try:
                    st = child.lstat()
                    target = os.readlink(child) if child.is_symlink() else "DIR"
                    hasher.update(f"{child.name}={target}:{st.st_mtime_ns};".encode("utf-8"))
                except OSError:
                    hasher.update(f"{child.name}=ERR;".encode("utf-8"))
        else:
            hasher.update(b"MISSING;")

    if sync_claude and paths.claude_skills.is_dir():
        hasher.update(b"CLAUDE_SKILLS:")
        for child in sorted(paths.claude_skills.iterdir()):
            if child.name.startswith("."):
                continue
            try:
                st = child.lstat()
                target = os.readlink(child) if child.is_symlink() else "DIR"
                hasher.update(f"{child.name}={target}:{st.st_mtime_ns};".encode("utf-8"))
            except OSError:
                hasher.update(f"{child.name}=ERR;".encode("utf-8"))

    return hasher.hexdigest()


# ---------------------------------------------------------------------------
# Functional core: pure reconciliation planner
# ---------------------------------------------------------------------------


def _is_legacy_claude_plugin_link(entry: DirEntryState, claude_dir: Path) -> bool:
    if not entry.is_symlink or entry.link_target is None:
        return False
    plugin_cache = claude_dir / "plugins" / "cache"
    target_path = Path(entry.link_target)
    if not target_path.is_absolute():
        target_path = (entry.path.parent / target_path).resolve()
    return is_under_dir(target_path, plugin_cache)


def _is_materialized_link(entry: DirEntryState) -> bool:
    if not entry.is_symlink or entry.link_target is None:
        return False
    return entry.link_target.startswith("../.materialized/")


def build_plan(
    paths: SyncPaths,
    plugin_sources: list[PluginSkillSource],
    manifest: SyncManifest,
    agents_entries: dict[str, DirEntryState],
    gemini_entries: dict[str, DirEntryState],
    claude_entries: dict[str, DirEntryState],
    existing_store_dirs: frozenset[str],
    gemini_skills_json_data: dict[str, object] | None,
    gemini_skills_json_is_nix: bool = False,
    sync_claude_skills: bool = False,
) -> SyncPlan:
    """Compute a complete, idempotent reconciliation plan with zero side effects."""
    actions: list[PlanAction] = []
    warnings: list[str] = []
    new_managed: dict[str, ManagedEntry] = {}

    sources_by_name = {s.skill_name: s for s in plugin_sources}
    post_agents_valid: dict[str, Path] = {}
    referenced_stores: set[str] = set()

    # Track already-existing unmanaged valid entries in ~/.agents/skills
    for name, entry in sorted(agents_entries.items()):
        if name in sources_by_name or name in manifest.managed:
            continue
        if entry.has_skill_md and entry.resolved is not None:
            post_agents_valid[name] = entry.resolved
            if is_under_dir(entry.resolved, paths.claude_dir):
                warnings.append(
                    f"~/.agents/skills/{name} resolves inside ~/.claude ({entry.resolved}); "
                    "move its canonical folder outside ~/.claude so Antigravity can read it."
                )

    # 1. Materialize active Claude plugin skills into ~/.agents/.materialized/ and swap symlink
    for name, src in sorted(sources_by_name.items()):
        existing = agents_entries.get(name)
        desired_rel = f"../.materialized/{src.store_name}"
        store_path = paths.materialized_dir / src.store_name

        if is_nix_managed(existing):
            actions.append(
                PlanAction(
                    kind="skip",
                    target=paths.agents_skills / name,
                    reason="nix_managed",
                    scope="agents",
                )
            )
            if existing is not None and existing.resolved is not None:
                post_agents_valid[name] = existing.resolved
            continue

        if existing is not None and not existing.is_symlink:
            actions.append(
                PlanAction(
                    kind="skip",
                    target=paths.agents_skills / name,
                    reason="unmanaged_real_dir",
                    scope="agents",
                )
            )
            if existing.has_skill_md and existing.resolved is not None:
                post_agents_valid[name] = existing.resolved
            continue

        if (
            existing is not None
            and existing.is_symlink
            and name not in manifest.managed
            and not _is_legacy_claude_plugin_link(existing, paths.claude_dir)
            and not _is_materialized_link(existing)
        ):
            actions.append(
                PlanAction(
                    kind="skip",
                    target=paths.agents_skills / name,
                    reason="unmanaged_symlink",
                    scope="agents",
                )
            )
            if existing.has_skill_md and existing.resolved is not None:
                post_agents_valid[name] = existing.resolved
            continue

        if src.store_name not in existing_store_dirs:
            actions.append(
                PlanAction(
                    kind="materialize",
                    target=store_path,
                    source=src.source_dir,
                    reason=f"plugin:{src.plugin_key}",
                    scope="materialized",
                )
            )

        if existing is None or existing.link_target != desired_rel:
            actions.append(
                PlanAction(
                    kind="atomic_symlink",
                    target=paths.agents_skills / name,
                    link_value=desired_rel,
                    reason="update" if existing is not None else "create",
                    scope="agents",
                )
            )
        else:
            actions.append(
                PlanAction(
                    kind="skip",
                    target=paths.agents_skills / name,
                    reason="unchanged",
                    scope="agents",
                )
            )

        referenced_stores.add(src.store_name)
        new_managed[name] = ManagedEntry(
            plugin_key=src.plugin_key,
            install_path=str(src.install_path),
            tree_hash=src.tree_hash,
            store_name=src.store_name,
        )
        post_agents_valid[name] = store_path

    # 2. Prune removed/disabled managed skills from ~/.agents/skills
    for name in sorted(manifest.managed):
        if name in sources_by_name:
            continue
        existing = agents_entries.get(name)
        if existing is not None and existing.is_symlink and _is_materialized_link(existing):
            actions.append(
                PlanAction(
                    kind="remove_link",
                    target=existing.path,
                    reason="plugin_removed_or_disabled",
                    scope="agents",
                )
            )

    # Also prune dangling symlinks in ~/.agents/skills (except Nix store links)
    for name, existing in sorted(agents_entries.items()):
        if name in sources_by_name or name in manifest.managed:
            continue
        if existing.is_symlink and not existing.exists and not is_nix_managed(existing):
            actions.append(
                PlanAction(
                    kind="remove_link",
                    target=existing.path,
                    reason="dangling",
                    scope="agents",
                )
            )

    # 3. Garbage-collect unreferenced ~/.agents/.materialized/* directories
    for store_name in sorted(existing_store_dirs):
        if store_name not in referenced_stores:
            actions.append(
                PlanAction(
                    kind="remove_tree",
                    target=paths.materialized_dir / store_name,
                    reason="unreferenced_generation",
                    scope="materialized",
                )
            )

    # 4. Ensure ~/.gemini/config/skills.json registers ~/.agents/skills
    if gemini_skills_json_is_nix:
        actions.append(
            PlanAction(
                kind="skip",
                target=paths.gemini_skills_json,
                reason="nix_managed",
                scope="gemini",
            )
        )
    elif not _skills_json_has_agents_entry(gemini_skills_json_data, paths):
        merged: dict[str, object] = dict(gemini_skills_json_data or {})
        raw_entries = merged.get("entries")
        entries_list = list(raw_entries) if isinstance(raw_entries, list) else []
        entries_list.append({"path": AGENTS_SKILLS_ENTRY_PATH})
        merged["entries"] = entries_list
        actions.append(
            PlanAction(
                kind="write_skills_json",
                target=paths.gemini_skills_json,
                json_payload=json.dumps(merged, indent=2) + "\n",
                reason="register_agents_skills",
                scope="gemini",
            )
        )
    else:
        actions.append(
            PlanAction(
                kind="skip",
                target=paths.gemini_skills_json,
                reason="unchanged",
                scope="gemini",
            )
        )

    # 5. Prune legacy mirror symlinks & dangling symlinks in ~/.gemini/config/skills/
    # (Symlinks inside ~/.gemini/config/skills/ pointing outside it are shadowed over skills.json
    # and rejected by agy's read_file boundary check.)
    for name, existing_gem in sorted(gemini_entries.items()):
        if is_nix_managed(existing_gem):
            continue
        if existing_gem.is_symlink and (
            not existing_gem.exists
            or existing_gem.link_target == f"../../../.agents/skills/{name}"
            or (
                existing_gem.resolved is not None
                and is_under_dir(existing_gem.resolved, paths.agents_dir)
            )
        ):
            actions.append(
                PlanAction(
                    kind="remove_link",
                    target=existing_gem.path,
                    reason="replaced_by_skills_json",
                    scope="gemini",
                )
            )

    # 6. Optional: outward-link non-plugin skills from ~/.agents/skills/* into ~/.claude/skills/*
    if sync_claude_skills:
        for name, resolved_target in sorted(post_agents_valid.items()):
            # Never link plugin-managed skills into ~/.claude/skills/ (prevents double-loading)
            if name in sources_by_name or name in new_managed:
                continue
            if is_under_dir(resolved_target, paths.claude_dir):
                continue
            existing_cl = claude_entries.get(name)
            desired_target = str(paths.agents_skills / name)
            if is_nix_managed(existing_cl):
                actions.append(
                    PlanAction(
                        kind="skip",
                        target=paths.claude_skills / name,
                        reason="nix_managed",
                        scope="claude",
                    )
                )
                continue
            if existing_cl is not None and not existing_cl.is_symlink:
                actions.append(
                    PlanAction(
                        kind="skip",
                        target=paths.claude_skills / name,
                        reason="unmanaged_real_dir",
                        scope="claude",
                    )
                )
                continue
            if existing_cl is None or existing_cl.link_target != desired_target:
                actions.append(
                    PlanAction(
                        kind="atomic_symlink",
                        target=paths.claude_skills / name,
                        link_value=desired_target,
                        reason="update" if existing_cl is not None else "create",
                        scope="claude",
                    )
                )
            else:
                actions.append(
                    PlanAction(
                        kind="skip",
                        target=paths.claude_skills / name,
                        reason="unchanged",
                        scope="claude",
                    )
                )

    return SyncPlan(actions=tuple(actions), new_managed=new_managed, warnings=tuple(warnings))


# ---------------------------------------------------------------------------
# Imperative shell: CoW copy, atomic swap, locking, atomic JSON writes
# ---------------------------------------------------------------------------


def _copy_tree_cow(src: Path, dst: Path) -> None:
    """Copy directory using CoW reflink/APFS clone when available, else shutil.copytree."""
    system = platform.system()
    if system == "Darwin":
        res = subprocess.run(
            ["/bin/cp", "-cR", str(src), str(dst)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if res.returncode == 0:
            return
        if dst.exists():
            shutil.rmtree(dst)
    elif system == "Linux":
        cp_bin = shutil.which("cp")
        if cp_bin:
            res = subprocess.run(
                [cp_bin, "--reflink=auto", "-rP", str(src), str(dst)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if res.returncode == 0:
                return
            if dst.exists():
                shutil.rmtree(dst)
    shutil.copytree(src, dst, symlinks=True)


def _ensure_owner_writable(root: Path) -> None:
    """Ensure copied files/dirs are owner-writable so future GC can always rmtree them."""
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        try:
            st = dp.lstat()
            if not (st.st_mode & 0o200):
                os.chmod(dp, st.st_mode | 0o700)
        except OSError:
            pass
        for fname in filenames:
            fp = dp / fname
            if fp.is_symlink():
                continue
            try:
                st = fp.lstat()
                if not (st.st_mode & 0o200):
                    os.chmod(fp, st.st_mode | 0o200)
            except OSError:
                pass


def materialize_atomic(src: Path, dst: Path) -> None:
    """Copy src into a sibling temp directory and atomically rename into dst."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        return
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".tmp-{dst.name}-", dir=dst.parent))
    staged = tmp_dir / "payload"
    try:
        _copy_tree_cow(src, staged)
        _ensure_owner_writable(staged)
        try:
            os.replace(staged, dst)
        except OSError:
            if not dst.exists():
                raise
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


def atomic_symlink_swap(link_path: Path, target_value: str) -> None:
    """Create a sibling temp symlink and atomically replace link_path via rename(2)."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".tmp-{link_path.name}-{os.getpid()}-{os.urandom(4).hex()}"
    tmp_link = link_path.parent / tmp_name
    try:
        os.symlink(target_value, tmp_link)
        os.replace(tmp_link, link_path)
    except Exception:
        if tmp_link.is_symlink() or tmp_link.exists():
            tmp_link.unlink(missing_ok=True)
        raise


def write_text_atomic(file_path: Path, payload: str) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".tmp-{file_path.name}-", dir=file_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, file_path)
    except Exception:
        Path(tmp_path).unlink(missing_ok=True)
        raise


def execute_plan(plan: SyncPlan) -> None:
    for action in plan.actions:
        if action.kind == "skip":
            continue
        if action.kind == "materialize":
            assert action.source is not None
            materialize_atomic(action.source, action.target)
        elif action.kind == "atomic_symlink":
            assert action.link_value is not None
            atomic_symlink_swap(action.target, action.link_value)
        elif action.kind == "write_skills_json":
            assert action.json_payload is not None
            write_text_atomic(action.target, action.json_payload)
        elif action.kind == "remove_link":
            if action.target.is_symlink():
                action.target.unlink(missing_ok=True)
        elif action.kind == "remove_tree":
            if action.target.is_dir() and not action.target.is_symlink():
                shutil.rmtree(action.target)


# ---------------------------------------------------------------------------
# Verification / doctor mode (--check)
# ---------------------------------------------------------------------------


def scan_portability(skill_dir: Path) -> list[str]:
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        return []
    try:
        text = skill_md.read_text(encoding="utf-8")
    except OSError:
        return []
    hits: list[str] = []
    for pat in PORTABILITY_PATTERNS:
        for match in pat.findall(text):
            if match not in hits:
                hits.append(match)
    return hits


def run_check(paths: SyncPaths, exclude_plugins: frozenset[str]) -> tuple[list[DiagnosticIssue], str]:
    issues: list[DiagnosticIssue] = []
    disabled = parse_disabled_plugins(paths.claude_settings)
    plugin_sources = parse_installed_plugins(paths.installed_plugins, disabled, exclude_plugins)
    plugin_names = {s.skill_name for s in plugin_sources}
    manifest = parse_manifest(paths.manifest_file)
    skills_json_data = parse_skills_json(paths.gemini_skills_json)

    agents_entries = scan_dir_entries(paths.agents_skills)
    gemini_entries = scan_dir_entries(paths.gemini_skills)
    claude_entries = scan_dir_entries(paths.claude_skills)

    # 1. Antigravity skills.json must register ~/.agents/skills
    skills_json_ok = _skills_json_has_agents_entry(skills_json_data, paths)
    if not skills_json_ok:
        issues.append(
            DiagnosticIssue(
                "error",
                "missing_skills_json",
                "~/.gemini/config/skills.json",
                'Missing {"path": "~/.agents/skills"} entry; run sync-plugin-skills',
            )
        )

    # 2. Canonicalization invariant on ~/.agents/skills: zero ~/.claude/ realpath leaks
    for name, entry in sorted(agents_entries.items()):
        if entry.is_symlink and not entry.exists:
            issues.append(
                DiagnosticIssue("error", "dangling", f"~/.agents/skills/{name}", f"Dangling symlink -> {entry.link_target}")
            )
        elif is_under_dir(entry.resolved, paths.claude_dir):
            issues.append(
                DiagnosticIssue(
                    "error",
                    "claude_boundary",
                    f"~/.agents/skills/{name}",
                    f"Resolves inside ~/.claude ({entry.resolved}); Antigravity read_file will block it",
                )
            )

    # 3. Symlinks inside ~/.gemini/config/skills/ escaping ~/.gemini/config/skills/ are blocked by agy read_file
    for name, entry in sorted(gemini_entries.items()):
        if entry.is_symlink and not entry.exists:
            issues.append(
                DiagnosticIssue("error", "dangling", f"~/.gemini/config/skills/{name}", f"Dangling symlink -> {entry.link_target}")
            )
        elif entry.is_symlink and not is_under_dir(entry.resolved, paths.gemini_skills):
            issues.append(
                DiagnosticIssue(
                    "error",
                    "agy_symlink_escape",
                    f"~/.gemini/config/skills/{name}",
                    f"Symlink resolves outside ~/.gemini/config/skills ({entry.resolved}); agy read_file blocks it (use skills.json instead)",
                )
            )

    # 4. No double-loading: enabled plugin skills must not also exist in ~/.claude/skills
    for name, entry in sorted(claude_entries.items()):
        if entry.is_symlink and not entry.exists:
            issues.append(
                DiagnosticIssue("error", "dangling", f"~/.claude/skills/{name}", f"Dangling symlink -> {entry.link_target}")
            )
        if name in plugin_names:
            issues.append(
                DiagnosticIssue(
                    "error",
                    "duplicate_claude_skill",
                    f"~/.claude/skills/{name}",
                    "Skill is already provided by an enabled Claude plugin (will double-load in Claude Code)",
                )
            )

    # 5. Staleness: enabled plugins missing or stale in ~/.agents/skills
    for src in plugin_sources:
        entry = agents_entries.get(src.skill_name)
        if entry is None:
            issues.append(
                DiagnosticIssue(
                    "error",
                    "missing_plugin_skill",
                    f"~/.agents/skills/{src.skill_name}",
                    f"Enabled plugin {src.plugin_key} not synced yet; run sync-plugin-skills",
                )
            )
        elif not is_nix_managed(entry):
            managed = manifest.managed.get(src.skill_name)
            if managed is None or managed.tree_hash != src.tree_hash:
                issues.append(
                    DiagnosticIssue(
                        "warning",
                        "stale_materialization",
                        f"~/.agents/skills/{src.skill_name}",
                        f"Hash drift vs {src.plugin_key}; run sync-plugin-skills",
                    )
                )

    # 6. Portability warnings on materialized plugin skills
    for name, entry in sorted(agents_entries.items()):
        if name in manifest.managed and entry.resolved is not None and entry.resolved.is_dir():
            hits = scan_portability(entry.resolved)
            if hits:
                issues.append(
                    DiagnosticIssue(
                        "warning",
                        "portability",
                        f"~/.agents/skills/{name}/SKILL.md",
                        f"Non-portable path references found: {', '.join(hits)}",
                    )
                )

    # Format concise status table
    lines = [
        f"Skills inventory (~/.agents/skills: {len(agents_entries)}, skills.json: {'ok' if skills_json_ok else 'MISSING'}, "
        f"~/.gemini/config/skills entries: {len(gemini_entries)}, plugins: {len(plugin_sources)})",
        f"{'SKILL':<28} {'OWNER':<22} {'AGY':<10} {'REALPATH'}",
    ]
    for name, a_entry in sorted(agents_entries.items()):
        if is_nix_managed(a_entry):
            owner = "nix-store"
        elif name in manifest.managed:
            owner = f"plugin:{manifest.managed[name].plugin_key.split('@', 1)[0]}"
        elif is_under_dir(a_entry.resolved, paths.claude_dir):
            owner = "LEAK:~/.claude"
        else:
            owner = "local/unmanaged"

        g_entry = gemini_entries.get(name)
        if is_under_dir(a_entry.resolved, paths.claude_dir):
            agy_status = "BLOCKED"
        elif g_entry is not None and g_entry.is_symlink and not is_under_dir(g_entry.resolved, paths.gemini_skills):
            agy_status = "SHADOWED"
        elif skills_json_ok and a_entry.has_skill_md:
            agy_status = "skills.json"
        else:
            agy_status = "MISSING"

        rp = str(a_entry.resolved) if a_entry.resolved else "(missing)"
        lines.append(f"{name:<28} {owner:<22} {agy_status:<10} {rp}")

    if issues:
        lines.append("")
        lines.append("Diagnostics:")
        for issue in issues:
            lines.append(f"  [{issue.severity.upper()}] {issue.category} {issue.path}: {issue.message}")
    else:
        lines.append("")
        lines.append("All invariants passed (0 errors, 0 warnings).")

    return issues, "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def run_sync(
    paths: SyncPaths,
    *,
    dry_run: bool = False,
    force: bool = False,
    quiet: bool = False,
    verbose: bool = False,
    sync_claude_skills: bool = False,
    exclude_plugins: frozenset[str] = frozenset(),
) -> int:
    paths.agents_dir.mkdir(parents=True, exist_ok=True)

    # Fast-path early cutoff before acquiring write lock or hashing trees
    if not dry_run and not force and not verbose:
        try:
            existing_manifest = parse_manifest(paths.manifest_file)
            fast_fp = compute_fast_fingerprint(paths, exclude_plugins, sync_claude_skills)
            if existing_manifest.input_fingerprint and existing_manifest.input_fingerprint == fast_fp:
                return 0
        except ParseError:
            pass

    lock_fd = os.open(paths.lock_file, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        disabled = parse_disabled_plugins(paths.claude_settings)
        plugin_sources = parse_installed_plugins(paths.installed_plugins, disabled, exclude_plugins)
        manifest = parse_manifest(paths.manifest_file)
        skills_json_data = parse_skills_json(paths.gemini_skills_json)
        skills_json_is_nix = _is_nix_store_file(paths.gemini_skills_json)

        agents_entries = scan_dir_entries(paths.agents_skills)
        gemini_entries = scan_dir_entries(paths.gemini_skills)
        claude_entries = scan_dir_entries(paths.claude_skills) if sync_claude_skills else {}
        existing_store_dirs = (
            frozenset(
                p.name
                for p in paths.materialized_dir.iterdir()
                if p.is_dir() and not p.name.startswith(".")
            )
            if paths.materialized_dir.is_dir()
            else frozenset()
        )

        plan = build_plan(
            paths=paths,
            plugin_sources=plugin_sources,
            manifest=manifest,
            agents_entries=agents_entries,
            gemini_entries=gemini_entries,
            claude_entries=claude_entries,
            existing_store_dirs=existing_store_dirs,
            gemini_skills_json_data=skills_json_data,
            gemini_skills_json_is_nix=skills_json_is_nix,
            sync_claude_skills=sync_claude_skills,
        )

        if not dry_run:
            paths.agents_skills.mkdir(parents=True, exist_ok=True)
            paths.gemini_config_dir.mkdir(parents=True, exist_ok=True)
            execute_plan(plan)
            new_fp = compute_fast_fingerprint(paths, exclude_plugins, sync_claude_skills)
            write_text_atomic(
                paths.manifest_file,
                json.dumps(
                    SyncManifest(
                        version=MANIFEST_VERSION,
                        input_fingerprint=new_fp,
                        managed=plan.new_managed,
                    ).to_dict(),
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
            )

        mutating = plan.mutating_actions
        if not quiet or dry_run or verbose or plan.warnings:
            mode = "DRY RUN" if dry_run else "SYNCED"
            print(
                f"[{mode}] plugins={len(plugin_sources)} changes={len(mutating)} "
                f"managed={len(plan.new_managed)}"
            )
            if verbose or dry_run:
                for a in mutating:
                    detail = a.link_value or (str(a.source) if a.source else "")
                    print(f"  {a.kind:<17} {a.target} {('-> ' + detail) if detail else ''} [{a.reason}]")
            for w in plan.warnings:
                print(f"  [WARN] {w}", file=sys.stderr)
            if verbose:
                for name, entry in sorted(plan.new_managed.items()):
                    hits = scan_portability(paths.materialized_dir / entry.store_name)
                    if hits:
                        print(f"  [PORTABILITY] {name}: {', '.join(hits)}", file=sys.stderr)

        return 0
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Materialize Claude plugin skills into ~/.agents/skills and register via ~/.gemini/config/skills.json."
    )
    parser.add_argument("--dry-run", action="store_true", help="Show planned changes without writing to disk.")
    parser.add_argument("--check", action="store_true", help="Read-only doctor check of all invariants.")
    parser.add_argument("--force", action="store_true", help="Bypass fast-path fingerprint cutoff.")
    parser.add_argument("--quiet", action="store_true", help="Suppress output when nothing changed.")
    parser.add_argument("--verbose", action="store_true", help="Print every planned action and portability checks.")
    parser.add_argument(
        "--sync-claude-skills",
        action="store_true",
        help="Also symlink non-plugin skills from ~/.agents/skills into ~/.claude/skills.",
    )
    parser.add_argument("--exclude-plugin", action="append", default=[], help="Plugin name or key to skip.")
    parser.add_argument("--home", type=Path, default=Path.home(), help="Override home directory (for testing).")
    args = parser.parse_args(argv)

    paths = SyncPaths.from_home(args.home)
    exclude = frozenset(args.exclude_plugin)

    try:
        if args.check:
            issues, report = run_check(paths, exclude)
            print(report)
            has_errors = any(i.severity == "error" for i in issues)
            return 1 if has_errors else 0
        return run_sync(
            paths,
            dry_run=args.dry_run,
            force=args.force,
            quiet=args.quiet,
            verbose=args.verbose,
            sync_claude_skills=args.sync_claude_skills,
            exclude_plugins=exclude,
        )
    except ParseError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
