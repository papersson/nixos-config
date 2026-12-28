#!/usr/bin/env python3
"""Unit tests for cost_guard.py (exact Fraction math, SQLite + JSONL, CLI breaker)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cost_guard


class TestCostGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test-cost-guard-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_zero_float_drift_over_1000_micro_requests(self) -> None:
        """Classic IEEE-754 drift test: 1,000 * $0.0001 must equal exact Fraction(1, 10)."""
        ledger = cost_guard.CostLedger(self.tmp / "drift.jsonl", backend="jsonl", fsync=False)
        # claude-haiku-4-5: input=$1/M -> 100 input tokens = exact 100/1_000_000 = 1/10_000 USD
        for _ in range(1000):
            ledger.record(
                {"input_tokens": 100, "output_tokens": 0},
                model="claude-haiku-4-5",
            )
        # Re-open from disk to prove persisted rational round-trip stays exact.
        reloaded = cost_guard.CostLedger(self.tmp / "drift.jsonl", backend="jsonl")
        total = reloaded.total()
        self.assertEqual(total, Fraction(1, 10))
        self.assertEqual(cost_guard.fraction_to_decimal_str(total, places=6), "0.100000")

        # Exact limit boundary: 0.10 spent >= 0.10 limit must trip immediately!
        with self.assertRaises(cost_guard.CostLimitReached) as cm:
            reloaded.check_limit("0.10")
        self.assertEqual(cm.exception.spent, Fraction(1, 10))
        self.assertEqual(cm.exception.limit, Fraction(1, 10))

        # Float proof: 0.1 + 0.2 == 0.3 exact (unlike 0.30000000000000004 in float).
        l2 = cost_guard.CostLedger(self.tmp / "thirds.db", backend="sqlite")
        l2.record({"cost": 0.1}, model="x")
        l2.record({"cost": 0.2}, model="x")
        self.assertEqual(l2.total(), Fraction(3, 10))
        with self.assertRaises(cost_guard.CostLimitReached):
            l2.check_limit(0.3)

    def test_failed_attempts_count_and_trip_pre_request_breaker(self) -> None:
        ledger = cost_guard.CostLedger(self.tmp / "retries.db", backend="sqlite")
        # Attempt 1 succeeded: claude-sonnet-4-6 ($3/M in, $15/M out)
        # 50,000 in + 10,000 out = $0.15 + $0.15 = $0.30
        ledger.record(
            {"input_tokens": 50_000, "output_tokens": 10_000},
            model="claude-sonnet-4-6",
            status="succeeded",
        )
        self.assertEqual(ledger.check_limit("0.50"), Fraction(3, 10))

        # Attempt 2 FAILED mid-stream after incurring usage: 100,000 in + 0 out = $0.30
        ledger.record(
            {"input_tokens": 100_000, "output_tokens": 0},
            model="claude-sonnet-4-6",
            status="failed",
            note="HTTP 529 overloaded after prefill",
        )
        # Total is now $0.60 >= $0.50 -> Attempt 3 MUST be blocked before firing!
        with self.assertRaises(cost_guard.CostLimitReached) as cm:
            ledger.check_limit("0.50")
        self.assertEqual(cm.exception.spent, Fraction(3, 5))

        summ = ledger.summary()
        self.assertEqual(summ["status_counts"], {"succeeded": 1, "failed": 1, "aborted": 0})
        self.assertEqual(summ["failed_attempt_spend"]["USD"]["exact_fraction"], "3/10")

    def test_four_accounting_bases_and_reported_precedence(self) -> None:
        ledger = cost_guard.CostLedger(self.tmp / "bases.db", backend="sqlite")
        # 1. Reported overrides estimate
        e1 = ledger.record(
            {"input_tokens": 1_000_000, "output_tokens": 0, "cost": "0.12345"},
            model="claude-opus-4-6",
        )
        self.assertEqual(e1["basis"], "reported")
        self.assertEqual(e1["amount_frac"], "2469/20000")

        # 2. Estimated
        e2 = ledger.record(
            {"input_tokens": 100_000, "cached_input_tokens": 80_000, "output_tokens": 1_000},
            model="claude-opus-4-6",  # $5/M in, $0.50/M cache_read, $25/M out
        )
        self.assertEqual(e2["basis"], "estimated")
        # uncached=20k * 5 + read=80k * 1/2 + out=1k * 25 = (100k + 40k + 25k)/1M = 165/1000 = 33/200
        self.assertEqual(e2["amount_frac"], "33/200")

        # 3. Unpriced (known tokens, unknown model) -> NOT silently $0
        e3 = ledger.record(
            {"input_tokens": 5000, "output_tokens": 1000},
            model="mystery-unpriced-model",
        )
        self.assertEqual(e3["basis"], "unpriced")
        self.assertIsNone(e3["amount_frac"])

        # 4. Unknown (failed attempt with no usage)
        e4 = ledger.record(None, model="claude-opus-4-6", status="failed")
        self.assertEqual(e4["basis"], "unknown")

        summ = ledger.summary()
        self.assertEqual(
            summ["basis_counts"],
            {"reported": 1, "estimated": 1, "unpriced": 1, "unknown": 1},
        )

    def test_anthropic_vs_portable_usage_and_tiered_pricing_and_override(self) -> None:
        # Anthropic raw usage: input_tokens is uncached ONLY.
        # 10k uncached + 100k cache_read + 20k cache_write + 2k out -> total_input = 130k (>100k tier!)
        pricing = cost_guard.PricingTable()
        ledger = cost_guard.CostLedger(self.tmp / "tier.db", pricing=pricing)
        e_hi = ledger.record(
            {
                "input_tokens": 10_000,
                "cache_read_input_tokens": 100_000,
                "cache_creation_input_tokens": 20_000,
                "output_tokens": 2_000,
            },
            model="claude-haiku-5-5",
            usage_style="anthropic",
            cache_ttl="1h",
        )
        # >100k tier: input=1/2, cache_read=1/20, cache_write=1/2*2=1, output=5/2
        # (10k*1/2 + 100k*1/20 + 20k*1 + 2k*5/2)/1M = (5000 + 5000 + 20000 + 5000)/1M = 35/1000 = 7/200
        self.assertEqual(e_hi["amount_frac"], "7/200")

        # JSON override file takes precedence over built-in pricing.
        prices_file = self.tmp / "prices.json"
        prices_file.write_text(
            json.dumps(
                {
                    "custom/local-vllm": {
                        "input": "0.15",
                        "cache_read": "0.03",
                        "cache_write": "0.20",
                        "output": "0.60",
                        "source": "homelab-override",
                    },
                    "claude-haiku-4-5": {
                        "input": "2",
                        "output": "10",
                        "source": "custom-contract",
                    },
                }
            ),
            encoding="utf-8",
        )
        p_override = cost_guard.PricingTable.from_json_file(prices_file)
        l_ov = cost_guard.CostLedger(self.tmp / "ov.db", pricing=p_override)
        eo = l_ov.record(
            {"input_tokens": 1_000_000, "output_tokens": 0},
            model="claude-haiku-4-5",
        )
        self.assertEqual(eo["amount_frac"], "2/1")
        self.assertEqual(eo["price_source"], "custom-contract")

    def test_projected_cost_breaker_and_run_id_scoping(self) -> None:
        ledger = cost_guard.CostLedger(self.tmp / "scope.db")
        ledger.record({"cost": "0.80"}, model="m", run_id="run-A")
        ledger.record({"cost": "0.10"}, model="m", run_id="run-B")

        # Run B alone is under 0.50; global is 0.90 >= 0.50!
        self.assertEqual(ledger.check_limit("0.50", run_id="run-B"), Fraction(1, 10))
        with self.assertRaises(cost_guard.CostLimitReached):
            ledger.check_limit("0.50")
        # Projected cost pushes run-B over 0.50
        with self.assertRaises(cost_guard.CostLimitReached):
            ledger.check_limit("0.50", run_id="run-B", projected_cost="0.45")

    def test_concurrent_sqlite_writes_exact_sum(self) -> None:
        db = self.tmp / "concurrent.db"
        cost_guard.CostLedger(db)  # Init schema once.

        def worker() -> None:
            l = cost_guard.CostLedger(db)
            for _ in range(10):
                l.record({"cost": "1/300"}, model="m")

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        final = cost_guard.CostLedger(db)
        # 60 * (1/300) == exact 1/5
        self.assertEqual(final.total(), Fraction(1, 5))

    def test_cli_check_record_and_guard_exit_42(self) -> None:
        db = str(self.tmp / "cli.db")
        marker = self.tmp / "ran.txt"

        # Under limit -> guard runs command.
        rc_ok = cost_guard._cli(
            [
                "--ledger", db,
                "guard", "--limit", "0.25", "--",
                sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ok')",
            ]
        )
        self.assertEqual(rc_ok, 0)
        self.assertTrue(marker.is_file())
        marker.unlink()

        # Record failed attempt spending $0.25 -> hits exact limit!
        rc_rec = cost_guard._cli(
            [
                "--ledger", db,
                "record", "--model", "claude-sonnet-4-6",
                "--status", "failed", "--reported-cost", "0.25",
            ]
        )
        self.assertEqual(rc_rec, 0)

        # check exits 42
        rc_chk = cost_guard._cli(["--ledger", db, "check", "--limit", "0.25"])
        self.assertEqual(rc_chk, cost_guard.EXIT_COST_LIMIT)

        # guard exits 42 AND NEVER executes wrapped command!
        rc_blk = cost_guard._cli(
            [
                "--ledger", db,
                "guard", "--limit", "0.25", "--",
                sys.executable, "-c", f"open({str(marker)!r}, 'w').write('SHOULD NOT RUN')",
            ]
        )
        self.assertEqual(rc_blk, cost_guard.EXIT_COST_LIMIT)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
