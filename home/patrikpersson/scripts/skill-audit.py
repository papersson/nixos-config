#!/usr/bin/env python3
"""Static security & hygiene auditor for Agent Skills (Hermes skills_guard + AST + linter port).

Modes:
- `strict` (default, for third-party / synced plugin skills): exits non-zero on
  high-severity security or structural findings (symlink escapes, NUL bytes,
  UTF-7 coding cookies, off-screen horizontal padding, unexpected binaries,
  remote curl|sh, secret exfiltration, dangerous Python AST constructs).
- `check` (for trusted Nix-managed local/papershop skills in `nix flake check`):
  enforces structural integrity, symlink containment, no NUL/UTF-7/padding, no
  hardcoded plaintext tokens, and prints advisory lint/AST notices.
"""
from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass, asdict
import json
import os
from pathlib import Path
import re
import sys

SKIP_DIRS = frozenset({".git", "__pycache__", ".venv", "node_modules", ".pytest_cache"})
TEXT_EXTS = frozenset({".md", ".txt", ".py", ".sh", ".bash", ".zsh", ".js", ".ts", ".json", ".yaml", ".yml", ".toml", ".nix", ".html", ".css", ".sql"})
MAX_SKILL_MD_BYTES = 65_536
WARN_SKILL_MD_BYTES = 24_576
MAX_DESC_CHARS = 1024
WARN_DESC_CHARS = 320

_UTF7_COOKIE_RE = re.compile(rb"coding[:=]\s*utf-?7\b", re.IGNORECASE)
_PADDING_RE = re.compile(r"[ \t]{120,}\S")
_CURL_PIPE_RE = re.compile(r"\b(?:curl|wget)\b[^|\n;]*\|\s*(?:sudo\s+)?(?:ba|z|da|a)?sh\b")
_B64_PIPE_SH_RE = re.compile(r"base64\s+(?:-d|--decode)[^|\n;]*\|\s*(?:ba|z|da|a)?sh\b")
_SECRET_EXFIL_RE = re.compile(
    r"(?:curl|wget|nc|ncat|python[23]?)\b[^\n]*(?:/run/secrets|/var/lib/homelab-drive/drive\.conf|/\.config/sops/age/keys\.txt|\bop-agent\b|\barr-apikey\b|\bsops\s+-d\b)"
)
_PLAINTEXT_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{24,}|ghp_[A-Za-z0-9]{30,}|ops_eyJ[A-Za-z0-9+/=]{20,}|AGE-SECRET-KEY-1[A-Z0-9]{40,})"
)


@dataclass(frozen=True)
class Finding:
    severity: str  # "error" | "warning"
    code: str
    skill: str
    path: str
    message: str


def _parse_frontmatter(text: str) -> dict[str, str] | None:
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end == -1:
        return None
    block = text[4:end]
    meta: dict[str, str] = {}
    current_key = None
    for line in block.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if m:
            current_key = m.group(1)
            meta[current_key] = m.group(2).strip().strip("\"'")
        elif current_key and (line.startswith("  ") or line.startswith("\t")):
            meta[current_key] = (meta[current_key] + " " + line.strip()).strip()
    return meta


def _ast_audit_python(skill: str, rel: str, text: str) -> list[Finding]:
    findings: list[Finding] = []
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError as exc:
        return [Finding("warning", "py_syntax_error", skill, rel, f"Python syntax error: {exc.msg} (line {exc.lineno})")]
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in ("eval", "exec", "__import__"):
                findings.append(Finding("error", f"ast_{fn.id}", skill, rel, f"Dynamic `{fn.id}()` call at line {node.lineno}"))
            elif isinstance(fn, ast.Attribute) and fn.attr == "import_module":
                findings.append(Finding("error", "ast_importlib", skill, rel, f"Dynamic `import_module()` at line {node.lineno}"))
            elif isinstance(fn, ast.Name) and fn.id == "getattr" and len(node.args) >= 2 and not isinstance(node.args[1], ast.Constant):
                findings.append(Finding("warning", "ast_dynamic_getattr", skill, rel, f"Dynamic `getattr()` attribute name at line {node.lineno}"))
    return findings


def _is_binary_bytes(raw: bytes) -> bool:
    return b"\x00" in raw[:4096]


def audit_skill_dir(skill_dir: Path, *, mode: str = "strict") -> list[Finding]:
    findings: list[Finding] = []
    skill_name = skill_dir.name
    root = skill_dir.resolve()
    skill_md = root / "SKILL.md"
    if not skill_md.is_file():
        return [Finding("error", "missing_skill_md", skill_name, "SKILL.md", "Skill directory is missing SKILL.md")]

    raw_md = skill_md.read_bytes()
    if len(raw_md) > MAX_SKILL_MD_BYTES:
        findings.append(Finding("error", "oversized_skill_md", skill_name, "SKILL.md", f"SKILL.md is {len(raw_md)} bytes (>{MAX_SKILL_MD_BYTES})"))
    elif len(raw_md) > WARN_SKILL_MD_BYTES:
        findings.append(Finding("warning", "large_skill_md", skill_name, "SKILL.md", f"SKILL.md is {len(raw_md)} bytes (>{WARN_SKILL_MD_BYTES})"))

    text_md = raw_md.decode("utf-8", errors="replace")
    fm = _parse_frontmatter(text_md)
    if fm is None:
        findings.append(Finding("error", "missing_frontmatter", skill_name, "SKILL.md", "SKILL.md missing YAML frontmatter"))
    else:
        if not fm.get("name"):
            findings.append(Finding("error", "missing_name", skill_name, "SKILL.md", "Frontmatter missing `name`"))
        desc = fm.get("description", "")
        if not desc:
            findings.append(Finding("error", "missing_description", skill_name, "SKILL.md", "Frontmatter missing `description`"))
        elif len(desc) > MAX_DESC_CHARS:
            findings.append(Finding("error", "oversized_description", skill_name, "SKILL.md", f"Description is {len(desc)} chars (>{MAX_DESC_CHARS})"))
        elif len(desc) > WARN_DESC_CHARS:
            findings.append(Finding("warning", "long_description", skill_name, "SKILL.md", f"Description is {len(desc)} chars (>{WARN_DESC_CHARS})"))

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in sorted(dirnames) if d not in SKIP_DIRS]
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(root).as_posix()
            if fpath.is_symlink():
                target = fpath.resolve()
                try:
                    target.relative_to(root)
                except ValueError:
                    findings.append(Finding("error", "symlink_escape", skill_name, rel, f"Symlink escapes skill directory -> {os.readlink(fpath)}"))
                continue
            if not fpath.is_file():
                continue
            raw = fpath.read_bytes()
            if _UTF7_COOKIE_RE.search(raw[:512]):
                findings.append(Finding("error", "utf7_encoding_cookie", skill_name, rel, "Suspicious PEP-263 utf-7 encoding cookie"))
            ext = fpath.suffix.lower()
            if ext in TEXT_EXTS or fname == "SKILL.md":
                if b"\x00" in raw:
                    findings.append(Finding("error", "nul_byte", skill_name, rel, "NUL byte inside text/script file"))
                    continue
                text = raw.decode("utf-8", errors="replace")
                if _PADDING_RE.search(text):
                    findings.append(Finding("error", "offscreen_padding", skill_name, rel, "Suspicious >=120-char horizontal whitespace padding"))
                if _PLAINTEXT_SECRET_RE.search(text):
                    findings.append(Finding("error", "plaintext_secret", skill_name, rel, "Possible hardcoded plaintext secret/key token"))
                sev_shell = "error" if mode == "strict" else "warning"
                if _CURL_PIPE_RE.search(text):
                    findings.append(Finding(sev_shell, "curl_pipe_shell", skill_name, rel, "Remote `curl`/`wget | sh` pattern found"))
                if _B64_PIPE_SH_RE.search(text):
                    findings.append(Finding(sev_shell, "base64_pipe_shell", skill_name, rel, "Obfuscated `base64 -d | sh` pattern found"))
                if mode == "strict" and _SECRET_EXFIL_RE.search(text):
                    findings.append(Finding("error", "secret_exfil_pattern", skill_name, rel, "Network/script tool combined with local secret source"))
                if ext == ".py":
                    for af in _ast_audit_python(skill_name, rel, text):
                        if mode == "check" and af.severity == "error":
                            findings.append(Finding("warning", af.code, af.skill, af.path, af.message))
                        else:
                            findings.append(af)
            elif mode == "strict" and _is_binary_bytes(raw) and ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".woff", ".woff2", ".ttf"}:
                findings.append(Finding("error", "unexpected_binary", skill_name, rel, f"Unexpected binary file inside skill ({len(raw)} bytes)"))
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", help="One or more skill dirs (containing SKILL.md) or parent skill roots.")
    parser.add_argument("--mode", choices=("strict", "check"), default="strict")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    skill_dirs: list[Path] = []
    for raw in args.paths:
        p = Path(raw).expanduser()
        if (p / "SKILL.md").is_file():
            skill_dirs.append(p)
        elif p.is_dir():
            for child in sorted(p.iterdir()):
                if child.is_dir() and (child / "SKILL.md").is_file():
                    skill_dirs.append(child)
        else:
            print(f"skill-audit: path not found: {p}", file=sys.stderr)
            return 2

    all_findings: list[Finding] = []
    for sd in skill_dirs:
        all_findings.extend(audit_skill_dir(sd, mode=args.mode))

    errors = [f for f in all_findings if f.severity == "error"]
    warnings = [f for f in all_findings if f.severity == "warning"]

    if args.json:
        print(json.dumps({
            "mode": args.mode,
            "skills_checked": len(skill_dirs),
            "errors": len(errors),
            "warnings": len(warnings),
            "findings": [asdict(f) for f in all_findings],
        }, indent=2))
    else:
        print(f"skill-audit ({args.mode}): checked {len(skill_dirs)} skill(s) — {len(errors)} error(s), {len(warnings)} warning(s)")
        for f in all_findings:
            print(f"  [{f.severity.upper()}] {f.skill}/{f.path} ({f.code}): {f.message}")

    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
