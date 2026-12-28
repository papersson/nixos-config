#!/usr/bin/env python3
"""Unit tests for cache_audit.py (Claude/Codex/Generic parsing, cliffs, privacy)."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cache_audit


def _claude_row(
    *,
    req_id: str,
    ts: str,
    model: str,
    inp: int,
    cache_read: int,
    cache_write: int,
    out: int = 200,
    sidechain: bool = False,
    canary: str = "SUPER_SECRET_USER_PROSE_CANARY_999",
) -> dict:
    return {
        "type": "assistant",
        "sessionId": "sess-1",
        "requestId": req_id,
        "timestamp": ts,
        "isSidechain": sidechain,
        "message": {
            "id": f"msg_{req_id}",
            "model": model,
            "content": [{"type": "text", "text": canary}],
            "usage": {
                "input_tokens": inp,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_write,
                "output_tokens": out,
            },
        },
    }


class TestCacheAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test-cache-audit-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        # Ensure any chmod 000 test file can be cleaned up.
        for p in self.tmp.rglob("*"):
            try:
                p.chmod(0o700 if p.is_dir() else 0o600)
            except OSError:
                pass
        self._tmp.cleanup()

    def _write_jsonl(self, name: str, rows: list[dict | str]) -> Path:
        p = self.tmp / name
        with p.open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write((r if isinstance(r, str) else json.dumps(r)) + "\n")
        return p

    def test_claude_dedup_sidechain_isolation_and_large_model_switch(self) -> None:
        rows = [
            # Duplicate content-block rows for req-1 (must deduplicate to 1 request)
            _claude_row(req_id="r1", ts="2026-12-28T10:00:00Z", model="claude-opus-5-6", inp=5, cache_read=110_000, cache_write=10_000, out=50),
            _claude_row(req_id="r1", ts="2026-12-28T10:00:01Z", model="claude-opus-5-6", inp=5, cache_read=110_000, cache_write=10_000, out=300),
            # Synthetic row must be ignored
            _claude_row(req_id="rsyn", ts="2026-12-28T10:00:05Z", model="<synthetic>", inp=0, cache_read=0, cache_write=0, out=0),
            # Sidechain call with tiny prompt must NOT trigger a main-chain cliff
            _claude_row(req_id="rside", ts="2026-12-28T10:00:06Z", model="claude-haiku-4-5", inp=100, cache_read=0, cache_write=500, sidechain=True),
            # Mid-session switch at 120,005 context tokens (>=100K)!
            _claude_row(req_id="r2", ts="2026-12-28T10:00:20Z", model="claude-sonnet-5-5", inp=5, cache_read=0, cache_write=122_000, out=150),
        ]
        f = self._write_jsonl("claude.jsonl", rows)
        rep = cache_audit.audit_files([f])

        t = rep["totals"]
        self.assertEqual(t["requests"], 2)
        self.assertEqual(t["sidechain_requests_skipped"], 1)
        self.assertEqual(t["large_model_switches_ge_threshold"], 1)
        self.assertEqual(t["small_model_switches_lt_threshold"], 0)
        self.assertEqual(rep["busts_by_cause"]["model_changed"]["count"], 1)
        self.assertEqual(rep["busts_by_cause"]["model_changed"]["lost_cache_tokens"], 110_000)
        self.assertEqual(rep["busts_by_cause"]["model_changed"]["estimated_wasted_prefill_tokens"], 110_000)

        sw = rep["large_model_switches"][0]
        self.assertEqual(sw["from_model"], "claude-opus-5-6")
        self.assertEqual(sw["to_model"], "claude-sonnet-5-5")
        self.assertEqual(sw["context_tokens"], 120_005)
        self.assertEqual(sw["timestamp"], "2026-12-28T10:00:20Z")

        # Strict privacy guarantee: zero transcript text anywhere in JSON or human output!
        self.assertNotIn("SUPER_SECRET_USER_PROSE_CANARY_999", json.dumps(rep))
        self.assertNotIn("SUPER_SECRET_USER_PROSE_CANARY_999", cache_audit._format_human(rep))

    def test_unexplained_bust_idle_expiry_compaction_and_wire_prefix(self) -> None:
        rows = [
            # Turn 1: warm baseline 80k cached
            {"timestamp": "2026-12-28T10:00:00Z", "model": "m1", "prefix_hash": "aaa", "usage_style": "anthropic",
             "usage": {"input_tokens": 10, "cache_read_input_tokens": 80_000, "cache_creation_input_tokens": 5_000, "output_tokens": 100}},
            # Turn 2: 20s later, SAME model, SAME prefix_hash, prompt grew (88k), yet cache_read dropped to 5k -> unexplained_prefix_bust!
            {"timestamp": "2026-12-28T10:00:20Z", "model": "m1", "prefix_hash": "aaa", "usage_style": "anthropic",
             "usage": {"input_tokens": 3_000, "cache_read_input_tokens": 5_000, "cache_creation_input_tokens": 80_000, "output_tokens": 100}},
            # Turn 3: recovered to 88k cached
            {"timestamp": "2026-12-28T10:00:40Z", "model": "m1", "prefix_hash": "aaa", "usage_style": "anthropic",
             "usage": {"input_tokens": 10, "cache_read_input_tokens": 88_000, "cache_creation_input_tokens": 2_000, "output_tokens": 100}},
            # Turn 4: wire prefix_hash changed -> wire_prefix_changed!
            {"timestamp": "2026-12-28T10:01:00Z", "model": "m1", "prefix_hash": "bbb", "usage_style": "anthropic",
             "usage": {"input_tokens": 10, "cache_read_input_tokens": 10_000, "cache_creation_input_tokens": 82_000, "output_tokens": 100}},
            # Turn 5: warm again at 92k
            {"timestamp": "2026-12-28T10:01:20Z", "model": "m1", "prefix_hash": "bbb", "usage_style": "anthropic",
             "usage": {"input_tokens": 10, "cache_read_input_tokens": 92_000, "cache_creation_input_tokens": 1_000, "output_tokens": 100}},
            # Turn 6: 10 minutes idle (>300s) -> idle_ttl_expired!
            {"timestamp": "2026-12-28T10:11:20Z", "model": "m1", "prefix_hash": "bbb", "usage_style": "anthropic",
             "usage": {"input_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 94_000, "output_tokens": 100}},
            # Turn 7: warm at 94k
            {"timestamp": "2026-12-28T10:11:40Z", "model": "m1", "prefix_hash": "bbb", "usage_style": "anthropic",
             "usage": {"input_tokens": 10, "cache_read_input_tokens": 94_000, "cache_creation_input_tokens": 1_000, "output_tokens": 100}},
            # Turn 8: compaction shrinks total prompt from 95k -> 25k -> context_compacted_or_shrank (0 wasted!)
            {"timestamp": "2026-12-28T10:12:00Z", "model": "m1", "prefix_hash": "bbb", "usage_style": "anthropic",
             "usage": {"input_tokens": 10, "cache_read_input_tokens": 15_000, "cache_creation_input_tokens": 10_000, "output_tokens": 100}},
        ]
        f = self._write_jsonl("causes.jsonl", rows)
        rep = cache_audit.audit_files([f])

        bc = rep["busts_by_cause"]
        self.assertEqual(bc["unexplained_prefix_bust"]["count"], 1)
        self.assertEqual(bc["unexplained_prefix_bust"]["estimated_wasted_prefill_tokens"], 75_000)
        self.assertEqual(bc["wire_prefix_changed"]["count"], 1)
        self.assertEqual(bc["wire_prefix_changed"]["estimated_wasted_prefill_tokens"], 78_000)
        self.assertEqual(bc["idle_ttl_expired"]["count"], 1)
        self.assertEqual(bc["context_compacted_or_shrank"]["count"], 1)
        self.assertEqual(bc["context_compacted_or_shrank"]["estimated_wasted_prefill_tokens"], 0)
        self.assertEqual(rep["totals"]["total_cache_busts"], 4)
        self.assertEqual(rep["totals"]["total_non_compaction_busts"], 3)

    def test_stall_detection(self) -> None:
        rows = [
            {"timestamp": "2026-12-28T10:00:00Z", "model": "m1", "usage_style": "openai",
             "usage": {"input_tokens": 30_000, "cached_input_tokens": 20_000, "output_tokens": 100}},
            {"timestamp": "2026-12-28T10:00:15Z", "model": "m1", "usage_style": "openai",
             "usage": {"input_tokens": 38_000, "cached_input_tokens": 20_000, "output_tokens": 100}},
            {"timestamp": "2026-12-28T10:00:30Z", "model": "m1", "usage_style": "openai",
             "usage": {"input_tokens": 46_000, "cached_input_tokens": 20_000, "output_tokens": 100}},
            {"timestamp": "2026-12-28T10:00:45Z", "model": "m1", "usage_style": "openai",
             "usage": {"input_tokens": 54_000, "cached_input_tokens": 20_000, "output_tokens": 100}},
        ]
        f = self._write_jsonl("stall.jsonl", rows)
        rep = cache_audit.audit_files([f])
        self.assertEqual(rep["totals"]["total_stalls"], 1)
        self.assertEqual(rep["stall_samples"][0]["prompt_growth_tokens"], 24_000)

    def test_codex_format_parsing_and_total_dedup(self) -> None:
        rows = [
            {"type": "turn_context", "timestamp": "2026-12-28T11:00:00Z", "payload": {"model": "gpt-6.3-astra"}},
            {"type": "event_msg", "timestamp": "2026-12-28T11:00:05Z", "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 50_000, "cached_input_tokens": 45_000, "cache_write_input_tokens": 0, "output_tokens": 200},
                    "total_token_usage": {"total_tokens": 50_200},
                },
            }},
            # Duplicate heartbeat with same cumulative total_tokens -> must be deduplicated!
            {"type": "event_msg", "timestamp": "2026-12-28T11:00:06Z", "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 50_000, "cached_input_tokens": 45_000, "cache_write_input_tokens": 0, "output_tokens": 200},
                    "total_token_usage": {"total_tokens": 50_200},
                },
            }},
            {"type": "event_msg", "timestamp": "2026-12-28T11:00:20Z", "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 55_000, "cached_input_tokens": 50_000, "cache_write_input_tokens": 0, "output_tokens": 300},
                    "total_token_usage": {"total_tokens": 105_500},
                },
            }},
        ]
        f = self._write_jsonl("rollout-codex.jsonl", rows)
        rep = cache_audit.audit_files([f])
        self.assertEqual(rep["formats_seen"], {"codex": 1})
        self.assertEqual(rep["totals"]["requests"], 2)
        self.assertEqual(rep["totals"]["total_prompt_tokens"], 105_000)
        self.assertEqual(rep["totals"]["total_cache_read_tokens"], 95_000)
        self.assertAlmostEqual(rep["cache_hit_rate_pct"], 90.48, places=2)

    def test_handles_missing_unreadable_and_malformed_cleanly(self) -> None:
        bad = self._write_jsonl("corrupt.jsonl", ["{not valid json", "12345", ""])
        unreadable = self.tmp / "unreadable.jsonl"
        unreadable.write_text("{}\n", encoding="utf-8")
        unreadable.chmod(0)

        rep = cache_audit.audit_files([self.tmp / "does-not-exist", bad, unreadable])
        self.assertEqual(rep["path_errors"], 1)
        self.assertEqual(rep["totals"]["malformed_lines"], 2)
        # On non-root Linux, chmod 000 triggers PermissionError -> unreadable_files == 1
        if os.geteuid() != 0:
            self.assertEqual(rep["totals"]["unreadable_files"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
