#!/usr/bin/env python3
"""RLM-lite: externalized content-addressed context, schema-repaired frames,
atomic cache-discounted budgets, and partial-preserving parallel map-reduce.

Distilled from Autolith's RLM runtime (``src/inference/{frame,map,frame-set,tools,
resource}.lisp``, ``cl-llm-provider-api/src/inference-{budget,object,view}.lisp``)
combined with Hermes's archive-before-stub spillover (``spillover.py``).

Zero external dependencies — Python 3.11+ stdlib only.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

# Support both package import and direct script execution.
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import spillover  # noqa: E402

# ---------------------------------------------------------------------------
# Constants (mirroring Autolith src/inference/tools.lisp & inference-budget.lisp)
# ---------------------------------------------------------------------------

MAX_CONTEXT_BYTES = 64 * 1024 * 1024  # 64 MiB root external context cap
MAX_VIEW_BYTES = 4 * 1024 * 1024      # 4 MiB prompt view cap
INLINE_VALUE_LIMIT = 12_000           # Auto-externalize frame returns > 12k chars
INLINE_PREVIEW_CHARS = 2_000          # Bounded preview for auto-externalized values
PARTIAL_ITEM_LIMIT = 8                # Up to 8 recent outputs kept on :incomplete
PARTIAL_TEXT_LIMIT = 2_000            # Max chars per partial evidence snippet
OUTPUT_RESERVE_MAX = 16_000           # Largest output tranche reserved per call
OUTPUT_RESERVE_SHARE = 4              # ceil(remaining / 4)
OUTPUT_RESERVE_MIN = 16
MAX_SLICE_CHARS = 40_000
MAX_SLICE_LINES = 1_000
CONTEXT_HANDLE_RE = re.compile(r"^context:([0-9a-f]{64})$")


class RlmError(Exception):
    """Base error for RLM-lite operations."""


class ContextIntegrityError(RlmError):
    """Raised when a content-addressed context object fails SHA-256 verification."""


class ContractValidationError(RlmError):
    """Raised when a response fails JSON parsing or JSON-Schema validation."""


class BudgetExhausted(RlmError):
    """Raised when an inference subtree exhausts calls, tokens, or depth."""

    def __init__(self, dimension: str, task: str | None = None) -> None:
        self.dimension = dimension
        self.task = task
        suffix = f" for task {task!r}" if task else ""
        super().__init__(f"Inference {dimension} budget exhausted{suffix}.")


# ---------------------------------------------------------------------------
# Content-Addressed External Object Store (context:<sha256>)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ContextHandle:
    handle: str
    sha256: str
    origin: str
    byte_length: int
    char_length: int
    line_count: int
    path: Path


@dataclass(frozen=True)
class ViewSpec:
    label: str
    text: str | None = None
    handle: str | None = None
    origin: str = "inline"
    start_line: int | None = None
    line_count: int | None = None


class ContextStore:
    """Content-addressed ``context:<sha256>`` store with read-time SHA-256 verification."""

    def __init__(self, root_dir: str | Path) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.objects_dir = self.root_dir / "objects"
        self.traces_dir = self.root_dir / "traces"
        self.spillover_dir = self.root_dir / "spillover"
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        self.spillover_dir.mkdir(parents=True, exist_ok=True)

    def _object_path(self, digest: str) -> Path:
        path = (self.objects_dir / f"{digest}.txt").resolve()
        if path.parent != self.objects_dir:
            raise ContextIntegrityError(f"Path escape rejected for digest {digest!r}")
        return path

    def _meta_path(self, digest: str) -> Path:
        return (self.objects_dir / f"{digest}.meta.json").resolve()

    @staticmethod
    def parse_handle(handle: str) -> str:
        m = CONTEXT_HANDLE_RE.match(handle.strip())
        if not m:
            raise ContextIntegrityError(f"Invalid context handle syntax: {handle!r}")
        return m.group(1)

    def intern_text(self, text: str, *, origin: str = "inline", max_bytes: int = MAX_CONTEXT_BYTES) -> ContextHandle:
        raw = text.encode("utf-8")
        if len(raw) > max_bytes:
            raise RlmError(f"Context exceeds cap ({len(raw):,} > {max_bytes:,} bytes)")
        digest = hashlib.sha256(raw).hexdigest()
        obj_path = self._object_path(digest)
        meta_path = self._meta_path(digest)

        # Write atomically if missing OR if existing file was corrupted on disk (self-repair).
        needs_write = True
        if obj_path.exists():
            try:
                existing = obj_path.read_bytes()
                if hashlib.sha256(existing).hexdigest() == digest and existing == raw:
                    needs_write = False
            except OSError:
                needs_write = True

        if needs_write:
            tmp_path: Path | None = None
            fd, tmp_name = tempfile.mkstemp(prefix=".ctx.", suffix=".tmp", dir=str(self.objects_dir))
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_path, obj_path)
                tmp_path = None
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

        line_count = text.count("\n") + (1 if text else 0)
        meta = {
            "handle": f"context:{digest}",
            "sha256": digest,
            "origin": origin,
            "byte_length": len(raw),
            "char_length": len(text),
            "line_count": line_count,
            "excerpt": text[:100].replace("\n", " "),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        tmp_meta_fd, tmp_meta_name = tempfile.mkstemp(prefix=".meta.", suffix=".tmp", dir=str(self.objects_dir))
        tmp_meta = Path(tmp_meta_name)
        try:
            with os.fdopen(tmp_meta_fd, "w", encoding="utf-8") as fh:
                json.dump(meta, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_meta, meta_path)
            tmp_meta = None
        finally:
            if tmp_meta is not None and tmp_meta.exists():
                try:
                    tmp_meta.unlink()
                except OSError:
                    pass

        return ContextHandle(
            handle=f"context:{digest}",
            sha256=digest,
            origin=origin,
            byte_length=len(raw),
            char_length=len(text),
            line_count=line_count,
            path=obj_path,
        )

    def intern_file(self, file_path: str | Path, *, max_bytes: int = MAX_CONTEXT_BYTES) -> ContextHandle:
        path = Path(file_path).resolve()
        size = path.stat().st_size
        if size > max_bytes:
            raise RlmError(f"File {path} exceeds cap ({size:,} > {max_bytes:,} bytes)")
        text = path.read_text(encoding="utf-8", errors="replace")
        return self.intern_text(text, origin=str(path), max_bytes=max_bytes)

    def intern_directory(
        self,
        dir_path: str | Path,
        *,
        glob: str = "*.md",
        recursive: bool = False,
        max_bytes: int = MAX_CONTEXT_BYTES,
    ) -> tuple[ContextHandle, list[ContextHandle]]:
        """Intern every matching file individually plus one combined corpus handle."""
        root = Path(dir_path).resolve()
        patterns = [pat.strip() for pat in glob.split(",") if pat.strip()] or ["*.md"]
        matched: dict[Path, None] = {}
        for pat in patterns:
            iterator = root.rglob(pat) if recursive else root.glob(pat)
            for p in iterator:
                if p.is_file():
                    matched[p] = None
        files = sorted(matched.keys())
        per_file: list[ContextHandle] = []
        parts: list[str] = []
        for f in files:
            h = self.intern_file(f, max_bytes=max_bytes)
            per_file.append(h)
            rel = f.relative_to(root)
            body = self.read_verified(h.handle)
            parts.append(f"=== FILE: {rel} (sha256={h.sha256[:12]}) ===\n{body}")
        combined = "\n\n".join(parts)
        bundle = self.intern_text(combined, origin=f"dir:{root}:{glob}", max_bytes=max_bytes)
        return bundle, per_file

    def read_verified(self, handle: str) -> str:
        """Read *handle* and verify exact SHA-256 byte integrity against its filename."""
        digest = self.parse_handle(handle)
        obj_path = self._object_path(digest)
        if not obj_path.is_file():
            raise ContextIntegrityError(f"Context object not found: {handle}")
        raw = obj_path.read_bytes()
        actual = hashlib.sha256(raw).hexdigest()
        if actual != digest:
            raise ContextIntegrityError(
                f"SHA-256 mismatch for {handle}: expected {digest}, got {actual}"
            )
        return raw.decode("utf-8")

    def slice_chars(
        self,
        handle: str,
        *,
        start: int = 0,
        end: int | None = None,
        max_chars: int = MAX_SLICE_CHARS,
    ) -> dict[str, Any]:
        text = self.read_verified(handle)
        total = len(text)
        s = max(0, min(total, int(start)))
        e = total if end is None else max(s, min(total, int(end)))
        truncated = False
        if e - s > max_chars:
            e = s + max_chars
            truncated = True
        return {
            "handle": handle,
            "start": s,
            "end": e,
            "total_chars": total,
            "truncated": truncated,
            "text": text[s:e],
        }

    def slice_lines(
        self,
        handle: str,
        *,
        start_line: int = 1,
        line_count: int = 200,
        max_chars: int = MAX_SLICE_CHARS,
    ) -> dict[str, Any]:
        text = self.read_verified(handle)
        lines = text.splitlines()
        total_lines = len(lines)
        start_idx = max(0, int(start_line) - 1)
        bounded_count = max(1, min(MAX_SLICE_LINES, int(line_count)))
        end_idx = min(total_lines, start_idx + bounded_count)
        selected = lines[start_idx:end_idx]

        out_lines: list[str] = []
        used = 0
        truncated = False
        for line in selected:
            add = len(line) + (1 if out_lines else 0)
            if used + add > max_chars:
                truncated = True
                break
            out_lines.append(line)
            used += add

        actual_end = start_idx + len(out_lines)
        return {
            "handle": handle,
            "start_line": start_idx + 1,
            "end_line": actual_end,
            "total_lines": total_lines,
            "truncated": truncated,
            "has_more": actual_end < total_lines,
            "text": "\n".join(out_lines),
        }

    def search_regex(
        self,
        handle: str,
        pattern: str,
        *,
        context_lines: int = 1,
        max_matches: int = 50,
        max_chars: int = 20_000,
        ignore_case: bool = False,
    ) -> dict[str, Any]:
        """Bounded regex search over an externalized context object."""
        text = self.read_verified(handle)
        flags = re.IGNORECASE if ignore_case else 0
        regex = re.compile(pattern, flags)
        lines = text.splitlines()
        matches: list[dict[str, Any]] = []
        total_matches = 0
        used_chars = 0
        truncated = False

        for idx, line in enumerate(lines):
            if regex.search(line):
                total_matches += 1
                if len(matches) >= max_matches or truncated:
                    truncated = True
                    continue
                lo = max(0, idx - max(0, context_lines))
                hi = min(len(lines), idx + max(0, context_lines) + 1)
                snippet = "\n".join(f"{n + 1}: {lines[n]}" for n in range(lo, hi))
                if used_chars + len(snippet) > max_chars and matches:
                    truncated = True
                    continue
                matches.append(
                    {
                        "line": idx + 1,
                        "match_line": line[:500],
                        "snippet": snippet,
                    }
                )
                used_chars += len(snippet)

        return {
            "handle": handle,
            "pattern": pattern,
            "total_matches": total_matches,
            "returned_matches": len(matches),
            "truncated": truncated,
            "matches": matches,
        }

    def render_views(self, views: Sequence[ViewSpec], *, max_bytes: int = MAX_VIEW_BYTES) -> str:
        """Render labeled provenance ``<view>`` blocks with label deduplication."""
        seen_counts: dict[str, int] = {}
        blocks: list[str] = []
        total_bytes = 0
        for spec in views:
            if spec.handle is not None:
                if spec.start_line is not None or spec.line_count is not None:
                    sliced = self.slice_lines(
                        spec.handle,
                        start_line=spec.start_line or 1,
                        line_count=spec.line_count or 400,
                    )
                    body = sliced["text"]
                else:
                    body = self.read_verified(spec.handle)
                origin = spec.origin if spec.origin != "inline" else spec.handle
            elif spec.text is not None:
                body = spec.text
                origin = spec.origin
            else:
                raise RlmError(f"ViewSpec {spec.label!r} requires text or handle")

            raw = body.encode("utf-8")
            total_bytes += len(raw)
            if total_bytes > max_bytes:
                raise RlmError(f"Combined view bytes exceed cap ({total_bytes:,} > {max_bytes:,})")

            short_sha = hashlib.sha256(raw).hexdigest()[:12]
            base_label = spec.label
            count = seen_counts.get(base_label, 0) + 1
            seen_counts[base_label] = count
            label = base_label if count == 1 else f"{base_label}#{count}"
            blocks.append(
                f'<view label="{label}" origin="{origin}" sha256="{short_sha}">\n'
                f"{body}\n"
                f'</view sha256="{short_sha}">'
            )
        return "\n\n".join(blocks)

    def index(self, limit: int = 40) -> list[dict[str, Any]]:
        """List stored context objects newest-first (for post-compaction discoverability)."""
        metas = sorted(
            self.objects_dir.glob("*.meta.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        out: list[dict[str, Any]] = []
        for p in metas[: max(1, limit)]:
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return out

    def write_trace(self, trace_id: str, payload: dict[str, Any]) -> Path:
        path = self.traces_dir / f"{trace_id}.json"
        fd, tmp_name = tempfile.mkstemp(prefix=".trace.", suffix=".tmp", dir=str(self.traces_dir))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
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
        return path


# ---------------------------------------------------------------------------
# Atomic Cache-Discounted (calls, tokens, depth) Budget Tracker
# (Ported from cl-llm-provider-api/src/inference-budget.lisp:1-159)
# ---------------------------------------------------------------------------

class BudgetPool:
    """Thread-safe shared call + token pool with atomic tranche reservation."""

    def __init__(self, *, calls: int = 24, tokens: int = 240_000) -> None:
        if calls < 1 or tokens < 1:
            raise ValueError("BudgetPool requires calls >= 1 and tokens >= 1")
        self._lock = threading.Lock()
        self._calls_remaining = int(calls)
        self._tokens_remaining = int(tokens)  # May go negative internally on overdraft.
        self.initial_calls = int(calls)
        self.initial_tokens = int(tokens)
        self.calls_spent = 0
        self.billable_tokens_spent = 0
        self.cached_tokens_discounted = 0
        self.raw_total_tokens = 0
        self.cancelled_tranches_forfeited = 0

    @property
    def calls_remaining(self) -> int:
        with self._lock:
            return self._calls_remaining

    @property
    def tokens_remaining(self) -> int:
        with self._lock:
            return max(0, self._tokens_remaining)

    @property
    def raw_tokens_balance(self) -> int:
        """Internal signed balance (negative when an input overdraft occurred)."""
        with self._lock:
            return self._tokens_remaining

    def acquire_request(self, *, task: str | None = None) -> int:
        """Atomically reserve 1 call and an output token tranche."""
        with self._lock:
            if self._calls_remaining <= 0:
                raise BudgetExhausted("calls", task=task)
            if self._tokens_remaining <= 0:
                raise BudgetExhausted("tokens", task=task)
            self._calls_remaining -= 1
            self.calls_spent += 1
            remaining = self._tokens_remaining
            tranche = min(
                remaining,
                max(
                    OUTPUT_RESERVE_MIN,
                    min(OUTPUT_RESERVE_MAX, math.ceil(remaining / OUTPUT_RESERVE_SHARE)),
                ),
            )
            self._tokens_remaining = remaining - tranche
            return tranche

    @staticmethod
    def billable_tokens_from_usage(usage: Mapping[str, Any] | None) -> tuple[int | None, int, int]:
        """Return ``(billable_tokens, cached_read, raw_total)``.

        Prompt-cache reads are discounted (``max(0, total - cached_read)``) so
        shared-prefix fan-outs do not exhaust token budgets on repeated prefixes.
        """
        if not isinstance(usage, Mapping):
            return None, 0, 0
        cached = usage.get("cached_input_tokens")
        if not isinstance(cached, int) or isinstance(cached, bool):
            cached = usage.get("cache_read_input_tokens")
        if not isinstance(cached, int) or isinstance(cached, bool):
            cached = 0
        cached = max(0, cached)

        total = usage.get("total_tokens")
        if not isinstance(total, int) or isinstance(total, bool):
            inp = usage.get("input_tokens")
            out = usage.get("output_tokens")
            cw = usage.get("cache_creation_input_tokens", 0)
            if (
                isinstance(inp, int)
                and not isinstance(inp, bool)
                and isinstance(out, int)
                and not isinstance(out, bool)
            ):
                # Support Anthropic-style separate cache fields when total_tokens absent.
                if "cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage:
                    cw_val = cw if isinstance(cw, int) and not isinstance(cw, bool) else 0
                    total = inp + cached + max(0, cw_val) + out
                else:
                    total = inp + out
            else:
                return None, 0, 0

        total = max(0, total)
        billable = max(0, total - cached)
        return billable, min(cached, total), total

    def settle(
        self,
        tranche: int,
        usage: Mapping[str, Any] | None,
        *,
        cancelled: bool = False,
    ) -> int:
        """Settle a reserved *tranche* against reported *usage*.

        If *usage* has no total:
        - Normal failure: refunds the full tranche (call remains spent).
        - Cancelled in-flight request: forfeits the tranche (provider may still bill).
        """
        billable, cached, raw_total = self.billable_tokens_from_usage(usage)
        with self._lock:
            if billable is None:
                if cancelled:
                    self.cancelled_tranches_forfeited += tranche
                    return tranche
                self._tokens_remaining += tranche
                return 0
            self._tokens_remaining += tranche - billable
            self.billable_tokens_spent += billable
            self.cached_tokens_discounted += cached
            self.raw_total_tokens += raw_total
            return billable

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "initial_calls": self.initial_calls,
                "initial_tokens": self.initial_tokens,
                "calls_remaining": self._calls_remaining,
                "tokens_remaining": max(0, self._tokens_remaining),
                "raw_tokens_balance": self._tokens_remaining,
                "calls_spent": self.calls_spent,
                "billable_tokens_spent": self.billable_tokens_spent,
                "cached_tokens_discounted": self.cached_tokens_discounted,
                "raw_total_tokens": self.raw_total_tokens,
                "cancelled_tranches_forfeited": self.cancelled_tranches_forfeited,
            }


@dataclass(frozen=True)
class BudgetView:
    """One frame's view of a shared BudgetPool plus its own recursion depth."""

    pool: BudgetPool
    depth_remaining: int = 2

    @classmethod
    def create(cls, *, calls: int = 24, tokens: int = 240_000, depth: int = 2) -> "BudgetView":
        if depth < 0:
            raise ValueError("depth must be >= 0")
        return cls(pool=BudgetPool(calls=calls, tokens=tokens), depth_remaining=depth)

    def descend(self, *, task: str | None = None) -> "BudgetView":
        if self.depth_remaining <= 0:
            raise BudgetExhausted("depth", task=task)
        return BudgetView(pool=self.pool, depth_remaining=self.depth_remaining - 1)


# ---------------------------------------------------------------------------
# Zero-Dependency JSON-Schema-Like Contract Validator
# ---------------------------------------------------------------------------

def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def validate_schema(value: Any, schema: Mapping[str, Any] | None, path: str = "$") -> list[str]:
    """Validate *value* against a JSON-Schema-like dict. Returns list of error strings."""
    if not schema:
        return []
    errors: list[str] = []

    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {value!r}")

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value {value!r} not in enum {schema['enum']!r}")

    if "type" in schema:
        expected = schema["type"]
        types = [expected] if isinstance(expected, str) else list(expected)
        if not any(_matches_type(value, t) for t in types):
            errors.append(f"{path}: expected type {expected!r}, got {type(value).__name__}")
            return errors  # Further structural checks would be noisy on wrong type.

    if "anyOf" in schema:
        branches = schema["anyOf"]
        if not any(not validate_schema(value, branch, path) for branch in branches):
            errors.append(f"{path}: value did not satisfy anyOf ({len(branches)} schemas)")

    if "oneOf" in schema:
        branches = schema["oneOf"]
        matched = sum(1 for branch in branches if not validate_schema(value, branch, path))
        if matched != 1:
            errors.append(f"{path}: expected exactly 1 match for oneOf, got {matched}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            errors.append(f"{path}: string length {len(value)} < minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            errors.append(f"{path}: string length {len(value)} > maxLength {schema['maxLength']}")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            errors.append(f"{path}: string {value!r} does not match pattern {schema['pattern']!r}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: value {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: value {value} > maximum {schema['maximum']}")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            errors.append(f"{path}: array length {len(value)} < minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            errors.append(f"{path}: array length {len(value)} > maxItems {schema['maxItems']}")
        if "items" in schema and isinstance(schema["items"], Mapping):
            for idx, item in enumerate(value):
                errors.extend(validate_schema(item, schema["items"], f"{path}[{idx}]"))

    if isinstance(value, dict):
        required = schema.get("required") or []
        for req_key in required:
            if req_key not in value:
                errors.append(f"{path}: missing required key {req_key!r}")
        props = schema.get("properties") or {}
        add_props = schema.get("additionalProperties", True)
        for key, val in value.items():
            if key in props and isinstance(props[key], Mapping):
                errors.extend(validate_schema(val, props[key], f"{path}.{key}"))
            elif add_props is False:
                errors.append(f"{path}: unexpected additional property {key!r}")
            elif isinstance(add_props, Mapping):
                errors.extend(validate_schema(val, add_props, f"{path}.{key}"))

    return errors


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


def extract_json_value(raw_text: str) -> Any:
    """Parse bare JSON or a fenced ```json block into a Python value."""
    text = raw_text.strip()
    if not text:
        raise ContractValidationError("Empty response where JSON was required")
    try:
        return json.loads(text)
    except ValueError:
        pass
    m = _JSON_FENCE_RE.search(text)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except ValueError as exc:
            raise ContractValidationError(f"Malformed JSON inside code fence: {exc}") from exc
    raise ContractValidationError(f"Response is not valid JSON: {text[:160]!r}")


# ---------------------------------------------------------------------------
# Plug-in Runner Backends (Offline, Shell, Codex, Agy)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FramePrompt:
    """Split prompt preserving Autolith's shared-view cache boundary."""

    system: str
    shared_context: str  # Message 1: <view> blocks + contract (cache-friendly prefix)
    task: str            # Message 2: per-item task
    repair_history: tuple[dict[str, str], ...] = ()

    def render_combined(self) -> str:
        parts = [self.system]
        if self.shared_context:
            parts.append(self.shared_context)
        parts.append(f"Task:\n{self.task}")
        for turn in self.repair_history:
            parts.append(f"Previous invalid output:\n{turn['output']}\nRepair instructions:\n{turn['feedback']}")
        return "\n\n".join(p for p in parts if p)


@dataclass(frozen=True)
class RunnerResponse:
    text: str
    usage: dict[str, Any] | None = None
    model: str | None = None
    raw: Any = None


class Runner(Protocol):
    def run(
        self,
        prompt: FramePrompt,
        *,
        max_output_tokens: int,
        schema: Mapping[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RunnerResponse: ...


class OfflineCallableRunner:
    """Deterministic Python callable runner (zero network, zero cost)."""

    def __init__(
        self,
        fn: Callable[[FramePrompt, int, Mapping[str, Any] | None, threading.Event | None], RunnerResponse | str],
        *,
        model: str = "offline-deterministic",
    ) -> None:
        self.fn = fn
        self.model = model

    def run(
        self,
        prompt: FramePrompt,
        *,
        max_output_tokens: int,
        schema: Mapping[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RunnerResponse:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Frame cancelled before execution")
        out = self.fn(prompt, max_output_tokens, schema, cancel_event)
        if isinstance(out, RunnerResponse):
            return out
        text = str(out)
        est_in = max(1, len(prompt.render_combined()) // 4)
        est_cached = max(0, len(prompt.shared_context) // 4)
        est_out = max(1, len(text) // 4)
        return RunnerResponse(
            text=text,
            usage={
                "input_tokens": est_in,
                "cached_input_tokens": min(est_cached, est_in),
                "output_tokens": est_out,
                "total_tokens": est_in + est_out,
            },
            model=self.model,
        )


def _run_subprocess_cancellable(
    cmd: Sequence[str],
    *,
    stdin_text: str | None,
    timeout: float,
    cancel_event: threading.Event | None,
    label: str,
) -> tuple[int, str, str]:
    """Run a subprocess cleanly without pipe deadlocks or unclosed-fd warnings."""
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    with subprocess.Popen(
        list(cmd),
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        def _drain(stream: Any, bucket: list[str]) -> None:
            try:
                bucket.append(stream.read())
            finally:
                stream.close()

        t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
        t_out.start()
        t_err.start()

        if stdin_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_text)
            except BrokenPipeError:
                pass
            finally:
                proc.stdin.close()

        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
                t_out.join(timeout=1.0)
                t_err.join(timeout=1.0)
                raise InterruptedError(f"{label} cancelled")
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait(timeout=2.0)
                t_out.join(timeout=1.0)
                t_err.join(timeout=1.0)
                raise TimeoutError(f"{label} timed out after {timeout}s")
            time.sleep(0.01)

        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        return proc.returncode, "".join(stdout_chunks), "".join(stderr_chunks)


class ShellCommandRunner:
    """Deterministic local command runner (stdin JSON -> stdout JSON or raw text)."""

    def __init__(self, argv: Sequence[str], *, timeout: float = 60.0, model: str = "shell-runner") -> None:
        self.argv = list(argv)
        self.timeout = float(timeout)
        self.model = model

    def run(
        self,
        prompt: FramePrompt,
        *,
        max_output_tokens: int,
        schema: Mapping[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RunnerResponse:
        payload = json.dumps(
            {
                "system": prompt.system,
                "shared_context": prompt.shared_context,
                "task": prompt.task,
                "repair_history": list(prompt.repair_history),
                "max_output_tokens": max_output_tokens,
                "schema": dict(schema) if schema else None,
            },
            ensure_ascii=False,
        )
        rc, stdout, stderr = _run_subprocess_cancellable(
            self.argv,
            stdin_text=payload,
            timeout=self.timeout,
            cancel_event=cancel_event,
            label="ShellCommandRunner",
        )
        if rc != 0:
            raise RlmError(f"ShellCommandRunner exited {rc}: {stderr.strip()}")
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict) and "text" in parsed:
                return RunnerResponse(
                    text=str(parsed["text"]),
                    usage=parsed.get("usage") if isinstance(parsed.get("usage"), dict) else None,
                    model=str(parsed.get("model") or self.model),
                    raw=parsed,
                )
        except ValueError:
            pass
        return RunnerResponse(text=stdout.strip(), usage=None, model=self.model)


class CodexRunner:
    """Verified ``codex exec`` CLI runner (uses --output-schema + --json + -o)."""

    def __init__(
        self,
        *,
        executable: str = "codex",
        model: str = "gpt-6-astra",
        sandbox: str = "read-only",
        effort: str | None = None,
        timeout: float = 180.0,
        extra_args: Sequence[str] = (),
    ) -> None:
        self.executable = executable
        self.model = model
        self.sandbox = sandbox
        self.effort = effort
        self.timeout = float(timeout)
        self.extra_args = list(extra_args)

    def build_command(self, *, schema_path: Path | None, output_path: Path) -> list[str]:
        cmd = [
            self.executable,
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "-s",
            self.sandbox,
            "-c",
            "notify=[]",
            "-m",
            self.model,
            "--json",
            "-o",
            str(output_path),
        ]
        if self.effort:
            cmd.extend(["--effort", self.effort])
        if schema_path is not None:
            cmd.extend(["--output-schema", str(schema_path)])
        cmd.extend(self.extra_args)
        cmd.append("-")
        return cmd

    @staticmethod
    def parse_jsonl_usage(stdout: str) -> dict[str, Any] | None:
        """Extract token usage from ``codex exec --json`` NDJSON events."""
        usage: dict[str, Any] | None = None
        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            elif isinstance(ev.get("payload"), dict):
                pl = ev["payload"]
                info = pl.get("info") if isinstance(pl.get("info"), dict) else None
                if info and isinstance(info.get("last_token_usage"), dict):
                    usage = info["last_token_usage"]
        return usage

    def run(
        self,
        prompt: FramePrompt,
        *,
        max_output_tokens: int,
        schema: Mapping[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RunnerResponse:
        del max_output_tokens  # codex exec does not expose a CLI max_output_tokens flag
        with tempfile.TemporaryDirectory(prefix="rlm-codex-") as tmpdir:
            tmp = Path(tmpdir)
            schema_path: Path | None = None
            if schema is not None:
                schema_path = tmp / "schema.json"
                schema_path.write_text(json.dumps(dict(schema)), encoding="utf-8")
            out_path = tmp / "last_message.txt"
            cmd = self.build_command(schema_path=schema_path, output_path=out_path)
            rc, stdout, stderr = _run_subprocess_cancellable(
                cmd,
                stdin_text=prompt.render_combined(),
                timeout=self.timeout,
                cancel_event=cancel_event,
                label="CodexRunner",
            )
            usage = self.parse_jsonl_usage(stdout)
            if rc != 0:
                raise RlmError(f"codex exec failed (rc={rc}): {stderr.strip()}")
            text = out_path.read_text(encoding="utf-8") if out_path.exists() else stdout.strip()
            return RunnerResponse(text=text, usage=usage, model=self.model)


class AgyRunner:
    """Verified ``agy`` CLI runner (uses -p + --output-format json + --json-schema)."""

    def __init__(
        self,
        *,
        executable: str = "agy",
        model: str = "gemini-4-neon-high",
        effort: str | None = None,
        print_timeout: int = 0,
        timeout: float = 180.0,
        extra_args: Sequence[str] = (),
    ) -> None:
        self.executable = executable
        self.model = model
        self.effort = effort
        self.print_timeout = int(print_timeout)
        self.timeout = float(timeout)
        self.extra_args = list(extra_args)

    def build_command(self, *, prompt_text: str, schema_path: Path | None) -> list[str]:
        cmd = [
            self.executable,
            "-p",
            prompt_text,
            "--model",
            self.model,
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--print-timeout",
            str(self.print_timeout),
        ]
        if self.effort:
            cmd.extend(["--effort", self.effort])
        if schema_path is not None:
            cmd.extend(["--json-schema", str(schema_path)])
        cmd.extend(self.extra_args)
        return cmd

    def run(
        self,
        prompt: FramePrompt,
        *,
        max_output_tokens: int,
        schema: Mapping[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RunnerResponse:
        del max_output_tokens
        with tempfile.TemporaryDirectory(prefix="rlm-agy-") as tmpdir:
            schema_path: Path | None = None
            if schema is not None:
                schema_path = Path(tmpdir) / "schema.json"
                schema_path.write_text(json.dumps(dict(schema)), encoding="utf-8")
            cmd = self.build_command(prompt_text=prompt.render_combined(), schema_path=schema_path)
            rc, stdout, stderr = _run_subprocess_cancellable(
                cmd,
                stdin_text=None,
                timeout=self.timeout,
                cancel_event=cancel_event,
                label="AgyRunner",
            )
            if rc != 0:
                raise RlmError(f"agy failed (rc={rc}): {stderr.strip()}")
            usage: dict[str, Any] | None = None
            text = stdout.strip()
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("usage"), dict):
                        usage = parsed["usage"]
                    for key in ("result", "text", "response", "output"):
                        if key in parsed:
                            val = parsed[key]
                            text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
                            break
            except ValueError:
                pass
            return RunnerResponse(text=text, usage=usage, model=self.model)


# ---------------------------------------------------------------------------
# Frame Execution (Contract Validation + In-Budget Repair + Auto-Externalize)
# ---------------------------------------------------------------------------

FRAME_SYSTEM_PROMPT = (
    "You are an isolated stateless RLM inference frame. Read only the provided <view> "
    "blocks and answer the Task. When a JSON Schema contract is specified, output "
    "strictly one bare JSON value conforming to the contract and nothing else."
)


@dataclass
class FrameTask:
    task_id: str
    task: str
    views: list[ViewSpec] = field(default_factory=list)
    schema: dict[str, Any] | None = None
    max_repairs: int = 2
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class FrameResult:
    task_id: str
    status: str  # "ok" | "incomplete" | "error" | "cancelled"
    validated: bool
    value: Any = None
    value_context: str | None = None
    value_preview: str | None = None
    trace_id: str = ""
    trace_path: str | None = None
    attempts: int = 0
    billable_tokens: int = 0
    partial_evidence: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "validated": self.validated,
            "value": self.value,
            "value_context": self.value_context,
            "value_preview": self.value_preview,
            "trace_id": self.trace_id,
            "trace_path": self.trace_path,
            "attempts": self.attempts,
            "billable_tokens": self.billable_tokens,
            "partial_evidence": self.partial_evidence,
            "error": self.error,
            "metadata": self.metadata,
        }


def run_frame(
    frame_task: FrameTask,
    *,
    runner: Runner,
    budget: BudgetView,
    store: ContextStore | None = None,
    cancel_event: threading.Event | None = None,
    inline_value_limit: int = INLINE_VALUE_LIMIT,
) -> FrameResult:
    """Execute one bounded inference frame with schema validation and in-budget repair."""
    trace_id = f"inference-{uuid.uuid4().hex[:12]}"
    shared_parts: list[str] = []
    if frame_task.views:
        if store is None:
            # Render inline views even without an on-disk store.
            with tempfile.TemporaryDirectory(prefix="rlm-ephemeral-") as tmp:
                shared_parts.append(ContextStore(tmp).render_views(frame_task.views))
        else:
            shared_parts.append(store.render_views(frame_task.views))
    if frame_task.schema is not None:
        shared_parts.append(
            "Required JSON Schema contract:\n"
            + json.dumps(frame_task.schema, ensure_ascii=False, sort_keys=True)
        )
    shared_context = "\n\n".join(shared_parts)

    repair_history: list[dict[str, str]] = []
    partial_evidence: list[dict[str, Any]] = []
    attempts = 0
    total_billable = 0
    max_attempts = 1 + max(0, int(frame_task.max_repairs))

    def _finish(
        status: str,
        *,
        validated: bool,
        value: Any = None,
        error: str | None = None,
    ) -> FrameResult:
        val_context: str | None = None
        val_preview: str | None = None
        returned_val = value
        if status == "ok" and store is not None:
            serialized = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
            if len(serialized) > inline_value_limit:
                handle = store.intern_text(serialized, origin=f"trace:{trace_id}")
                val_context = handle.handle
                spill_res = spillover.spill_if_oversized(
                    serialized,
                    archive_dir=store.spillover_dir,
                    max_inline_chars=inline_value_limit,
                    preview_chars=INLINE_PREVIEW_CHARS,
                    prefix=trace_id,
                )
                val_preview = spill_res.inline_text
                returned_val = None

        trace_path: str | None = None
        if store is not None:
            tpath = store.write_trace(
                trace_id,
                {
                    "trace_id": trace_id,
                    "task_id": frame_task.task_id,
                    "status": status,
                    "validated": validated,
                    "attempts": attempts,
                    "billable_tokens": total_billable,
                    "error": error,
                    "value_context": val_context,
                    "partial_evidence": partial_evidence,
                    "budget_remaining": budget.pool.snapshot(),
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
            )
            trace_path = str(tpath)

        return FrameResult(
            task_id=frame_task.task_id,
            status=status,
            validated=validated,
            value=returned_val,
            value_context=val_context,
            value_preview=val_preview,
            trace_id=trace_id,
            trace_path=trace_path,
            attempts=attempts,
            billable_tokens=total_billable,
            partial_evidence=partial_evidence[-PARTIAL_ITEM_LIMIT:],
            error=error,
            metadata=dict(frame_task.metadata),
        )

    while attempts < max_attempts:
        if cancel_event is not None and cancel_event.is_set():
            return _finish("cancelled", validated=False, error="Cancelled before attempt")

        try:
            tranche = budget.pool.acquire_request(task=frame_task.task_id)
        except BudgetExhausted as exc:
            return _finish("incomplete", validated=False, error=str(exc))

        attempts += 1
        prompt = FramePrompt(
            system=FRAME_SYSTEM_PROMPT,
            shared_context=shared_context,
            task=frame_task.task,
            repair_history=tuple(repair_history),
        )
        try:
            resp = runner.run(
                prompt,
                max_output_tokens=tranche,
                schema=frame_task.schema,
                cancel_event=cancel_event,
            )
        except InterruptedError as exc:
            budget.pool.settle(tranche, None, cancelled=True)
            return _finish("cancelled", validated=False, error=str(exc))
        except Exception as exc:
            was_cancelled = cancel_event is not None and cancel_event.is_set()
            budget.pool.settle(tranche, None, cancelled=was_cancelled)
            if was_cancelled:
                return _finish("cancelled", validated=False, error=str(exc))
            return _finish("error", validated=False, error=f"{type(exc).__name__}: {exc}")

        total_billable += budget.pool.settle(tranche, resp.usage, cancelled=False)

        if frame_task.schema is None:
            return _finish("ok", validated=True, value=resp.text)

        # Validate JSON + schema contract.
        try:
            parsed = extract_json_value(resp.text)
            errs = validate_schema(parsed, frame_task.schema)
        except ContractValidationError as exc:
            errs = [str(exc)]
            parsed = None

        if not errs:
            return _finish("ok", validated=True, value=parsed)

        snippet = resp.text[:PARTIAL_TEXT_LIMIT]
        feedback = "Fix these schema/JSON errors and return only valid JSON:\n- " + "\n- ".join(errs)
        partial_evidence.append(
            {
                "attempt": attempts,
                "errors": errs,
                "output_excerpt": snippet,
            }
        )
        if len(partial_evidence) > PARTIAL_ITEM_LIMIT:
            partial_evidence = partial_evidence[-PARTIAL_ITEM_LIMIT:]
        repair_history.append({"output": snippet, "feedback": feedback})

    return _finish(
        "incomplete",
        validated=False,
        error=f"Contract validation failed after {attempts} attempt(s)",
    )


# ---------------------------------------------------------------------------
# Parallel Map (Partial-Failure Preservation) + as_completed Early Stopping
# + Explicit FrameSet (submit / status / collect / cancel / finish)
# ---------------------------------------------------------------------------

@dataclass
class MapResult:
    results: list[FrameResult]
    stopped_early: bool
    budget_snapshot: dict[str, int]
    counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "stopped_early": self.stopped_early,
            "counts": self.counts,
            "budget": self.budget_snapshot,
            "results": [r.to_dict() for r in self.results],
        }


def map_tasks(
    tasks: Sequence[FrameTask],
    *,
    runner: Runner,
    budget: BudgetView,
    store: ContextStore | None = None,
    max_workers: int = 4,
    stop_predicate: Callable[[list[FrameResult]], bool] | None = None,
    stop_after_ok: int | None = None,
    inline_value_limit: int = INLINE_VALUE_LIMIT,
) -> MapResult:
    """Execute frames in parallel while preserving sibling successes on failure.

    Supports ``as_completed`` early-stopping via *stop_predicate* or *stop_after_ok*,
    cancelling pending futures and signalling ``cancel_event`` to in-flight workers.
    """
    if not tasks:
        return MapResult(
            results=[],
            stopped_early=False,
            budget_snapshot=budget.pool.snapshot(),
            counts={"ok": 0, "incomplete": 0, "error": 0, "cancelled": 0},
        )

    cancel_event = threading.Event()
    results_by_index: dict[int, FrameResult] = {}
    completed_list: list[FrameResult] = []
    stopped_early = False

    def _should_stop() -> bool:
        if stop_after_ok is not None:
            ok_count = sum(1 for r in completed_list if r.status == "ok")
            if ok_count >= stop_after_ok:
                return True
        if stop_predicate is not None and stop_predicate(list(completed_list)):
            return True
        return False

    workers = max(1, min(int(max_workers), len(tasks)))
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    try:
        future_to_idx: dict[concurrent.futures.Future[FrameResult], int] = {}
        for idx, ftask in enumerate(tasks):
            fut = executor.submit(
                run_frame,
                ftask,
                runner=runner,
                budget=budget,
                store=store,
                cancel_event=cancel_event,
                inline_value_limit=inline_value_limit,
            )
            future_to_idx[fut] = idx

        pending = set(future_to_idx.keys())
        for fut in concurrent.futures.as_completed(future_to_idx):
            pending.discard(fut)
            idx = future_to_idx[fut]
            try:
                res = fut.result()
            except concurrent.futures.CancelledError:
                res = FrameResult(
                    task_id=tasks[idx].task_id,
                    status="cancelled",
                    validated=False,
                    error="Cancelled before start",
                    metadata=dict(tasks[idx].metadata),
                )
            except Exception as exc:
                # Never let one unexpected sibling crash drop other completed siblings.
                res = FrameResult(
                    task_id=tasks[idx].task_id,
                    status="error",
                    validated=False,
                    error=f"Unhandled worker exception: {type(exc).__name__}: {exc}",
                    metadata=dict(tasks[idx].metadata),
                )

            results_by_index[idx] = res
            completed_list.append(res)

            if not stopped_early and _should_stop():
                stopped_early = True
                cancel_event.set()
                for rem in list(pending):
                    if rem.cancel():
                        pending.discard(rem)
                        rem_idx = future_to_idx[rem]
                        results_by_index[rem_idx] = FrameResult(
                            task_id=tasks[rem_idx].task_id,
                            status="cancelled",
                            validated=False,
                            error="Cancelled due to early-stop condition",
                            metadata=dict(tasks[rem_idx].metadata),
                        )
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    ordered = [
        results_by_index.get(
            i,
            FrameResult(
                task_id=tasks[i].task_id,
                status="cancelled",
                validated=False,
                error="Cancelled before completion",
                metadata=dict(tasks[i].metadata),
            ),
        )
        for i in range(len(tasks))
    ]
    counts = {
        "ok": sum(1 for r in ordered if r.status == "ok"),
        "incomplete": sum(1 for r in ordered if r.status == "incomplete"),
        "error": sum(1 for r in ordered if r.status == "error"),
        "cancelled": sum(1 for r in ordered if r.status == "cancelled"),
    }
    return MapResult(
        results=ordered,
        stopped_early=stopped_early,
        budget_snapshot=budget.pool.snapshot(),
        counts=counts,
    )


class FrameSet:
    """Async frame pool supporting submit / status / collect / cancel / finish.

    Mirrors Autolith's ``src/inference/frame-set.lisp``.
    """

    def __init__(
        self,
        *,
        runner: Runner,
        budget: BudgetView,
        store: ContextStore | None = None,
        max_workers: int = 4,
        max_frames: int = 64,
    ) -> None:
        self.runner = runner
        self.budget = budget
        self.store = store
        self.max_frames = max_frames
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, max_workers))
        self._lock = threading.Lock()
        self._closed = False
        self._counter = 0
        self._futures: dict[str, concurrent.futures.Future[FrameResult]] = {}
        self._events: dict[str, threading.Event] = {}
        self._tasks: dict[str, FrameTask] = {}
        self._collected: set[str] = set()

    def submit(self, task: FrameTask) -> str:
        with self._lock:
            if self._closed:
                raise RlmError("FrameSet is closed")
            if len(self._futures) >= self.max_frames:
                raise RlmError(f"FrameSet limit reached ({self.max_frames})")
            self._counter += 1
            fid = f"frame-{self._counter}"
            ev = threading.Event()
            fut = self._executor.submit(
                run_frame,
                task,
                runner=self.runner,
                budget=self.budget,
                store=self.store,
                cancel_event=ev,
            )
            self._futures[fid] = fut
            self._events[fid] = ev
            self._tasks[fid] = task
            return fid

    def status(self, frame_id: str) -> str:
        with self._lock:
            fut = self._futures[frame_id]
        if fut.cancelled():
            return "cancelled"
        if fut.done():
            return "done"
        return "running"

    def collect(self, *, timeout: float | None = None) -> list[tuple[str, FrameResult]]:
        """Await at least one uncollected finished frame (or return [] on timeout)."""
        with self._lock:
            pending = {
                fut: fid
                for fid, fut in self._futures.items()
                if fid not in self._collected
            }
        if not pending:
            return []
        done, _ = concurrent.futures.wait(
            pending.keys(),
            timeout=timeout,
            return_when=concurrent.futures.FIRST_COMPLETED,
        )
        out: list[tuple[str, FrameResult]] = []
        for fut in done:
            fid = pending[fut]
            with self._lock:
                self._collected.add(fid)
            try:
                res = fut.result()
            except concurrent.futures.CancelledError:
                res = FrameResult(
                    task_id=self._tasks[fid].task_id,
                    status="cancelled",
                    validated=False,
                    error="Cancelled",
                )
            out.append((fid, res))
        return out

    def cancel(self, frame_id: str) -> bool:
        with self._lock:
            ev = self._events.get(frame_id)
            fut = self._futures.get(frame_id)
        if ev is not None:
            ev.set()
        if fut is not None:
            return fut.cancel()
        return False

    def finish(self) -> None:
        """Stop admissions, cancel remaining frames, and shut down workers."""
        with self._lock:
            self._closed = True
            events = list(self._events.values())
            futures = list(self._futures.values())
        for ev in events:
            ev.set()
        for fut in futures:
            fut.cancel()
        self._executor.shutdown(wait=True, cancel_futures=True)


# ---------------------------------------------------------------------------
# Field Benchmark Helper (offline analysis over real markdown study corpus)
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_FILE_CITE_RE = re.compile(r"`([A-Za-z0-9_./-]+\.(?:py|lisp|org|nix|md)(?::\d+(?:-\d+)?)?)`")
_VERDICT_ROW_RE = re.compile(r"\*\*(BUILD|BORROW|SKIP)(?:\s*\([^)]*\))?\*\*", re.IGNORECASE)

BENCHMARK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["report", "title", "lines", "bytes", "citations", "borrow_count", "skip_count"],
    "additionalProperties": False,
    "properties": {
        "report": {"type": "string", "minLength": 1},
        "title": {"type": "string", "minLength": 1},
        "lines": {"type": "integer", "minimum": 1},
        "bytes": {"type": "integer", "minimum": 1},
        "citations": {"type": "integer", "minimum": 0},
        "borrow_count": {"type": "integer", "minimum": 0},
        "skip_count": {"type": "integer", "minimum": 0},
    },
}


def benchmark_studies_corpus(
    studies_dir: str | Path,
    store_dir: str | Path,
    *,
    glob: str = "[0-1][0-9]-*.md",
) -> dict[str, Any]:
    """Run an end-to-end offline benchmark over real study reports."""
    store = ContextStore(store_dir)
    bundle_handle, file_handles = store.intern_directory(studies_dir, glob=glob)
    raw_corpus_bytes = bundle_handle.byte_length
    raw_corpus_lines = bundle_handle.line_count

    # 1. Bounded regex search & line slicing (keeping full corpus out of prompt).
    search_hits = store.search_regex(
        bundle_handle.handle,
        r"\b(BORROW|BUILD|SKIP)\b",
        context_lines=0,
        max_matches=25,
        max_chars=8_000,
    )
    slice_sample = store.slice_lines(bundle_handle.handle, start_line=1, line_count=20)

    # 2. Deterministic offline extractor over per-file content handles.
    def _extract_report(
        prompt: FramePrompt,
        max_out: int,
        schema: Mapping[str, Any] | None,
        cancel_ev: threading.Event | None,
    ) -> RunnerResponse:
        del max_out, schema
        if cancel_ev is not None and cancel_ev.is_set():
            raise InterruptedError("cancelled")
        m_handle = re.search(r"handle=(context:[0-9a-f]{64})", prompt.task)
        m_name = re.search(r"report=([^\s]+)", prompt.task)
        assert m_handle and m_name
        body = store.read_verified(m_handle.group(1))
        h_match = _HEADING_RE.search(body)
        title = h_match.group(1).strip() if h_match else m_name.group(1)
        citations = len(set(_FILE_CITE_RE.findall(body)))
        verdicts = [v.upper() for v in _VERDICT_ROW_RE.findall(body)]
        borrow_cnt = sum(1 for v in verdicts if v in ("BORROW", "BUILD"))
        skip_cnt = sum(1 for v in verdicts if v == "SKIP")
        result_obj = {
            "report": m_name.group(1),
            "title": title,
            "lines": body.count("\n") + 1,
            "bytes": len(body.encode("utf-8")),
            "citations": citations,
            "borrow_count": borrow_cnt,
            "skip_count": skip_cnt,
        }
        out_text = json.dumps(result_obj, ensure_ascii=False)
        # Simulate shared-prefix cache hit (shared_context cached, task uncached).
        prompt_chars = len(prompt.render_combined())
        cached_chars = len(prompt.shared_context)
        in_tok = max(1, prompt_chars // 4)
        cached_tok = min(in_tok, cached_chars // 4)
        out_tok = max(1, len(out_text) // 4)
        return RunnerResponse(
            text=out_text,
            usage={
                "input_tokens": in_tok,
                "cached_input_tokens": cached_tok,
                "output_tokens": out_tok,
                "total_tokens": in_tok + out_tok,
            },
            model="offline-report-extractor",
        )

    tasks = [
        FrameTask(
            task_id=Path(h.origin).name,
            task=f"Extract report summary metadata for report={Path(h.origin).name} handle={h.handle}",
            views=[
                ViewSpec(
                    label="header-slice",
                    handle=h.handle,
                    origin=Path(h.origin).name,
                    start_line=1,
                    line_count=15,
                )
            ],
            schema=BENCHMARK_SCHEMA,
        )
        for h in file_handles
    ]

    budget = BudgetView.create(calls=32, tokens=200_000, depth=1)
    map_res = map_tasks(
        tasks,
        runner=OfflineCallableRunner(_extract_report),
        budget=budget,
        store=store,
        max_workers=4,
    )

    # Measure prompt bytes sent into frames vs raw corpus bytes.
    prompt_bytes_sent = sum(
        len(store.slice_lines(h.handle, start_line=1, line_count=15)["text"].encode("utf-8"))
        for h in file_handles
    )

    # 3. Demonstrate partial-failure preservation (inject 1 failing sibling out of N).
    def _flaky_extract(
        prompt: FramePrompt,
        max_out: int,
        schema: Mapping[str, Any] | None,
        cancel_ev: threading.Event | None,
    ) -> RunnerResponse:
        if "05-" in prompt.task:
            raise RuntimeError("Simulated provider 503 on report 05")
        return _extract_report(prompt, max_out, schema, cancel_ev)

    partial_res = map_tasks(
        tasks,
        runner=OfflineCallableRunner(_flaky_extract),
        budget=BudgetView.create(calls=32, tokens=200_000, depth=1),
        store=store,
        max_workers=4,
    )

    # 4. Demonstrate as_completed early stopping (stop after 3 ok results).
    early_res = map_tasks(
        tasks,
        runner=OfflineCallableRunner(_extract_report),
        budget=BudgetView.create(calls=32, tokens=200_000, depth=1),
        store=store,
        max_workers=2,
        stop_after_ok=3,
    )

    # 5. Demonstrate spillover archival on a full JSON-wrapped corpus payload.
    json_tool_payload = json.dumps(
        {
            "exit_code": 0,
            "tool": "corpus_dump",
            "report_count": len(file_handles),
            "stdout": store.read_verified(bundle_handle.handle),
            "files": [Path(h.origin).name for h in file_handles],
        }
    )
    spill_res = spillover.spill_if_oversized(
        json_tool_payload,
        archive_dir=store.spillover_dir,
        max_inline_chars=12_000,
        preview_chars=2_000,
        prefix="studies_corpus",
    )
    paged_check = (
        spillover.read_archive_page(spill_res.archive_path, start_line=1, line_count=15)
        if spill_res.archive_path
        else None
    )

    return {
        "corpus": {
            "files": len(file_handles),
            "bundle_handle": bundle_handle.handle,
            "raw_bytes": raw_corpus_bytes,
            "raw_lines": raw_corpus_lines,
            "prompt_slice_bytes": prompt_bytes_sent,
            "prompt_byte_reduction_pct": round(
                (1.0 - (prompt_bytes_sent / max(1, raw_corpus_bytes))) * 100.0, 2
            ),
        },
        "search_regex": {
            "total_matches": search_hits["total_matches"],
            "returned_matches": search_hits["returned_matches"],
            "truncated": search_hits["truncated"],
        },
        "slice_sample_lines": slice_sample["end_line"] - slice_sample["start_line"] + 1,
        "full_map": {
            "counts": map_res.counts,
            "budget": map_res.budget_snapshot,
            "reports": [r.value for r in map_res.results if r.status == "ok"],
        },
        "partial_failure_run": {
            "counts": partial_res.counts,
            "failed_ids": [r.task_id for r in partial_res.results if r.status != "ok"],
        },
        "early_stop_run": {
            "stopped_early": early_res.stopped_early,
            "counts": early_res.counts,
            "calls_spent": early_res.budget_snapshot["calls_spent"],
        },
        "spillover": {
            "spilled": spill_res.spilled,
            "unwrapped": spill_res.unwrapped,
            "original_bytes": spill_res.original_bytes,
            "inline_bytes": spill_res.inline_bytes,
            "saved_bytes": spill_res.saved_bytes,
            "reduction_pct": round(
                (spill_res.saved_bytes / max(1, spill_res.original_bytes)) * 100.0, 2
            ),
            "archive_path": str(spill_res.archive_path) if spill_res.archive_path else None,
            "marker_present": spillover.has_spillover_marker(spill_res.inline_text),
            "paged_total_lines": paged_check["total_lines"] if paged_check else 0,
        },
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rlm_lite",
        description="Content-addressed external context store & bounded parallel RLM runner.",
    )
    parser.add_argument(
        "--store-dir",
        default=os.environ.get("RLM_STORE_DIR", "/tank/work/tmp/rlm-lite-store"),
        help="Directory for content-addressed context objects, traces, and spillover",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_intern = sub.add_parser("intern", help="Intern a file or directory into context:<sha256>")
    p_intern.add_argument("path", help="File or directory to intern")
    p_intern.add_argument("--glob", default="*.md", help="Glob when path is a directory")
    p_intern.add_argument("--recursive", action="store_true")

    p_slice = sub.add_parser("slice", help="Read a bounded line window from context:<sha256>")
    p_slice.add_argument("handle")
    p_slice.add_argument("--start-line", type=int, default=1)
    p_slice.add_argument("--line-count", type=int, default=200)
    p_slice.add_argument("--max-chars", type=int, default=MAX_SLICE_CHARS)

    p_search = sub.add_parser("search", help="Bounded regex search over context:<sha256>")
    p_search.add_argument("handle")
    p_search.add_argument("pattern")
    p_search.add_argument("--context-lines", type=int, default=1)
    p_search.add_argument("--max-matches", type=int, default=50)
    p_search.add_argument("-i", "--ignore-case", action="store_true")

    p_index = sub.add_parser("index", help="List stored context handles newest-first")
    p_index.add_argument("--limit", type=int, default=40)

    p_bench = sub.add_parser("benchmark", help="Run offline field benchmark over a markdown corpus")
    p_bench.add_argument("studies_dir", help="Directory containing study markdown files")
    p_bench.add_argument("--glob", default="[0-1][0-9]-*.md")

    args = parser.parse_args(argv)
    store = ContextStore(args.store_dir)

    if args.cmd == "intern":
        target = Path(args.path)
        if target.is_dir():
            bundle, files = store.intern_directory(target, glob=args.glob, recursive=args.recursive)
            print(
                json.dumps(
                    {
                        "bundle_handle": bundle.handle,
                        "byte_length": bundle.byte_length,
                        "line_count": bundle.line_count,
                        "files": [{"origin": f.origin, "handle": f.handle, "bytes": f.byte_length} for f in files],
                    },
                    indent=2,
                )
            )
        else:
            h = store.intern_file(target)
            print(
                json.dumps(
                    {
                        "handle": h.handle,
                        "origin": h.origin,
                        "byte_length": h.byte_length,
                        "line_count": h.line_count,
                    },
                    indent=2,
                )
            )
        return 0

    if args.cmd == "slice":
        res = store.slice_lines(
            args.handle,
            start_line=args.start_line,
            line_count=args.line_count,
            max_chars=args.max_chars,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "search":
        res = store.search_regex(
            args.handle,
            args.pattern,
            context_lines=args.context_lines,
            max_matches=args.max_matches,
            ignore_case=args.ignore_case,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "index":
        print(json.dumps(store.index(limit=args.limit), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "benchmark":
        summary = benchmark_studies_corpus(args.studies_dir, args.store_dir, glob=args.glob)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
