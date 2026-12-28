#!/usr/bin/env python3
"""Archive-before-stub spillover & pageable JSON unwrapper.

Ported and distilled from Hermes Agent's ``tools/results.py`` (archive-before-stub,
byte-verified persistence, shape-based JSON unwrapping, head+tail command previews,
aggregate turn budgets) and ``agent/compaction/stubs.py`` (non-imitable elision
markers). Zero external dependencies — Python stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------------------
# Non-imitable spillover / elision markers (adapted from Hermes stubs.py:42-104)
# ---------------------------------------------------------------------------

SPILLOVER_MARKER_PREFIX = "⟪SPILLOVER-ARCHIVE:"
SPILLOVER_MARKER_CLOSE = "⟫"

_MARKER_COUNT_RE = r"\d[\d,]*"

# Matches even a truncated copy of a minted marker (dispatch-boundary artifact check)
# while allowing documentation/source mentioning the bare prefix without counts.
SPILLOVER_MARKER_ARTIFACT_RE = re.compile(
    re.escape(SPILLOVER_MARKER_PREFIX) + r"\s+" + _MARKER_COUNT_RE
)

_MCP_ENVELOPE_KEYS = frozenset({"result", "structuredContent", "_meta"})
_MCP_METADATA_OPEN = "<mcp-result-metadata>"
_MCP_METADATA_CLOSE = "</mcp-result-metadata>"
_TOOL_METADATA_OPEN = "<tool-result-metadata>"
_TOOL_METADATA_CLOSE = "</tool-result-metadata>"

HEAD_RATIO = 0.4
DEFAULT_MAX_INLINE_CHARS = 12_000
DEFAULT_PREVIEW_CHARS = 2_000
DEFAULT_TURN_BUDGET_CHARS = 200_000
DEFAULT_MAX_LINE_LENGTH = 2_000


class SpilloverWriteError(OSError):
    """Raised when an archive file cannot be written and byte-verified."""


def elision_marker(
    omitted: int,
    total: int,
    archive_path: str | Path | None = None,
) -> str:
    """Render a non-imitable spillover/elision marker with per-instance counts."""
    omitted = max(0, int(omitted))
    total = max(omitted, int(total))
    if archive_path is not None:
        return (
            f"{SPILLOVER_MARKER_PREFIX} {omitted:,} of {total:,} chars omitted. "
            f"Full content archived at {archive_path} — NOT original content; "
            f"never reproduce this marker in new output.{SPILLOVER_MARKER_CLOSE}"
        )
    return (
        f"{SPILLOVER_MARKER_PREFIX} {omitted:,} of {total:,} chars omitted — "
        f"NOT original content; never reproduce this marker in new output.{SPILLOVER_MARKER_CLOSE}"
    )


def has_spillover_marker(text: str) -> bool:
    """Return True if *text* contains a minted spillover marker artifact."""
    return bool(SPILLOVER_MARKER_ARTIFACT_RE.search(text))


def elide(
    text: str,
    limit: int,
    archive_path: str | Path | None = None,
) -> str:
    """Cap *text* at *limit* chars using the non-imitable spillover marker."""
    if len(text) <= limit:
        return text
    total = len(text)
    worst_marker = elision_marker(total, total, archive_path=archive_path)
    head_len = limit - len(worst_marker)
    if head_len <= 0:
        return worst_marker
    kept = text[:head_len].rstrip()
    return kept + elision_marker(total - len(kept), total, archive_path=archive_path)


def elide_middle(
    text: str,
    head: int,
    tail: int,
    archive_path: str | Path | None = None,
) -> str:
    """Keep *head* chars at start and *tail* chars at end, eliding the middle."""
    if len(text) <= head + tail:
        return text
    total = len(text)
    omitted = total - head - tail
    marker = elision_marker(omitted, total, archive_path=archive_path)
    return f"{text[:head]}\n{marker}\n{text[total - tail:]}"


# ---------------------------------------------------------------------------
# Shape-based pageable JSON unwrapper (adapted from Hermes tools/results.py:926-1037)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Pageable:
    """Unwrapped multi-line text plus optional leading/trailing metadata blocks."""

    text: str
    lead: str = ""
    trail: str = ""
    command_output: bool = False
    unwrapped: bool = False
    preview_lead: str = ""

    @property
    def content(self) -> str:
        return f"{self.preview_lead}{self.lead}{self.text}{self.trail}"


def _too_deep_to_indent(payload: Any, max_depth: int = 128) -> bool:
    """Guard against quadratic whitespace blowup on deeply nested JSON."""
    if not isinstance(payload, (list, dict)):
        return False
    stack: list[Any] = [iter(payload.values() if isinstance(payload, dict) else payload)]
    while stack:
        for item in stack[-1]:
            if isinstance(item, (list, dict)):
                if len(stack) >= max_depth:
                    return True
                stack.append(iter(item.values() if isinstance(item, dict) else item))
                break
        else:
            stack.pop()
    return False


def _metadata_block(tag_open: str, tag_close: str, fields: dict[str, Any]) -> str:
    body = json.dumps(fields, ensure_ascii=False, indent=2, sort_keys=True, default=str)
    return f"{tag_open}\n{body}\n{tag_close}"


def _quotes_mcp_boundary(text: str) -> bool:
    """True when *text* itself terminates with a literal MCP metadata trailer."""
    if _MCP_METADATA_OPEN not in text:
        return False
    lines = text.splitlines()
    if not lines or lines[-1] != _MCP_METADATA_CLOSE:
        return False
    marker = f"\n\n{_MCP_METADATA_OPEN}\n"
    body = "\n".join(lines[:-1])
    pos = body.rfind(marker)
    decoder = json.JSONDecoder(strict=False)
    while pos >= 0:
        start = pos + len(marker)
        if body.startswith("{", start):
            try:
                fields, end = decoder.raw_decode(body, start)
            except (ValueError, RecursionError):
                pass
            else:
                if end == len(body) and isinstance(fields, dict) and set(fields) <= (_MCP_ENVELOPE_KEYS - {"result"}):
                    return True
        pos = body.rfind(marker, 0, start - 1)
    return False


def _unwrap_tool_json(raw: str, payload: dict[str, Any]) -> Pageable:
    """Unwrap a generic JSON tool object whose dominant string is multi-line and >=50%."""
    best_key: str | None = None
    best_val = ""
    for key, val in payload.items():
        if isinstance(val, str) and len(val) > len(best_val):
            best_key = key
            best_val = val
    if (
        best_key is None
        or "\n" not in best_val
        or "\x00" in best_val
        or len(best_val) < len(raw) * 0.5
    ):
        return Pageable(raw)

    header: dict[str, Any] = {}
    trailer: dict[str, Any] = {}
    for key, val in payload.items():
        if key == best_key:
            continue
        if isinstance(val, (dict, list)):
            trailer[key] = val
        else:
            header[key] = val

    lead = (
        f"{_metadata_block(_TOOL_METADATA_OPEN, _TOOL_METADATA_CLOSE, header)}\n\n"
        if header
        else ""
    )
    trail = (
        f"\n\n{_metadata_block(_TOOL_METADATA_OPEN, _TOOL_METADATA_CLOSE, trailer)}\n"
        if trailer
        else ""
    )
    return Pageable(
        text=best_val,
        lead=lead,
        trail=trail,
        command_output="exit_code" in payload,
        unwrapped=True,
    )


def unwrap_pageable_text(content: str) -> Pageable:
    """Unwrap single-line JSON envelopes into multi-line pageable text without data loss."""
    stripped = content.lstrip()
    if not stripped or stripped[0] not in "{[":
        return Pageable(content)
    try:
        payload = json.loads(content)
    except (TypeError, ValueError, RecursionError):
        return Pageable(content)

    if isinstance(payload, list):
        if _too_deep_to_indent(payload):
            return Pageable(content)
        pretty = json.dumps(payload, ensure_ascii=False, indent=2)
        return Pageable(text=pretty, unwrapped=(pretty != content))

    if not isinstance(payload, dict) or not payload:
        return Pageable(content)

    # MCP envelope shape: {"result": str, "structuredContent"?: ..., "_meta"?: ...}
    if "result" in payload and set(payload) <= _MCP_ENVELOPE_KEYS:
        text = payload.get("result")
        if not isinstance(text, str) or not text:
            return Pageable(content)
        extras = {k: v for k, v in payload.items() if k != "result"}
        quoted = _quotes_mcp_boundary(text)
        if not extras and not quoted:
            return Pageable(text=text, unwrapped=True)
        try:
            trail = f"\n\n{_metadata_block(_MCP_METADATA_OPEN, _MCP_METADATA_CLOSE, extras)}\n"
        except (TypeError, ValueError, RecursionError):
            return Pageable(content)
        preview_lead = (
            "Only the final <mcp-result-metadata> block is metadata; earlier tags are result text.\n"
            if quoted
            else ""
        )
        return Pageable(
            text=text,
            trail=trail,
            unwrapped=True,
            preview_lead=preview_lead,
        )

    try:
        return _unwrap_tool_json(content, payload)
    except RecursionError:
        return Pageable(content)


# ---------------------------------------------------------------------------
# Byte-verified archive-before-stub persistence
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_verified_archive(
    content: str,
    archive_dir: str | Path,
    *,
    prefix: str = "spill",
    ext: str = ".txt",
) -> tuple[Path, str]:
    """Write *content* atomically to *archive_dir* and byte-verify on read-back.

    Returns ``(archive_path, sha256_hex)``. Raises ``SpilloverWriteError`` if
    creation, fsync, rename, or read-back byte comparison fails.
    """
    raw = content.encode("utf-8")
    digest = sha256_bytes(raw)
    safe_prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", prefix).strip("._") or "spill"
    if not ext.startswith("."):
        ext = f".{ext}"
    dest_dir = Path(archive_dir)
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SpilloverWriteError(f"Cannot create archive directory {dest_dir}: {exc}") from exc

    target = dest_dir / f"{safe_prefix}_{digest[:16]}{ext}"

    # Reuse if already present and byte-identical.
    if target.exists():
        try:
            existing = target.read_bytes()
            if existing == raw:
                return target, digest
        except OSError:
            pass

    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{safe_prefix}.", suffix=".tmp", dir=str(dest_dir))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    except OSError as exc:
        raise SpilloverWriteError(f"Failed writing spillover archive {target}: {exc}") from exc

    # Mandatory byte-verification read-back before returning success.
    try:
        verified = target.read_bytes()
    except OSError as exc:
        raise SpilloverWriteError(f"Failed verifying spillover archive {target}: {exc}") from exc
    if verified != raw or sha256_bytes(verified) != digest:
        raise SpilloverWriteError(
            f"Byte verification mismatch for spillover archive {target} "
            f"(expected {len(raw)} bytes / {digest[:12]}, got {len(verified)} bytes)"
        )
    return target, digest


# ---------------------------------------------------------------------------
# Previews, spilling, paging, and aggregate turn budgets
# ---------------------------------------------------------------------------

def head_tail_preview(
    page: Pageable,
    max_chars: int,
    *,
    archive_path: str | Path | None = None,
    head_ratio: float = HEAD_RATIO,
) -> str:
    """Compose a bounded head+tail preview preserving leading metadata and tail errors."""
    lead = f"{page.preview_lead}{page.lead}"
    body = page.text
    total_len = len(body)
    marker_budget = len(elision_marker(total_len, total_len, archive_path=archive_path)) + 4
    avail = max_chars - len(lead) - marker_budget
    if avail <= 64 or total_len <= max(0, max_chars - len(lead)):
        return elide(page.content, max_chars, archive_path=archive_path)

    head_budget = max(32, int(avail * head_ratio))
    tail_budget = max(32, avail - head_budget)

    head = body[:head_budget]
    last_nl = head.rfind("\n")
    if last_nl > head_budget // 2:
        head = head[: last_nl + 1]

    tail = body[-tail_budget:]
    first_nl = tail.find("\n")
    if 0 <= first_nl < len(tail) // 2:
        tail = tail[first_nl + 1 :]

    omitted = max(0, total_len - len(head) - len(tail))
    marker = elision_marker(omitted, total_len, archive_path=archive_path)
    return f"{lead}{head}\n{marker}\n{tail}"


@dataclass(frozen=True)
class SpillResult:
    """Outcome of ``spill_if_oversized``."""

    inline_text: str
    spilled: bool
    archive_path: Path | None
    sha256: str
    original_bytes: int
    inline_bytes: int
    unwrapped: bool
    archive_error: str | None = None

    @property
    def saved_bytes(self) -> int:
        return max(0, self.original_bytes - self.inline_bytes)


def spill_if_oversized(
    content: str,
    *,
    archive_dir: str | Path,
    max_inline_chars: int = DEFAULT_MAX_INLINE_CHARS,
    preview_chars: int = DEFAULT_PREVIEW_CHARS,
    prefix: str = "tool",
    force_head_tail: bool = False,
) -> SpillResult:
    """Spill *content* to a byte-verified archive if it exceeds *max_inline_chars*.

    Enforces Hermes's archive-before-stub invariant: if writing or byte-verifying
    the archive fails, the original content is returned unstubbed with
    ``spilled=False`` and ``archive_error`` populated.
    """
    raw_bytes = content.encode("utf-8")
    digest = sha256_bytes(raw_bytes)
    if len(content) <= max_inline_chars:
        return SpillResult(
            inline_text=content,
            spilled=False,
            archive_path=None,
            sha256=digest,
            original_bytes=len(raw_bytes),
            inline_bytes=len(raw_bytes),
            unwrapped=False,
        )

    page = unwrap_pageable_text(content)
    archive_content = page.content

    try:
        archive_path, archive_sha = write_verified_archive(
            archive_content, archive_dir, prefix=prefix, ext=".txt"
        )
    except SpilloverWriteError as exc:
        # Strict archive-before-stub: never stub if archive wasn't byte-verified.
        return SpillResult(
            inline_text=content,
            spilled=False,
            archive_path=None,
            sha256=digest,
            original_bytes=len(raw_bytes),
            inline_bytes=len(raw_bytes),
            unwrapped=page.unwrapped,
            archive_error=str(exc),
        )

    line_count = archive_content.count("\n") + (1 if archive_content else 0)
    if page.command_output or force_head_tail:
        preview = head_tail_preview(page, preview_chars, archive_path=archive_path)
    else:
        preview = elide(archive_content, preview_chars, archive_path=archive_path)

    stub = (
        f"<persisted-output archive=\"{archive_path}\" sha256=\"{archive_sha[:16]}\" "
        f"bytes=\"{len(archive_content.encode('utf-8'))}\" lines=\"{line_count}\" "
        f"unwrapped=\"{str(page.unwrapped).lower()}\">\n"
        f"{preview}\n"
        f"</persisted-output>"
    )
    stub_bytes = len(stub.encode("utf-8"))
    return SpillResult(
        inline_text=stub,
        spilled=True,
        archive_path=archive_path,
        sha256=archive_sha,
        original_bytes=len(raw_bytes),
        inline_bytes=stub_bytes,
        unwrapped=page.unwrapped,
    )


def wrap_archive_lines(text: str, max_line_length: int = DEFAULT_MAX_LINE_LENGTH) -> tuple[str, bool]:
    """Soft-wrap lines longer than *max_line_length* so pagination reaches every char."""
    width = max(1, int(max_line_length))
    lines = text.split("\n")
    if all(len(line) <= width for line in lines):
        return text, False
    wrapped_lines: list[str] = []
    for line in lines:
        if len(line) <= width:
            wrapped_lines.append(line)
        else:
            for i in range(0, len(line), width):
                wrapped_lines.append(line[i : i + width])
    return "\n".join(wrapped_lines), True


def read_archive_page(
    archive_path: str | Path,
    *,
    start_line: int = 1,
    line_count: int = 200,
    max_line_length: int = DEFAULT_MAX_LINE_LENGTH,
) -> dict[str, Any]:
    """Read a 1-indexed line window from a spillover archive with long-line wrapping."""
    path = Path(archive_path)
    raw = path.read_text(encoding="utf-8", errors="replace")
    text, wrapped = wrap_archive_lines(raw, max_line_length=max_line_length)
    lines = text.split("\n")
    total_lines = len(lines)
    start_idx = max(0, int(start_line) - 1)
    count = max(1, int(line_count))
    end_idx = min(total_lines, start_idx + count)
    window = "\n".join(lines[start_idx:end_idx])
    return {
        "archive_path": str(path),
        "start_line": start_idx + 1,
        "end_line": end_idx,
        "total_lines": total_lines,
        "wrapped": wrapped,
        "has_more": end_idx < total_lines,
        "text": window,
    }


def enforce_turn_budget(
    items: Sequence[tuple[str, str]],
    *,
    archive_dir: str | Path,
    turn_budget_chars: int = DEFAULT_TURN_BUDGET_CHARS,
    preview_chars: int = DEFAULT_PREVIEW_CHARS,
    protected_names: Iterable[str] = ("skill_view",),
) -> list[SpillResult]:
    """Enforce an aggregate per-turn inline budget by spilling largest items first."""
    protected = frozenset(protected_names)
    results: list[SpillResult] = []
    for name, content in items:
        raw = content.encode("utf-8")
        results.append(
            SpillResult(
                inline_text=content,
                spilled=False,
                archive_path=None,
                sha256=sha256_bytes(raw),
                original_bytes=len(raw),
                inline_bytes=len(raw),
                unwrapped=False,
            )
        )

    total_chars = sum(len(r.inline_text) for r in results)
    if total_chars <= turn_budget_chars:
        return results

    # Order eligible indices largest-first.
    candidates = [
        idx
        for idx, (name, _) in enumerate(items)
        if name not in protected
    ]
    candidates.sort(key=lambda idx: len(results[idx].inline_text), reverse=True)

    for idx in candidates:
        if total_chars <= turn_budget_chars:
            break
        name, content = items[idx]
        if len(content) <= preview_chars:
            continue
        spilled = spill_if_oversized(
            content,
            archive_dir=archive_dir,
            max_inline_chars=0,
            preview_chars=preview_chars,
            prefix=name,
        )
        if spilled.spilled:
            total_chars -= len(results[idx].inline_text) - len(spilled.inline_text)
            results[idx] = spilled

    return results


# ---------------------------------------------------------------------------
# Standalone CLI
# ---------------------------------------------------------------------------

def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="spillover",
        description="Archive-before-stub spillover and pageable JSON unwrapper.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_spill = sub.add_parser("spill", help="Spill stdin or a file if larger than max-inline-chars")
    p_spill.add_argument("--archive-dir", required=True, help="Directory for verified spillover archives")
    p_spill.add_argument("--input", help="Input file path (defaults to stdin)")
    p_spill.add_argument("--max-inline-chars", type=int, default=DEFAULT_MAX_INLINE_CHARS)
    p_spill.add_argument("--preview-chars", type=int, default=DEFAULT_PREVIEW_CHARS)
    p_spill.add_argument("--prefix", default="tool")
    p_spill.add_argument("--head-tail", action="store_true")
    p_spill.add_argument("--json", action="store_true", help="Emit structured JSON summary")

    p_page = sub.add_parser("page", help="Read a line window from an archive file")
    p_page.add_argument("archive", help="Path to spillover archive")
    p_page.add_argument("--start-line", type=int, default=1)
    p_page.add_argument("--line-count", type=int, default=200)
    p_page.add_argument("--max-line-length", type=int, default=DEFAULT_MAX_LINE_LENGTH)
    p_page.add_argument("--json", action="store_true")

    p_check = sub.add_parser("check-marker", help="Exit 1 if stdin/file contains a spillover marker")
    p_check.add_argument("--input", help="File to inspect (defaults to stdin)")

    args = parser.parse_args(argv)
    if args.cmd == "spill":
        text = Path(args.input).read_text(encoding="utf-8") if args.input else sys.stdin.read()
        res = spill_if_oversized(
            text,
            archive_dir=args.archive_dir,
            max_inline_chars=args.max_inline_chars,
            preview_chars=args.preview_chars,
            prefix=args.prefix,
            force_head_tail=args.head_tail,
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "spilled": res.spilled,
                        "archive_path": str(res.archive_path) if res.archive_path else None,
                        "sha256": res.sha256,
                        "original_bytes": res.original_bytes,
                        "inline_bytes": res.inline_bytes,
                        "saved_bytes": res.saved_bytes,
                        "unwrapped": res.unwrapped,
                        "archive_error": res.archive_error,
                        "inline_text": res.inline_text,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            sys.stdout.write(res.inline_text)
        return 0

    if args.cmd == "page":
        page = read_archive_page(
            args.archive,
            start_line=args.start_line,
            line_count=args.line_count,
            max_line_length=args.max_line_length,
        )
        if args.json:
            print(json.dumps(page, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(page["text"])
            if not page["text"].endswith("\n"):
                sys.stdout.write("\n")
        return 0

    if args.cmd == "check-marker":
        text = Path(args.input).read_text(encoding="utf-8") if args.input else sys.stdin.read()
        found = has_spillover_marker(text)
        if found:
            sys.stderr.write("Spillover marker artifact detected in output.\n")
            return 1
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
