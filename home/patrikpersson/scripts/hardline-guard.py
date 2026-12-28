"""Cross-harness hardline PreToolUse safety floor (Claude Code, Codex, Antigravity).

Blocks a narrow set of irreversible, catastrophic operations (ZFS pool/dataset
destruction, wiping /, $HOME, or /tank/archive, raw block-device dd, rclone
purge, offsite backup credential reads, force-pushing main/master, curl|sh)
even when running in bypassPermissions / full-access mode.

Zero friction on ordinary autonomous work (nixos-rebuild, git, scratch cleanup,
zfs list/snapshot, zpool status, tests). Runs in <25ms with stdlib only.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys


# ── Sensitive Path Rules (file read/write/delete tools & shell) ───────

FORBIDDEN_READ_PATHS = (
    "/var/lib/homelab-drive/drive.conf",
)

FORBIDDEN_DELETE_PATHS = frozenset({
    "/",
    "/*",
    "/home",
    "/home/*",
    "/home/patrikpersson",
    "/home/patrikpersson/*",
    "~",
    "~/*",
    "$HOME",
    "${HOME}",
    "$HOME/*",
    "${HOME}/*",
    "/etc",
    "/etc/*",
    "/tank",
    "/tank/*",
    "/tank/archive",
    "/tank/archive/*",
    "/var/lib/hass",
    "/var/lib/hass/*",
    "/var/lib/sops-nix",
    "/var/lib/sops-nix/*",
})

# ── Shell Command Hardline Rules ──────────────────────────────────────

_SHELL_RULES = (
    (
        "zfs_destroy",
        re.compile(r"(?<![A-Za-z0-9_.-])(?:zfs\s+destroy|zpool\s+(?:destroy|labelclear|initialize|reguid))\b"),
        "Destructive ZFS operation (`zfs destroy` / `zpool destroy`) requires explicit human execution.",
    ),
    (
        "disk_wipe",
        re.compile(r"(?<![A-Za-z0-9_.-])(?:wipefs|mkfs(?:\.[a-z0-9]+)?|mdadm\s+--zero-superblock|sgdisk\b[^\n;&|]*--zap)\b"),
        "Block-device wipe/format command is blocked by hardline safety floor.",
    ),
    (
        "disko_destroy",
        re.compile(r"(?<![A-Za-z0-9_.-])disko\b[^\n;&|]*--mode(?:=|\s+)\S*destroy"),
        "Destructive `disko --mode ...destroy` is blocked by hardline safety floor.",
    ),
    (
        "raw_block_write",
        re.compile(
            r"(?:(?<![A-Za-z0-9_.-])dd\b[^\n;&|]*\bof=/dev/(?:sd|nvme|vd|hd|xvd|zvol|disk)\S*"
            r"|>\s*/dev/(?:sd|nvme|vd|hd|xvd|zvol|disk)\S*)"
        ),
        "Writing directly to a raw block device (`/dev/...`) is blocked by hardline safety floor.",
    ),
    (
        "rclone_purge",
        re.compile(r"(?<![A-Za-z0-9_.-])rclone\s+(?:purge|delete)\b"),
        "Destructive `rclone purge/delete` against offsite backups requires explicit human execution.",
    ),
    (
        "offsite_backup_cred",
        re.compile(r"/var/lib/homelab-drive/drive\.conf\b"),
        "Direct access to offsite backup credential `/var/lib/homelab-drive/drive.conf` is blocked.",
    ),
    (
        "sops_age_key_destroy",
        re.compile(r"(?:\brm\b|\bshred\b|\btruncate\b|>\s*)[^\n;&|]*(?:/\.config/sops/age/keys\.txt|/var/lib/sops-nix)"),
        "Deleting or overwriting sops/age master key files is blocked by hardline safety floor.",
    ),
    (
        "force_push_main",
        re.compile(
            r"(?<![A-Za-z0-9_.-])git\b[^\n;&|]*\bpush\b[^\n;&|]*(?:--force(?:-with-lease)?|-f)\b[^\n;&|]*\b(?:main|master)\b"
            r"|(?<![A-Za-z0-9_.-])git\b[^\n;&|]*\bpush\b[^\n;&|]*\b(?:main|master)\b[^\n;&|]*(?:--force(?:-with-lease)?|-f)\b"
        ),
        "Force-pushing `main`/`master` is blocked by hardline safety floor.",
    ),
    (
        "curl_pipe_shell",
        re.compile(r"(?<![A-Za-z0-9_.-])(?:curl|wget)\b[^|;\n]*\|\s*(?:sudo\s+(?:-[A-Za-z]+\s+)*)?(?:ba|z|da|a)?sh\b"),
        "Piping remote `curl`/`wget` content directly into a shell is blocked by hardline safety floor.",
    ),
    (
        "bash_prompt_expansion_trap",
        re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*@P\}|\bPS4=[^\s;]*\$\("),
        "Obfuscated Bash prompt/PS4 command expansion is blocked by hardline safety floor.",
    ),
)

_RM_RECURSIVE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:(?:/[^\s]*/)?rm)\s+((?:-[A-Za-z0-9-]+(?:\s+|$))+)(.+?)(?:$|[;&|])"
)
_SHELL_WRAPPER_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:ba|z|da|a)?sh\s+(?:-[A-Za-z]*c[A-Za-z]*)\s+(['\"])(.+?)\1",
    re.DOTALL,
)


def _normalize_target(tok: str) -> str:
    t = tok.strip().strip("'\"")
    if not t:
        return ""
    while len(t) > 1 and t.endswith("/"):
        t = t[:-1]
    return t


def _check_rm_recursive(cmd: str) -> tuple[str, str] | None:
    for m in _RM_RECURSIVE_RE.finditer(cmd):
        flags = m.group(1)
        rest = m.group(2)
        is_recursive = ("--recursive" in flags) or bool(re.search(r"-[A-Za-z]*[rR]", flags))
        if not is_recursive:
            continue
        for raw_tok in rest.split():
            if raw_tok.startswith("-"):
                continue
            target = _normalize_target(raw_tok)
            if not target:
                continue
            expanded = target
            home = str(Path.home())
            if target == home or target == home + "/*":
                return ("root_or_archive_rm", f"Recursive `rm` targeting `{target}` is blocked by hardline safety floor.")
            if target in FORBIDDEN_DELETE_PATHS or expanded in FORBIDDEN_DELETE_PATHS:
                return ("root_or_archive_rm", f"Recursive `rm` targeting `{target}` is blocked by hardline safety floor.")
    return None


def _strip_comments_and_quotes_variants(cmd: str) -> list[str]:
    """Return candidate shell strings to inspect (raw + unwrapped `sh -c '...'` payloads)."""
    variants = [cmd]
    # Remove trivial backslash-escaped single-char obfuscation like `z\fs` or `r\m`
    de_escaped = re.sub(r"\\([A-Za-z])", r"\1", cmd)
    if de_escaped != cmd:
        variants.append(de_escaped)
    # Remove empty-quote splits like `z''fs` or `r""m`
    de_quoted = re.sub(r"(?:''|\"\")", "", de_escaped)
    if de_quoted != de_escaped:
        variants.append(de_quoted)
    for m in _SHELL_WRAPPER_RE.finditer(de_quoted):
        inner = m.group(2).strip()
        if inner:
            variants.append(inner)
    return variants


def evaluate_shell_command(cmd: str) -> tuple[str, str] | None:
    if not cmd or not cmd.strip():
        return None
    for variant in _strip_comments_and_quotes_variants(cmd):
        # Strip pure comment lines so prose/comments mentioning e.g. `zfs destroy` don't false-positive.
        active_lines = [ln for ln in variant.splitlines() if not ln.lstrip().startswith("#")]
        active = "\n".join(active_lines)
        if not active.strip():
            continue
        rm_hit = _check_rm_recursive(active)
        if rm_hit:
            return rm_hit
        for rule_id, pattern, reason in _SHELL_RULES:
            if pattern.search(active):
                return (rule_id, reason)
    return None


def evaluate_file_tool(tool_name: str, args: dict) -> tuple[str, str] | None:
    path_val = ""
    for key in ("file_path", "path", "Path", "TargetFile", "target_file"):
        v = args.get(key)
        if isinstance(v, str) and v.strip():
            path_val = v.strip()
            break
    if not path_val:
        return None
    try:
        resolved = str(Path(path_val).expanduser())
    except Exception:
        resolved = path_val
    for forbidden in FORBIDDEN_READ_PATHS:
        if resolved == forbidden or path_val == forbidden:
            return ("offsite_backup_cred", f"Direct access to `{forbidden}` is blocked by hardline safety floor.")
    if tool_name in ("Write", "Edit", "MultiEdit", "write_file", "edit_file", "replace_file_content"):
        if resolved.endswith("/.config/sops/age/keys.txt") or resolved.startswith("/var/lib/sops-nix/"):
            return ("sops_age_key_destroy", f"Modifying `{resolved}` is blocked by hardline safety floor.")
    return None


def extract_tool(app: str, event: dict) -> tuple[str, dict]:
    if app == "agy":
        tc = event.get("toolCall") or {}
        return str(tc.get("name") or ""), (tc.get("args") if isinstance(tc.get("args"), dict) else {})
    name = str(event.get("tool_name") or "")
    inp = event.get("tool_input")
    return name, (inp if isinstance(inp, dict) else {})


def evaluate_event(app: str, event: dict) -> tuple[str, str] | None:
    tool_name, args = extract_tool(app, event)
    if not tool_name:
        return None
    if tool_name in ("Bash", "run_command", "terminal", "shell", "exec_command"):
        cmd = str(args.get("command") or args.get("CommandLine") or args.get("cmd") or "")
        return evaluate_shell_command(cmd)
    return evaluate_file_tool(tool_name, args)


def format_deny(app: str, rule_id: str, reason: str) -> dict:
    msg = f"[hardline-guard:{rule_id}] {reason}"
    if app == "agy":
        return {"decision": "deny", "reason": msg}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": msg,
        }
    }


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "hook" and sys.argv[2] in ("claude", "codex", "agy"):
        app = sys.argv[2]
        try:
            raw = sys.stdin.buffer.read(2_000_000)
            event = json.loads(raw) if raw.strip() else {}
            hit = evaluate_event(app, event)
        except Exception:
            # Fail open on malformed hook input so ordinary work is never wedged.
            hit = None
        if hit:
            print(json.dumps(format_deny(app, hit[0], hit[1]), ensure_ascii=False))
        elif app == "agy":
            print("{}")
        sys.exit(0)

    if len(sys.argv) >= 2 and sys.argv[1] == "check":
        cmd = " ".join(sys.argv[2:]) if len(sys.argv) > 2 else sys.stdin.read()
        hit = evaluate_shell_command(cmd)
        if hit:
            print(json.dumps({"allowed": False, "rule": hit[0], "reason": hit[1]}))
            sys.exit(1)
        print(json.dumps({"allowed": True}))
        sys.exit(0)

    sys.exit("usage: hardline-guard.py hook <claude|codex|agy> | hardline-guard.py check <cmd>")


if __name__ == "__main__":
    main()
