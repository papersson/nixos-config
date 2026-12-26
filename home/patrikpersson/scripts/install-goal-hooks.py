"""Install bookmark adapters in mutable provider profiles without replacing other hooks.

Run with a stable absolute Python path. Codex trust is a separate, one-time step.
Claude settings are managed in the flake or Mac dotfiles.
"""
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile

HOME = Path.home()
PYTHON = sys.argv[1] if __name__ == "__main__" and len(sys.argv) == 2 else sys.executable
COMMAND = shlex.join([PYTHON, "-IB", str(HOME / ".agents/goal-bookmark.py"), "hook"])
EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop")


def command(app):
    return {"type": "command", "command": COMMAND + " " + app, "timeout": 3}


def update(file, change):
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


def codex(data):
    for name in EVENTS:
        entries = data.setdefault("hooks", {}).setdefault(name, [])
        entry = {"hooks": [command("codex")]}
        if entry not in entries:
            if "goal-bookmark.py" in json.dumps(entries):
                raise ValueError(f"Different bookmark hook already installed for {name}")
            entries.append(entry)


def plugin(profile):
    # A nonempty config/hooks.json turns off T3's Antigravity title generator.
    target = profile / "config/plugins/goal-bookmark"
    cmd = command("agy")
    hooks = {"SessionStart": [cmd], "PreInvocation": [cmd], "Stop": [cmd],
             "PostToolUse": [{"matcher": "*", "hooks": [cmd]}]}
    update(target / "hooks.json", lambda d: d.update({"goal-bookmark": hooks}))
    update(target / "plugin.json", lambda d: d.update(name="goal-bookmark"))


if __name__ == "__main__":
    update(HOME / ".codex/hooks.json", codex)
    plugin(HOME / ".gemini")
    for profile in (HOME / ".t3/userdata/providers/antigravity").glob("*"):
        if (profile / "config").is_dir():
            plugin(profile)
