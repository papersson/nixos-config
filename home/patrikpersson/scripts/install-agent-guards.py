"""Install hardline-guard (PreToolUse) and skill-telemetry (PostToolUse) hooks for Codex and Antigravity.

Idempotent and preserves all existing hooks (including goal-bookmark and continuity hooks).
Claude Code hooks are declared directly in home/patrikpersson/claude.nix.
"""
from __future__ import annotations

import json
from pathlib import Path
import shlex
import sys
import tempfile

HOME = Path.home()
PYTHON = sys.argv[1] if __name__ == "__main__" and len(sys.argv) == 2 else sys.executable
GUARD_CMD = shlex.join([PYTHON, "-IB", str(HOME / ".agents/hardline-guard.py"), "hook"])
TELEMETRY_CMD = shlex.join([PYTHON, "-IB", str(HOME / ".agents/skill-telemetry.py"), "hook"])


def cmd_entry(base: str, app: str) -> dict:
    return {"type": "command", "command": base + " " + app, "timeout": 3}


def update(file: Path, change) -> None:
    if file.is_symlink():
        raise ValueError(f"Refusing to overwrite a link at {file}")
    before = file.read_bytes() if file.exists() else None
    data = json.loads(before) if before else {}
    change(data)
    if before and data == json.loads(before):
        return
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=file.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(data, out, indent=2, ensure_ascii=False)
            out.write("\n")
            out.close()
            if (file.read_bytes() if file.exists() else None) != before:
                raise ValueError(f"Concurrent edit at {file}")
            tmp.replace(file)
        finally:
            tmp.unlink(missing_ok=True)


def _upsert_codex_hook(entries: list, marker: str, desired: dict) -> None:
    if desired in entries:
        return
    entries[:] = [e for e in entries if marker not in json.dumps(e)]
    entries.append(desired)


def codex(data: dict) -> None:
    hooks = data.setdefault("hooks", {})
    _upsert_codex_hook(hooks.setdefault("PreToolUse", []), "hardline-guard.py", {"hooks": [cmd_entry(GUARD_CMD, "codex")]})
    _upsert_codex_hook(hooks.setdefault("PostToolUse", []), "skill-telemetry.py", {"hooks": [cmd_entry(TELEMETRY_CMD, "codex")]})


def plugin(profile: Path) -> None:
    target = profile / "config/plugins/agent-guards"
    hooks = {
        "PreToolUse": [{"matcher": "*", "hooks": [cmd_entry(GUARD_CMD, "agy")]}],
        "PostToolUse": [{"matcher": "*", "hooks": [cmd_entry(TELEMETRY_CMD, "agy")]}],
    }
    update(target / "hooks.json", lambda d: d.update({"agent-guards": hooks}))
    update(target / "plugin.json", lambda d: d.update(name="agent-guards"))


if __name__ == "__main__":
    update(HOME / ".codex/hooks.json", codex)
    plugin(HOME / ".gemini")
    for profile in (HOME / ".t3/userdata/providers/antigravity").glob("*"):
        if (profile / "config").is_dir():
            plugin(profile)
