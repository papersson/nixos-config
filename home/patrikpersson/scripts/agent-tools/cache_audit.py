#!/usr/bin/env python3
"""Read-only, aggregate-only prompt-cache & mid-session model-switch auditor.

Distilled from:
  - Hermes Agent ``hermes_cli/model_selection_guards.py:85-134``
    (``_context_cache_guard``, mid-session model switch at >=100K context tokens).
  - Autolith ``src/application/prompt-cache.lisp:1-343``
    (``:shrunk`` loss-reference tracking, ``:stalled`` non-advancing growth detection,
    strict separation of observational causes from wire truth).

Privacy guarantee:
  Reads ONLY numeric token usage counters, model names, ISO timestamps, chain/request
  IDs, and optional wire ``prefix_hash`` fields. NEVER reads, stores, or emits
  message content, prompts, tool arguments, or raw transcript text.

Zero external dependencies — Python 3.11+ stdlib only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

DEFAULT_SWITCH_THRESHOLD = 100_000   # Hermes DEFAULT_CONTEXT_CACHE_SWITCH_THRESHOLD
DEFAULT_TTL_SECONDS = 300.0          # 5-minute prompt cache baseline TTL
DEFAULT_LONG_TTL_SECONDS = 3600.0    # 1-hour extended cache tier
DEFAULT_MIN_BASELINE_TOKENS = 10_000 # Ignore tiny startup turns for cliff alerts
DEFAULT_MIN_DROP_TOKENS = 4_096      # Minimum absolute cache_read drop for a cliff
DEFAULT_MIN_DROP_RATIO = 0.25        # Minimum fractional drop (>=25% of baseline)
DEFAULT_STALL_GROWTH_TOKENS = 16_384 # Prompt growth behind flat cache_read
DEFAULT_STALL_MIN_STEPS = 3          # Consecutive non-advancing warm turns
COMPACTION_SHRINK_RATIO = 0.85       # Prompt drop >=15% indicates compaction/rewind


@dataclass(frozen=True)
class UsageTurn:
    """One deduplicated provider request's numeric usage metadata (zero text)."""

    chain_id: str
    seq: int
    timestamp: str | None
    epoch_s: float | None
    model: str
    total_prompt_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    uncached_input_tokens: int
    output_tokens: int
    prefix_hash: str | None = None
    source_format: str = "generic"


def _parse_iso_epoch(ts: Any) -> tuple[str | None, float | None]:
    if not isinstance(ts, str) or not ts.strip():
        return None, None
    s = ts.strip()
    try:
        normalized = s[:-1] + "+00:00" if s.endswith("Z") else s
        parsed = dt.datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return s, parsed.timestamp()
    except ValueError:
        return s, None


def _nonneg_int(mapping: Mapping[str, Any], *keys: str) -> int | None:
    for k in keys:
        v = mapping.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            return v
    return None


def _anon_session_id(path: Path) -> str:
    return hashlib.sha256(str(path).encode("utf-8", errors="surrogateescape")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Multi-format JSONL parsers (Claude Code, Codex, Generic/T3)
# ---------------------------------------------------------------------------

def parse_session_jsonl(path: Path) -> tuple[list[UsageTurn], int, str]:
    """Parse one session JSONL file into deduplicated UsageTurns.

    Returns ``(turns, malformed_lines, detected_format)``.
    Raises ``OSError`` if the file cannot be opened/read.
    """
    malformed = 0
    detected_format = "unknown"

    # Claude Code deduplication: multiple content blocks share one requestId/message.id.
    claude_order: list[tuple[str, str]] = []
    claude_by_key: dict[tuple[str, str], UsageTurn] = {}

    # Codex state: model comes from turn_context; token_count rows track cumulative total.
    codex_model: str = "unknown"
    codex_last_cum_total: int | None = None
    codex_turns: list[UsageTurn] = []

    # Generic/T3 rows.
    generic_turns: list[UsageTurn] = []

    seq = 0
    with path.open("rb") as fh:
        for raw_bytes in fh:
            stripped_b = raw_bytes.strip()
            if not stripped_b:
                continue
            # C-speed prefilter: skip huge non-usage JSON objects (e.g. Claude Code
            # multi-MB api-request-blob / user / attachment lines) without UTF-8
            # decoding or json.loads, while still flagging corrupt/non-object lines.
            if stripped_b.startswith(b'{"') and stripped_b.endswith(b"}"):
                head = stripped_b[:256]
                if (
                    b'"type":"api-request-blob"' in head
                    or b'"type": "api-request-blob"' in head
                    or b'"type":"response_item"' in head
                    or b'"type": "response_item"' in head
                    or (
                        b'"usage"' not in stripped_b
                        and b'"token_count"' not in stripped_b
                        and b'"turn_context"' not in stripped_b
                    )
                ):
                    continue
            try:
                obj = json.loads(stripped_b.decode("utf-8", errors="replace"))
            except ValueError:
                malformed += 1
                continue
            if not isinstance(obj, dict):
                malformed += 1
                continue

            top_type = obj.get("type")

            # --- Format 1: Claude Code JSONL (~/.claude/projects/*/*.jsonl) ---
            msg = obj.get("message")
            if (
                top_type == "assistant"
                and isinstance(msg, dict)
                and isinstance(msg.get("usage"), dict)
            ):
                model = str(msg.get("model") or "").strip()
                if not model or model == "<synthetic>":
                    continue
                usage = msg["usage"]
                uncached = _nonneg_int(usage, "input_tokens")
                if uncached is None:
                    continue
                detected_format = "claude_code"
                cache_read = _nonneg_int(usage, "cache_read_input_tokens") or 0
                cache_write = _nonneg_int(usage, "cache_creation_input_tokens") or 0
                output = _nonneg_int(usage, "output_tokens") or 0
                total_prompt = uncached + cache_read + cache_write

                is_sidechain = bool(obj.get("isSidechain"))
                sess = str(obj.get("sessionId") or "main")
                chain_id = f"{sess}:{'sidechain' if is_sidechain else 'main'}"
                req_key_raw = obj.get("requestId") or msg.get("id") or f"line-{seq}"
                dedup_key = (chain_id, str(req_key_raw))
                ts_str, epoch_s = _parse_iso_epoch(obj.get("timestamp"))

                seq += 1
                turn = UsageTurn(
                    chain_id=chain_id,
                    seq=seq,
                    timestamp=ts_str,
                    epoch_s=epoch_s,
                    model=model,
                    total_prompt_tokens=total_prompt,
                    cache_read_tokens=cache_read,
                    cache_write_tokens=cache_write,
                    uncached_input_tokens=uncached,
                    output_tokens=output,
                    prefix_hash=str(obj["prefix_hash"]) if isinstance(obj.get("prefix_hash"), str) else None,
                    source_format="claude_code",
                )
                if dedup_key not in claude_by_key:
                    claude_order.append(dedup_key)
                # Keep latest block snapshot (typically highest output_tokens).
                prev = claude_by_key.get(dedup_key)
                if prev is None or turn.output_tokens >= prev.output_tokens:
                    claude_by_key[dedup_key] = turn
                continue

            # --- Format 2: Codex JSONL (~/.codex/sessions/**/rollout-*.jsonl) ---
            payload = obj.get("payload")
            if isinstance(payload, dict):
                if top_type == "turn_context" and isinstance(payload.get("model"), str):
                    codex_model = payload["model"].strip() or codex_model
                    detected_format = "codex"
                    continue
                if top_type == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info")
                    if isinstance(info, dict) and isinstance(info.get("last_token_usage"), dict):
                        detected_format = "codex"
                        tot_info = info.get("total_token_usage")
                        cum_total = (
                            _nonneg_int(tot_info, "total_tokens")
                            if isinstance(tot_info, dict)
                            else None
                        )
                        if cum_total is not None and cum_total == codex_last_cum_total:
                            continue
                        codex_last_cum_total = cum_total

                        lu = info["last_token_usage"]
                        inp = _nonneg_int(lu, "input_tokens")
                        if inp is None:
                            continue
                        cache_read = _nonneg_int(lu, "cached_input_tokens", "cache_read_input_tokens") or 0
                        cache_write = _nonneg_int(lu, "cache_write_input_tokens", "cache_creation_input_tokens") or 0
                        output = _nonneg_int(lu, "output_tokens") or 0
                        uncached = max(0, inp - cache_read - cache_write)
                        ts_str, epoch_s = _parse_iso_epoch(obj.get("timestamp"))
                        seq += 1
                        codex_turns.append(
                            UsageTurn(
                                chain_id="codex:main",
                                seq=seq,
                                timestamp=ts_str,
                                epoch_s=epoch_s,
                                model=codex_model,
                                total_prompt_tokens=inp,
                                cache_read_tokens=cache_read,
                                cache_write_tokens=cache_write,
                                uncached_input_tokens=uncached,
                                output_tokens=output,
                                prefix_hash=str(payload["prefix_hash"]) if isinstance(payload.get("prefix_hash"), str) else None,
                                source_format="codex",
                            )
                        )
                    continue

            # --- Format 3: Generic / T3 normalized JSONL ---
            if isinstance(obj.get("usage"), dict) and obj.get("model"):
                usage = obj["usage"]
                inp = _nonneg_int(usage, "input_tokens", "prompt_tokens")
                if inp is None:
                    continue
                detected_format = "generic"
                cache_read = _nonneg_int(usage, "cache_read_input_tokens", "cached_input_tokens") or 0
                cache_write = _nonneg_int(usage, "cache_creation_input_tokens", "cache_write_input_tokens") or 0
                output = _nonneg_int(usage, "output_tokens", "completion_tokens") or 0
                style = str(obj.get("usage_style") or "").lower()
                if not style:
                    # Infer Anthropic vs OpenAI style cleanly when unspecified.
                    style = "anthropic" if "cache_read_input_tokens" in usage else "openai"
                if style == "anthropic":
                    uncached = inp
                    total_prompt = inp + cache_read + cache_write
                else:
                    total_prompt = inp
                    uncached = max(0, inp - cache_read - cache_write)
                ts_str, epoch_s = _parse_iso_epoch(obj.get("timestamp"))
                chain_id = str(obj.get("chain_id") or obj.get("sessionId") or "main")
                seq += 1
                generic_turns.append(
                    UsageTurn(
                        chain_id=chain_id,
                        seq=seq,
                        timestamp=ts_str,
                        epoch_s=epoch_s,
                        model=str(obj["model"]).strip(),
                        total_prompt_tokens=total_prompt,
                        cache_read_tokens=cache_read,
                        cache_write_tokens=cache_write,
                        uncached_input_tokens=uncached,
                        output_tokens=output,
                        prefix_hash=str(obj["prefix_hash"]) if isinstance(obj.get("prefix_hash"), str) else None,
                        source_format="generic",
                    )
                )

    if claude_order:
        return [claude_by_key[k] for k in claude_order], malformed, "claude_code"
    if codex_turns:
        return codex_turns, malformed, "codex"
    return generic_turns, malformed, detected_format


# ---------------------------------------------------------------------------
# Audit Engine (Hermes >=100K Switch Guard + Autolith Shrunk/Stalled Cliffs)
# ---------------------------------------------------------------------------

@dataclass
class AuditConfig:
    switch_threshold: int = DEFAULT_SWITCH_THRESHOLD
    ttl_seconds: float = DEFAULT_TTL_SECONDS
    long_ttl_seconds: float = DEFAULT_LONG_TTL_SECONDS
    min_baseline_tokens: int = DEFAULT_MIN_BASELINE_TOKENS
    min_drop_tokens: int = DEFAULT_MIN_DROP_TOKENS
    min_drop_ratio: float = DEFAULT_MIN_DROP_RATIO
    stall_growth_tokens: int = DEFAULT_STALL_GROWTH_TOKENS
    stall_min_steps: int = DEFAULT_STALL_MIN_STEPS
    include_sidechains: bool = False
    include_paths: bool = False


def audit_turns(
    turns: Sequence[UsageTurn],
    *,
    session_id: str,
    config: AuditConfig,
) -> dict[str, Any]:
    """Analyze deduplicated UsageTurns for switches, cache cliffs, and stalls."""
    chains: dict[str, list[UsageTurn]] = {}
    sidechain_requests_skipped = 0
    for t in turns:
        if (not config.include_sidechains) and t.chain_id.endswith(":sidechain"):
            sidechain_requests_skipped += 1
            continue
        chains.setdefault(t.chain_id, []).append(t)

    total_requests = 0
    total_prompt = 0
    total_cache_read = 0
    total_cache_write = 0
    total_uncached = 0
    total_output = 0

    models_seen: dict[str, int] = {}
    large_switches: list[dict[str, Any]] = []
    small_switch_count = 0
    busts_by_cause: dict[str, dict[str, int]] = {
        "model_changed": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
        "wire_prefix_changed": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
        "idle_ttl_expired": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
        "idle_gt_1h": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
        "context_compacted_or_shrank": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
        "unexplained_prefix_bust": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
    }
    bust_events: list[dict[str, Any]] = []
    stall_events: list[dict[str, Any]] = []

    for chain_id, chain_turns in chains.items():
        prev: UsageTurn | None = None
        loss_ref_cached: int | None = None
        stall_anchor_prompt: int | None = None
        stall_anchor_cached: int | None = None
        stall_steps = 0

        for cur in chain_turns:
            total_requests += 1
            total_prompt += cur.total_prompt_tokens
            total_cache_read += cur.cache_read_tokens
            total_cache_write += cur.cache_write_tokens
            total_uncached += cur.uncached_input_tokens
            total_output += cur.output_tokens
            models_seen[cur.model] = models_seen.get(cur.model, 0) + 1

            if prev is None:
                prev = cur
                loss_ref_cached = cur.cache_read_tokens
                stall_anchor_prompt = cur.total_prompt_tokens
                stall_anchor_cached = cur.cache_read_tokens
                stall_steps = 0
                continue

            idle_s: float | None = None
            if prev.epoch_s is not None and cur.epoch_s is not None:
                idle_s = max(0.0, cur.epoch_s - prev.epoch_s)

            model_changed = cur.model != prev.model
            prefix_changed = (
                prev.prefix_hash is not None
                and cur.prefix_hash is not None
                and cur.prefix_hash != prev.prefix_hash
            )
            shrank = (
                prev.total_prompt_tokens > 0
                and cur.total_prompt_tokens < int(prev.total_prompt_tokens * COMPACTION_SHRINK_RATIO)
            )

            # 1. Hermes _context_cache_guard: mid-session model switch detection.
            if model_changed:
                est_waste = max(
                    0,
                    min(
                        max(0, prev.cache_read_tokens - cur.cache_read_tokens)
                        if prev.cache_read_tokens > cur.cache_read_tokens
                        else prev.total_prompt_tokens,
                        cur.uncached_input_tokens + cur.cache_write_tokens,
                    ),
                )
                if prev.total_prompt_tokens >= config.switch_threshold:
                    large_switches.append(
                        {
                            "session_id": session_id,
                            "timestamp": cur.timestamp,
                            "from_model": prev.model,
                            "to_model": cur.model,
                            "context_tokens": prev.total_prompt_tokens,
                            "prev_cache_read": prev.cache_read_tokens,
                            "curr_cache_read": cur.cache_read_tokens,
                            "estimated_wasted_prefill_tokens": est_waste,
                        }
                    )
                else:
                    small_switch_count += 1

            # 2. Autolith :shrunk cache-cliff detection (using accumulated loss reference).
            ref_cached = loss_ref_cached if loss_ref_cached is not None else prev.cache_read_tokens
            lost = max(0, ref_cached - cur.cache_read_tokens)
            drop_threshold = max(
                config.min_drop_tokens,
                int(ref_cached * config.min_drop_ratio),
            )
            bust_detected = (
                ref_cached >= config.min_baseline_tokens
                and cur.cache_read_tokens < ref_cached
                and lost >= drop_threshold
            )

            if bust_detected:
                if model_changed:
                    cause = "model_changed"
                elif prefix_changed:
                    cause = "wire_prefix_changed"
                elif idle_s is not None and idle_s > config.long_ttl_seconds:
                    cause = "idle_gt_1h"
                elif idle_s is not None and idle_s > config.ttl_seconds:
                    cause = "idle_ttl_expired"
                elif shrank:
                    cause = "context_compacted_or_shrank"
                else:
                    cause = "unexplained_prefix_bust"

                # Compaction intentionally shrinks context; do not count compaction as wasted re-prefill.
                wasted = (
                    0
                    if cause == "context_compacted_or_shrank"
                    else min(lost, cur.uncached_input_tokens + cur.cache_write_tokens)
                )
                bucket = busts_by_cause[cause]
                bucket["count"] += 1
                bucket["lost_cache_tokens"] += lost
                bucket["estimated_wasted_prefill_tokens"] += wasted
                bust_events.append(
                    {
                        "session_id": session_id,
                        "timestamp": cur.timestamp,
                        "cause": cause,
                        "model": cur.model,
                        "prev_cache_read": ref_cached,
                        "curr_cache_read": cur.cache_read_tokens,
                        "lost_cache_tokens": lost,
                        "estimated_wasted_prefill_tokens": wasted,
                        "idle_seconds": round(idle_s, 1) if idle_s is not None else None,
                    }
                )
                # Reset references after reporting the bust.
                loss_ref_cached = cur.cache_read_tokens
                stall_anchor_prompt = cur.total_prompt_tokens
                stall_anchor_cached = cur.cache_read_tokens
                stall_steps = 0
            else:
                # Preserve high-water loss reference across consecutive non-advancing steps.
                if cur.cache_read_tokens > ref_cached:
                    loss_ref_cached = cur.cache_read_tokens
                    stall_anchor_prompt = cur.total_prompt_tokens
                    stall_anchor_cached = cur.cache_read_tokens
                    stall_steps = 0
                else:
                    # 3. Autolith :stalled cache detection (warm same-model growth without cache advance).
                    if (
                        not model_changed
                        and not shrank
                        and (idle_s is None or idle_s <= config.ttl_seconds)
                        and stall_anchor_prompt is not None
                        and stall_anchor_cached is not None
                    ):
                        stall_steps += 1
                        growth = cur.total_prompt_tokens - stall_anchor_prompt
                        if (
                            stall_steps >= config.stall_min_steps
                            and growth >= config.stall_growth_tokens
                        ):
                            stall_events.append(
                                {
                                    "session_id": session_id,
                                    "timestamp": cur.timestamp,
                                    "model": cur.model,
                                    "steps": stall_steps,
                                    "prompt_growth_tokens": growth,
                                    "stalled_cache_read_tokens": cur.cache_read_tokens,
                                }
                            )
                            stall_anchor_prompt = cur.total_prompt_tokens
                            stall_anchor_cached = cur.cache_read_tokens
                            stall_steps = 0
                    else:
                        stall_anchor_prompt = cur.total_prompt_tokens
                        stall_anchor_cached = cur.cache_read_tokens
                        stall_steps = 0

            prev = cur

    return {
        "session_id": session_id,
        "requests": total_requests,
        "sidechain_requests_skipped": sidechain_requests_skipped,
        "total_prompt_tokens": total_prompt,
        "total_cache_read_tokens": total_cache_read,
        "total_cache_write_tokens": total_cache_write,
        "total_uncached_input_tokens": total_uncached,
        "total_output_tokens": total_output,
        "models_seen": models_seen,
        "large_model_switches": large_switches,
        "small_model_switch_count": small_switch_count,
        "busts_by_cause": busts_by_cause,
        "bust_events": bust_events,
        "stall_events": stall_events,
    }


def collect_jsonl_files(
    targets: Sequence[str | Path],
    *,
    sample_recent: int | None = None,
) -> tuple[list[Path], list[str]]:
    """Expand files/directories into sorted JSONL paths, returning (files, missing_or_errors)."""
    found: list[Path] = []
    errors: list[str] = []

    for raw in targets:
        p = Path(raw).expanduser()
        if not p.exists():
            errors.append(f"missing:{p}")
            continue
        if p.is_file():
            found.append(p)
        elif p.is_dir():
            try:
                for dirpath, _dirnames, filenames in os.walk(p):
                    for fn in filenames:
                        if fn.endswith(".jsonl"):
                            found.append(Path(dirpath) / fn)
            except OSError as exc:
                errors.append(f"unreadable_dir:{exc.strerror or exc}")

    # Deduplicate and sort newest-first by mtime.
    unique: list[Path] = list(dict.fromkeys(found))
    sortable: list[tuple[float, Path]] = []
    for f in unique:
        try:
            sortable.append((f.stat().st_mtime, f))
        except OSError as exc:
            errors.append(f"stat_failed:{exc.strerror or exc}")
    sortable.sort(key=lambda pair: pair[0], reverse=True)
    ordered = [f for _, f in sortable]
    if sample_recent is not None and sample_recent > 0:
        ordered = ordered[:sample_recent]
    return ordered, errors


def audit_files(
    targets: Sequence[str | Path],
    *,
    config: AuditConfig | None = None,
    sample_recent: int | None = None,
) -> dict[str, Any]:
    """Run aggregate-only cache audit across one or more JSONL files/directories."""
    cfg = config or AuditConfig()
    files, path_errors = collect_jsonl_files(targets, sample_recent=sample_recent)

    totals = {
        "files_scanned": 0,
        "files_with_usage": 0,
        "unreadable_files": 0,
        "malformed_lines": 0,
        "requests": 0,
        "sidechain_requests_skipped": 0,
        "total_prompt_tokens": 0,
        "total_cache_read_tokens": 0,
        "total_cache_write_tokens": 0,
        "total_uncached_input_tokens": 0,
        "total_output_tokens": 0,
        "large_model_switches_ge_threshold": 0,
        "small_model_switches_lt_threshold": 0,
        "total_cache_busts": 0,
        "total_non_compaction_busts": 0,
        "total_stalls": 0,
        "estimated_wasted_prefill_tokens": 0,
    }
    formats_seen: dict[str, int] = {}
    models_seen: dict[str, int] = {}
    busts_by_cause: dict[str, dict[str, int]] = {
        "model_changed": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
        "wire_prefix_changed": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
        "idle_ttl_expired": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
        "idle_gt_1h": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
        "context_compacted_or_shrank": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
        "unexplained_prefix_bust": {"count": 0, "lost_cache_tokens": 0, "estimated_wasted_prefill_tokens": 0},
    }
    large_switches: list[dict[str, Any]] = []
    top_unexplained_busts: list[dict[str, Any]] = []
    stall_samples: list[dict[str, Any]] = []

    for fpath in files:
        totals["files_scanned"] += 1
        try:
            turns, malformed, fmt = parse_session_jsonl(fpath)
        except OSError:
            totals["unreadable_files"] += 1
            continue

        totals["malformed_lines"] += malformed
        if not turns:
            continue

        totals["files_with_usage"] += 1
        formats_seen[fmt] = formats_seen.get(fmt, 0) + 1
        sid = str(fpath) if cfg.include_paths else _anon_session_id(fpath)
        res = audit_turns(turns, session_id=sid, config=cfg)

        totals["requests"] += res["requests"]
        totals["sidechain_requests_skipped"] += res["sidechain_requests_skipped"]
        totals["total_prompt_tokens"] += res["total_prompt_tokens"]
        totals["total_cache_read_tokens"] += res["total_cache_read_tokens"]
        totals["total_cache_write_tokens"] += res["total_cache_write_tokens"]
        totals["total_uncached_input_tokens"] += res["total_uncached_input_tokens"]
        totals["total_output_tokens"] += res["total_output_tokens"]
        totals["small_model_switches_lt_threshold"] += res["small_model_switch_count"]

        for model, cnt in res["models_seen"].items():
            models_seen[model] = models_seen.get(model, 0) + cnt

        large_switches.extend(res["large_model_switches"])
        stall_samples.extend(res["stall_events"])

        for cause, stats in res["busts_by_cause"].items():
            dst = busts_by_cause[cause]
            dst["count"] += stats["count"]
            dst["lost_cache_tokens"] += stats["lost_cache_tokens"]
            dst["estimated_wasted_prefill_tokens"] += stats["estimated_wasted_prefill_tokens"]
            totals["total_cache_busts"] += stats["count"]
            if cause != "context_compacted_or_shrank":
                totals["total_non_compaction_busts"] += stats["count"]
                totals["estimated_wasted_prefill_tokens"] += stats["estimated_wasted_prefill_tokens"]

        for ev in res["bust_events"]:
            if ev["cause"] in ("unexplained_prefix_bust", "wire_prefix_changed", "model_changed"):
                top_unexplained_busts.append(ev)

    totals["large_model_switches_ge_threshold"] = len(large_switches)
    totals["total_stalls"] = len(stall_samples)

    hit_rate = (
        round((totals["total_cache_read_tokens"] / totals["total_prompt_tokens"]) * 100.0, 2)
        if totals["total_prompt_tokens"] > 0
        else 0.0
    )
    top_unexplained_busts.sort(key=lambda e: e["estimated_wasted_prefill_tokens"], reverse=True)

    return {
        "privacy": "aggregate_only_zero_transcript_text",
        "config": {
            "switch_threshold_tokens": cfg.switch_threshold,
            "ttl_seconds": cfg.ttl_seconds,
            "min_baseline_tokens": cfg.min_baseline_tokens,
            "min_drop_tokens": cfg.min_drop_tokens,
            "min_drop_ratio": cfg.min_drop_ratio,
        },
        "totals": totals,
        "cache_hit_rate_pct": hit_rate,
        "formats_seen": formats_seen,
        "models_seen": dict(sorted(models_seen.items(), key=lambda kv: kv[1], reverse=True)),
        "busts_by_cause": busts_by_cause,
        "large_model_switches": large_switches[:25],
        "top_actionable_busts": top_unexplained_busts[:15],
        "stall_samples": stall_samples[:15],
        "path_errors": len(path_errors),
    }


def _format_human(report: dict[str, Any]) -> str:
    t = report["totals"]
    lines = [
        "=== Prompt-Cache & Model-Switch Audit (aggregate-only, zero transcript text) ===",
        f"Files scanned: {t['files_scanned']} (with usage: {t['files_with_usage']}, "
        f"unreadable: {t['unreadable_files']}, malformed lines: {t['malformed_lines']})",
        f"Requests analyzed: {t['requests']:,} (sidechain skipped: {t['sidechain_requests_skipped']:,})",
        f"Overall cache hit rate: {report['cache_hit_rate_pct']:.2f}% "
        f"(cache_read={t['total_cache_read_tokens']:,} / prompt={t['total_prompt_tokens']:,})",
        f"  cache_write={t['total_cache_write_tokens']:,}  "
        f"uncached_input={t['total_uncached_input_tokens']:,}  output={t['total_output_tokens']:,}",
        f"Model switches: >=100K={t['large_model_switches_ge_threshold']}  "
        f"<100K={t['small_model_switches_lt_threshold']}",
        f"Cache cliffs: total={t['total_cache_busts']}  "
        f"non-compaction={t['total_non_compaction_busts']}  "
        f"stalls={t['total_stalls']}  "
        f"est_wasted_prefill={t['estimated_wasted_prefill_tokens']:,} tokens",
        "Bust breakdown by local observational cause:",
    ]
    for cause, stats in report["busts_by_cause"].items():
        if stats["count"] > 0:
            lines.append(
                f"  - {cause:28s}: count={stats['count']:4d}  "
                f"lost_cache={stats['lost_cache_tokens']:12,d}  "
                f"wasted_prefill={stats['estimated_wasted_prefill_tokens']:12,d}"
            )
    if report["large_model_switches"]:
        lines.append("Mid-session model switches >= threshold:")
        for sw in report["large_model_switches"][:10]:
            lines.append(
                f"  - {sw['timestamp']} [{sw['session_id']}] "
                f"{sw['from_model']} -> {sw['to_model']} at {sw['context_tokens']:,} tokens "
                f"(est_wasted={sw['estimated_wasted_prefill_tokens']:,})"
            )
    return "\n".join(lines)


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cache_audit",
        description="Read-only, aggregate-only prompt-cache bust and >=100K model-switch auditor.",
    )
    parser.add_argument(
        "paths",
        nargs="+",
        help="Session JSONL file(s) or directories (e.g. ~/.claude/projects ~/.codex/sessions)",
    )
    parser.add_argument("--sample", type=int, default=None, help="Inspect only N most recent JSONL files")
    parser.add_argument("--switch-threshold", type=int, default=DEFAULT_SWITCH_THRESHOLD)
    parser.add_argument("--ttl-seconds", type=float, default=DEFAULT_TTL_SECONDS)
    parser.add_argument("--min-baseline", type=int, default=DEFAULT_MIN_BASELINE_TOKENS)
    parser.add_argument("--min-drop", type=int, default=DEFAULT_MIN_DROP_TOKENS)
    parser.add_argument("--min-drop-ratio", type=float, default=DEFAULT_MIN_DROP_RATIO)
    parser.add_argument("--include-sidechains", action="store_true")
    parser.add_argument("--json", action="store_true", help="Emit aggregate JSON")

    args = parser.parse_args(argv)
    cfg = AuditConfig(
        switch_threshold=args.switch_threshold,
        ttl_seconds=args.ttl_seconds,
        min_baseline_tokens=args.min_baseline,
        min_drop_tokens=args.min_drop,
        min_drop_ratio=args.min_drop_ratio,
        include_sidechains=args.include_sidechains,
    )
    report = audit_files(args.paths, config=cfg, sample_recent=args.sample)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_format_human(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
