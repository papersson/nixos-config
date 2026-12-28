#!/usr/bin/env python3
"""Comprehensive stdlib unittest suite for respawn_guard.py."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import respawn_guard as rg

T0 = 1_760_000_000  # Fixed deterministic epoch (2025-10-09T...)


class GuardTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "respawn-guard.sqlite"
        self.conn = rg.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()


class Tier1InfrastructureCooldownTests(GuardTestBase):
    def test_infrastructure_cooldown_has_zero_retry_penalty_and_ignores_auth_text(self):
        rec = rg.record_run(
            self.conn,
            "job-infra",
            infrastructure=True,
            error="systemd scope refused: HTTP 403 forbidden by host policy",
            now=T0,
        )
        self.assertEqual(rec["task"]["consecutive_failures"], 0)
        self.assertIsNone(rec["task"]["last_failure_error"])

        # During 300s cooldown -> infrastructure_cooldown
        v1 = rg.check_guard(self.conn, "job-infra", now=T0 + 120)
        self.assertFalse(v1["allow"])
        self.assertEqual(v1["guard"], "infrastructure_cooldown")
        self.assertEqual(v1["retry_after_seconds"], 180)

        # After 300s cooldown -> allowed (never falls through into blocker_auth!)
        v2 = rg.check_guard(self.conn, "job-infra", now=T0 + 300)
        self.assertTrue(v2["allow"])
        self.assertIsNone(v2["guard"])


class Tier2RateLimitCooldownTests(GuardTestBase):
    def test_exit_75_exponential_backoff_caps_at_6h_and_zero_retry_penalty(self):
        # 1st quota wall -> 300s hold
        rg.record_run(self.conn, "job-rl", exit_code=75, route="claude:opus", error="HTTP 429 quota exceeded", now=T0)
        t_row = self.conn.execute("SELECT consecutive_failures FROM tasks WHERE task_id='job-rl'").fetchone()
        self.assertEqual(t_row["consecutive_failures"], 0)

        self.assertEqual(rg.check_guard(self.conn, "job-rl", current_route="claude:opus", now=T0 + 299)["guard"], "rate_limit_cooldown")
        self.assertTrue(rg.check_guard(self.conn, "job-rl", current_route="claude:opus", now=T0 + 300)["allow"])

        # 2nd consecutive quota wall on same route -> 600s hold
        t2 = T0 + 400
        rg.record_run(self.conn, "job-rl", exit_code=75, route="claude:opus", error="429 daily limit", now=t2)
        v2 = rg.check_guard(self.conn, "job-rl", current_route="claude:opus", now=t2 + 500)
        self.assertEqual(v2["guard"], "rate_limit_cooldown")
        self.assertEqual(v2["retry_after_seconds"], 100)
        self.assertTrue(rg.check_guard(self.conn, "job-rl", current_route="claude:opus", now=t2 + 600)["allow"])

        # Push streak past ceiling (300 * 2^7 = 38400 > 21600 -> capped at 21600 = 6h)
        ts = t2 + 700
        for _ in range(7):
            rg.record_run(self.conn, "job-rl", exit_code=75, route="claude:opus", error="429 rate limit", now=ts)
            ts += 10
        v_cap = rg.check_guard(self.conn, "job-rl", current_route="claude:opus", now=ts)
        self.assertEqual(v_cap["guard"], "rate_limit_cooldown")
        self.assertEqual(v_cap["retry_after_seconds"], 21600 - 10)
        self.assertTrue(rg.check_guard(self.conn, "job-rl", current_route="claude:opus", now=ts - 10 + 21600)["allow"])

    def test_transient_5xx_exit_75_stays_on_flat_cooldown(self):
        ts = T0
        for _ in range(4):
            rg.record_run(self.conn, "job-5xx", exit_code=75, route="codex:astra", error="HTTP 503 service unavailable", now=ts)
            ts += 400
        # Even after 4 consecutive 503s, hold is STILL flat 300s (not 2400s)
        last_ts = ts - 400
        self.assertEqual(rg.check_guard(self.conn, "job-5xx", current_route="codex:astra", now=last_ts + 299)["guard"], "rate_limit_cooldown")
        self.assertTrue(rg.check_guard(self.conn, "job-5xx", current_route="codex:astra", now=last_ts + 300)["allow"])

    def test_provider_reset_instant_parsing_and_14d_cap(self):
        # Fixed reference: 2026-11-18T10:00:00Z
        ref = int(datetime(2026, 11, 18, 10, 0, 0, tzinfo=timezone.utc).timestamp())

        # Case A: Dated wall-clock with IANA zone ("resets Nov 20, 3pm (Asia/Tokyo)" -> 2026-11-20T06:00:00Z)
        expected_tokyo = int(datetime(2026, 11, 20, 6, 0, 0, tzinfo=timezone.utc).timestamp())
        parsed = rg.reset_instant_from_message(
            "You've hit your weekly limit · resets Nov 20, 3pm (Asia/Tokyo)", now=ref
        )
        self.assertEqual(int(parsed), expected_tokyo)

        # Case B: Clock + provider delta preferred over zone-less clock
        parsed_delta = rg.reset_instant_from_message(
            "Limit resets at 09:31 (in 1h 38m)", now=ref
        )
        self.assertEqual(int(parsed_delta), ref + 3600 + 38 * 60)

        # Case C: Relative "resets in 4hr 5min"
        parsed_rel = rg.reset_instant_from_message(
            "Weekly usage limit reached; resets in 4hr 5min", now=ref
        )
        self.assertEqual(int(parsed_rel), ref + 4 * 3600 + 5 * 60)

        # Case D: Structured resets_in_seconds
        parsed_sec = rg.reset_instant_from_message("{'resets_in_seconds': 7200}", now=ref)
        self.assertEqual(int(parsed_sec), ref + 7200)

        # Case E: Ordinary prose without limit context must NOT parse
        self.assertIsNone(rg.reset_instant_from_message("The cache resets 2026-11-20T12:00:00Z on deploy", now=ref))

        # Case F: Beyond 14 days is rejected
        self.assertIsNone(
            rg.reset_instant_from_message("Quota limit resets 2026-12-25T00:00:00Z", now=ref)
        )

        # End-to-end hold until reset instant
        rg.record_run(
            self.conn,
            "job-weekly",
            exit_code=75,
            route="claude:opus",
            error="You've hit your weekly limit · resets Nov 20, 3pm (Asia/Tokyo)",
            now=ref,
        )
        v_before = rg.check_guard(self.conn, "job-weekly", current_route="claude:opus", now=expected_tokyo - 60)
        self.assertEqual(v_before["guard"], "rate_limit_cooldown")
        self.assertEqual(v_before["retry_after_seconds"], 60)
        v_after = rg.check_guard(self.conn, "job-weekly", current_route="claude:opus", now=expected_tokyo)
        self.assertTrue(v_after["allow"])

    def test_rate_limit_lifted_immediately_on_route_change_or_operator_unblock(self):
        rg.record_run(
            self.conn, "job-switch", exit_code=75, route="claude:opus", error="Weekly limit resets in 5 hours", now=T0
        )
        self.assertEqual(rg.check_guard(self.conn, "job-switch", current_route="claude:opus", now=T0 + 10)["guard"], "rate_limit_cooldown")

        # Switching provider/model lifts hold immediately!
        v_switched = rg.check_guard(self.conn, "job-switch", current_route="codex:gpt-6-astra", now=T0 + 10)
        self.assertTrue(v_switched["allow"])

        # Still held on old route until operator explicitly unblocks ("I topped up")
        self.assertEqual(rg.check_guard(self.conn, "job-switch", current_route="claude:opus", now=T0 + 15)["guard"], "rate_limit_cooldown")
        rg.unblock_task(self.conn, "job-switch", reason="topped up credits", now=T0 + 20)
        self.assertTrue(rg.check_guard(self.conn, "job-switch", current_route="claude:opus", now=T0 + 21)["allow"])


class Tier3BlockerAuthTests(GuardTestBase):
    def test_exit_78_parks_on_strike_1_and_unblock_clears_latch(self):
        rg.record_run(self.conn, "job-auth", exit_code=78, error="HTTP 401 unauthorized token", now=T0)
        v1 = rg.check_guard(self.conn, "job-auth", now=T0 + 99999)
        self.assertFalse(v1["allow"])
        self.assertEqual(v1["guard"], "blocker_auth")

        # Operator fixes credentials and runs unblock -> latch cleared -> allowed
        rg.unblock_task(self.conn, "job-auth", reason="renewed OAuth", now=T0 + 100000)
        self.assertTrue(rg.check_guard(self.conn, "job-auth", now=T0 + 100001)["allow"])

    def test_curated_regex_avoids_author_false_positive_and_crash_exclusion(self):
        # Hermes #117009: "author"/"authored"/"authoritative" must NOT trigger blocker_auth
        rg.record_run(
            self.conn,
            "job-prose",
            exit_code=1,
            error="Author check failed: authored commit lacks authoritative sign-off",
            now=T0,
        )
        self.assertTrue(rg.check_guard(self.conn, "job-prose", now=T0 + 5)["allow"])

        # Hermes #117097: crashed worker output mentioning `claude auth status` must NOT trigger blocker_auth
        rg.record_run(
            self.conn,
            "job-crash",
            exit_code=137,
            crashed=True,
            error="SIGKILL while running `claude auth status`",
            now=T0,
        )
        self.assertTrue(rg.check_guard(self.conn, "job-crash", now=T0 + 5)["allow"])

        # Genuine 403/invalid_api_key on non-crash failed run DOES trigger blocker_auth
        rg.record_run(
            self.conn,
            "job-badkey",
            exit_code=1,
            error="Provider error: invalid_api_key (HTTP 403 forbidden)",
            now=T0,
        )
        self.assertEqual(rg.check_guard(self.conn, "job-badkey", now=T0 + 5)["guard"], "blocker_auth")

    def test_stale_stamp_superseded_by_newer_non_failing_run(self):
        # Hermes #119070: old auth stamp left on task must NOT park after a later blocked run with benign reason
        rg.record_run(self.conn, "job-stale-stamp", exit_code=78, error="HTTP 401 unauthorized", now=T0)
        rg.record_run(
            self.conn,
            "job-stale-stamp",
            outcome="blocked",
            block_kind="transient",
            error="waiting on upstream mirror sync",
            now=T0 + 100,
        )
        # Task still has last_failure_error set from strike 1, but latest run's own error is benign
        self.assertTrue(rg.check_guard(self.conn, "job-stale-stamp", now=T0 + 120)["allow"])

    def test_per_minute_429_anti_spin_holds_base_cooldown_on_streak_gt_1(self):
        # Streak 1: reset instant 10s ahead -> releases right at T0+10
        rg.record_run(
            self.conn, "job-spin", exit_code=75, route="claude:sonnet",
            error="429 rate limit", resets_at=T0 + 10, now=T0,
        )
        self.assertTrue(rg.check_guard(self.conn, "job-spin", current_route="claude:sonnet", now=T0 + 10)["allow"])

        # Streak 2 immediately hits another 10s 429 -> anti-spin forces minimum base_cooldown (300s)
        rg.record_run(
            self.conn, "job-spin", exit_code=75, route="claude:sonnet",
            error="429 rate limit", resets_at=T0 + 25, now=T0 + 15,
        )
        v = rg.check_guard(self.conn, "job-spin", current_route="claude:sonnet", now=T0 + 30)
        self.assertFalse(v["allow"])
        self.assertEqual(v["guard"], "rate_limit_cooldown")
        self.assertEqual(v["retry_after_seconds"], 285)
        self.assertTrue(rg.check_guard(self.conn, "job-spin", current_route="claude:sonnet", now=T0 + 315)["allow"])


class Tier4And5SuccessAndActivePRTests(GuardTestBase):
    def test_recent_success_dedup_and_requeue_override(self):
        rg.record_run(self.conn, "job-ok", exit_code=0, route="claude:opus", now=T0)
        v1 = rg.check_guard(self.conn, "job-ok", now=T0 + 600)
        self.assertEqual(v1["guard"], "recent_success")
        self.assertEqual(v1["retry_after_seconds"], 3000)

        # Review lane ignores recent_success
        self.assertTrue(rg.check_guard(self.conn, "job-ok", lane="review", now=T0 + 600)["allow"])

        # Window elapses after 3600s
        self.assertTrue(rg.check_guard(self.conn, "job-ok", now=T0 + 3600)["allow"])

        # Deliberate operator unblock/requeue lifts dedup immediately
        rg.unblock_task(self.conn, "job-ok", reason="rerun requested", now=T0 + 610)
        self.assertTrue(rg.check_guard(self.conn, "job-ok", now=T0 + 611)["allow"])

    def test_active_pr_dedup_strict_after_handoff_rules(self):
        rg.record_run(
            self.conn,
            "job-pr",
            exit_code=1,
            route="dev-a",
            error="partial run after opening PR",
            pr_url="https://github.com/papersson/papershop/pull/37",
            now=T0,
        )
        # Same-second handoff fails closed (Hermes strict `>` rule)
        rg.unblock_task(self.conn, "job-pr", handoff_to="dev-b", now=T0)
        self.assertEqual(rg.check_guard(self.conn, "job-pr", now=T0 + 10)["guard"], "active_pr")

        # No-op self-assign (dev-b -> dev-b) does NOT lift active_pr
        rg.unblock_task(self.conn, "job-pr", handoff_to="dev-b", now=T0 + 20)
        self.assertEqual(rg.check_guard(self.conn, "job-pr", now=T0 + 25)["guard"], "active_pr")

        # Review lane skips active_pr
        self.assertTrue(rg.check_guard(self.conn, "job-pr", lane="review", now=T0 + 25)["allow"])

        # Real inter-agent handoff strictly after PR timestamp lifts active_pr
        rg.unblock_task(self.conn, "job-pr", handoff_to="reviewer-c", now=T0 + 30)
        self.assertTrue(rg.check_guard(self.conn, "job-pr", now=T0 + 35)["allow"])


class TwoStrikeBlockLoopBreakerTests(GuardTestBase):
    def test_two_strike_same_block_kind_escalates_to_triage(self):
        # Strike 1: needs_input -> blocked (recurrences=1)
        r1 = rg.record_run(self.conn, "job-loop", block_kind="needs_input", error="need secret", now=T0)
        self.assertEqual(r1["task"]["status"], "blocked")
        self.assertEqual(r1["task"]["block_recurrences"], 1)
        self.assertFalse(r1["block_routing"]["escalated"])

        # Unblock preserves block_kind/recurrences so recurrence tracking survives!
        rg.unblock_task(self.conn, "job-loop", reason="retry", now=T0 + 10)
        self.assertTrue(rg.check_guard(self.conn, "job-loop", now=T0 + 11)["allow"])

        # Strike 2 with SAME kind -> escalated to triage + block_loop_detected!
        r2 = rg.record_run(self.conn, "job-loop", block_kind="needs_input", error="still need secret", now=T0 + 20)
        self.assertEqual(r2["task"]["status"], "triage")
        self.assertEqual(r2["task"]["block_recurrences"], 2)
        self.assertTrue(r2["block_routing"]["escalated"])
        self.assertEqual(r2["block_routing"]["event_kind"], "block_loop_detected")

        # Guard now blocks spawn with block_loop_escalated
        v = rg.check_guard(self.conn, "job-loop", now=T0 + 30)
        self.assertFalse(v["allow"])
        self.assertEqual(v["guard"], "block_loop_escalated")

        # Plain unblock refused without --reset-loop
        u_refused = rg.unblock_task(self.conn, "job-loop", reason="cron retry", now=T0 + 40)
        self.assertFalse(u_refused["unblocked"])

        # Explicit --reset-loop releases back to ready
        u_ok = rg.unblock_task(self.conn, "job-loop", reason="human resolved", reset_loop=True, now=T0 + 50)
        self.assertTrue(u_ok["unblocked"])
        self.assertTrue(rg.check_guard(self.conn, "job-loop", now=T0 + 51)["allow"])

    def test_switching_block_kind_resets_recurrence_and_dependency_rekinds(self):
        # dependency with NO open parent re-kinds to sticky needs_input
        r1 = rg.record_run(self.conn, "job-dep", block_kind="dependency", has_open_parent=False, error="wait", now=T0)
        self.assertEqual(r1["task"]["status"], "blocked")
        self.assertEqual(r1["task"]["block_kind"], "needs_input")
        self.assertEqual(r1["block_routing"]["payload"]["rekind_reason"], "no_open_parent")

        # Different block kind resets recurrences to 1 (no false escalation)
        r2 = rg.record_run(self.conn, "job-dep", block_kind="capability", error="no gpu", now=T0 + 10)
        self.assertEqual(r2["task"]["status"], "blocked")
        self.assertEqual(r2["task"]["block_recurrences"], 1)

        # dependency WITH open parent parks in todo without tripping recurrence
        r3 = rg.record_run(self.conn, "job-dep2", block_kind="dependency", has_open_parent=True, error="wait p1", now=T0)
        self.assertEqual(r3["task"]["status"], "todo")
        self.assertEqual(r3["block_routing"]["event_kind"], "dependency_wait")


class CliAndWrapTests(GuardTestBase):
    def test_cli_check_record_unblock_and_wrap(self):
        # wrap a command that exits 75 (rate limit), then verify next wrap is blocked with exit 1
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc1 = rg.main([
                "--db", str(self.db_path),
                "wrap", "cli-job", "--route", "claude:opus", "--",
                sys.executable, "-c", "import sys; sys.stderr.write('429 rate limit resets in 10 minutes\\n'); sys.exit(75)",
            ])
        self.assertEqual(rc1, 75)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc_check = rg.main(["--db", str(self.db_path), "--compact", "check", "cli-job", "--route", "claude:opus"])
        self.assertEqual(rc_check, rg.EXIT_GUARDED)
        verdict = json.loads(buf2.getvalue())
        self.assertEqual(verdict["guard"], "rate_limit_cooldown")
        self.assertGreater(verdict["retry_after_seconds"], 500)

        # Route switch lets check succeed
        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc_switch = rg.main(["--db", str(self.db_path), "--compact", "check", "cli-job", "--route", "codex:astra"])
        self.assertEqual(rc_switch, rg.EXIT_ALLOW)


if __name__ == "__main__":
    unittest.main()
