"""Offline test suite for the Decision & Evidence Build System (DEB) PoC.

Explicitly verifies the four hard failure cases identified in prior Hermes/Autolith notes
plus code-verified limitations from Autolith 0.80.0 and Hermes:

1. Selective invalidation (deadline example from deadlines.md):
   Updating reviews' deadline recomputes ONLY latest_start:reviews (14:08 -> 14:04) and
   notifies ONLY thread-reviews; latest_start:printer stays cached (recompute_count unchanged)
   and thread-printer + thread-unrelated receive ZERO notices.
2. Harmless-edit immunity (fixing Autolith applicability.lisp:110 whole-file SHA-256):
   Appending unrelated prose ("The projector is blue.") or reindenting/rewrapping leaves
   regex_field, markdown_section, and normalized_quote claims CURRENT with ZERO recomputation
   and ZERO notices (while exact_file invalidates as a conservative control), AND surfaces
   a non-invalidating `outside_span_warnings` diagnostic.
3. Reversal + out-of-order / duplicated Atuin provenance (origin.md + Autolith store.lisp:1350):
   - 7 Atuin compaction/fork copies of 1 decision dedupe to 1 active support.
   - Correction (written -> oral at t2) supersedes t1 cleanly.
   - Delayed out-of-order replay of t1 arriving AFTER restart is REJECTED by persistent SQLite
     watermark (does NOT undo oral).
   - Independent second origin asserting written triggers explicit CONFLICT (no silent voting).
   - Genuine third decision from origin 1 returning to written at t3 > t2 resolves cleanly.
4. Honest unlinked-source & bad-initial-binding detection boundary:
   - Unlinked new file (other.txt) or reverse-direction chat update is NOT caught by graph.
   - Contradicting sentence appended OUTSIDE a tracked regex_field span is NOT invalidated
     (trade-off vs exact_file), though `modified_outside_span` flags the file changed.
   - Wrong initial binding (reviews mistakenly linked to printer's 14:16 line) stays cached
     until explicit re-binding or direct source reread!
5. Extra checks: epistemic admissibility (model_proposal rejected), scaling past Autolith's
   32-viewer eviction cap (50 concurrent threads retain independent cursors), and
   post-compaction snapshot restore.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import importlib.util as _ilu, os as _os, pathlib as _pl, sys as _sys
_spec = _ilu.spec_from_file_location("deb", _pl.Path(_os.environ.get("TEST_SCRIPTS_DIR") or (_pl.Path(__file__).parent / "scripts")) / "decision-claims.py")
deb = _ilu.module_from_spec(_spec)
_sys.modules["deb"] = deb
_spec.loader.exec_module(deb)
from deb import DecisionBuildStore, observe_file_spec


def _parse_hhmm(value: str) -> int:
    hh, mm = value.split(":")
    return int(hh) * 60 + int(mm)


def _format_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _latest_start_rule(due_key: str, dur_key: str):
    def compute(inputs: dict) -> str:
        due = _parse_hhmm(inputs[due_key])
        dur = int(inputs[dur_key])
        return _format_hhmm(due - 2 * dur)

    return compute


class TestDecisionBuildSystem(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "deb.sqlite"
        self.store = DecisionBuildStore(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Case (a): Selective invalidation & zero unrelated broadcast
    # ------------------------------------------------------------------
    def test_case_a_selective_invalidation_and_thread_isolation(self) -> None:
        schedule = self.root / "schedule.md"
        schedule.write_text(
            "## Reviews\n"
            "Book and film close at 14:16.\n"
            "Each approval takes 4 minutes.\n\n"
            "## Printer\n"
            "Cover and map close at 14:16.\n"
            "Each approval takes 4 minutes.\n",
            encoding="utf-8",
        )

        # Observe each field with anchored regex extractors from the SAME file.
        rev_spec, rev_val = observe_file_spec(
            schedule, mode="regex_field", pattern=r"Book and film close at (\d{2}:\d{2})\."
        )
        prt_spec, prt_val = observe_file_spec(
            schedule, mode="regex_field", pattern=r"Cover and map close at (\d{2}:\d{2})\."
        )
        dur_spec, dur_val = observe_file_spec(
            schedule, mode="regex_field", pattern=r"Each approval takes (\d+) minutes\."
        )

        self.store.ingest_observation(
            predicate="due", entity="reviews", value=rev_val, basis="observation",
            origin_stream=f"file:{schedule}#reviews_due", origin_event_id="obs_rev_1",
            causal_ts=100, source_kind="file_span", source_spec=rev_spec,
        )
        self.store.ingest_observation(
            predicate="due", entity="printer", value=prt_val, basis="observation",
            origin_stream=f"file:{schedule}#printer_due", origin_event_id="obs_prt_1",
            causal_ts=100, source_kind="file_span", source_spec=prt_spec,
        )
        self.store.ingest_observation(
            predicate="duration", entity="shared", value=int(dur_val), basis="observation",
            origin_stream=f"file:{schedule}#duration", origin_event_id="obs_dur_1",
            causal_ts=100, source_kind="file_span", source_spec=dur_spec,
        )

        self.store.register_rule("latest_reviews", _latest_start_rule("due:reviews", "duration:shared"))
        self.store.register_rule("latest_printer", _latest_start_rule("due:printer", "duration:shared"))
        self.store.define_derivation("latest_start:reviews", ["due:reviews", "duration:shared"], "latest_reviews")
        self.store.define_derivation("latest_start:printer", ["due:printer", "duration:shared"], "latest_printer")

        # Three threads: reviews, printer, and completely unrelated 3d-guide thread.
        self.assertEqual(self.store.subscribe_thread("thread-reviews", "derivation:latest_start:reviews"), ("current", "14:08"))
        self.assertEqual(self.store.subscribe_thread("thread-printer", "derivation:latest_start:printer"), ("current", "14:08"))
        # Unrelated thread subscribes to nothing related to schedule.md.
        self.store.ingest_observation(
            predicate="render_gpu", entity="manual", value="L4", basis="user_assertion",
            origin_stream="speaker:patrik:3d", origin_event_id="msg_gpu_1", causal_ts=100,
        )
        self.assertEqual(self.store.subscribe_thread("thread-3d-guide", "render_gpu:manual"), ("current", "L4"))

        # Baseline recompute counts: 1 each.
        self.assertEqual(self.store.build_derivation("latest_start:reviews").recompute_count, 1)
        self.assertEqual(self.store.build_derivation("latest_start:printer").recompute_count, 1)

        # Now correct ONLY reviews' deadline in schedule.md (14:16 -> 14:12) and re-observe.
        schedule.write_text(
            schedule.read_text(encoding="utf-8").replace(
                "Book and film close at 14:16.", "Book and film close at 14:12."
            ),
            encoding="utf-8",
        )
        # Before re-observation, reviews is automatically flagged stale while printer stays CURRENT!
        self.assertEqual(self.store.build_derivation("latest_start:reviews").status, "stale")
        prt_mid = self.store.build_derivation("latest_start:printer")
        self.assertEqual(prt_mid.status, "current")
        self.assertEqual(prt_mid.value, "14:08")
        self.assertFalse(prt_mid.recomputed)
        self.assertEqual(prt_mid.recompute_count, 1)  # NEVER recomputed!

        # Re-observe the updated reviews deadline from the changed span.
        rev_spec_2, rev_val_2 = observe_file_spec(
            schedule, mode="regex_field", pattern=r"Book and film close at (\d{2}:\d{2})\."
        )
        self.store.ingest_observation(
            predicate="due", entity="reviews", value=rev_val_2, basis="observation",
            origin_stream=f"file:{schedule}#reviews_due", origin_event_id="obs_rev_2",
            causal_ts=200, source_kind="file_span", source_spec=rev_spec_2,
        )

        # Check notices across all three threads:
        rev_notices = self.store.poll_thread_notices("thread-reviews")
        prt_notices = self.store.poll_thread_notices("thread-printer")
        unrelated_notices = self.store.poll_thread_notices("thread-3d-guide")

        self.assertEqual(len(rev_notices), 1)
        self.assertEqual(rev_notices[0].kind, "changed")
        self.assertEqual(rev_notices[0].old_value, "14:08")
        self.assertEqual(rev_notices[0].new_value, "14:04")
        # One-shot: polling again produces nothing.
        self.assertEqual(self.store.poll_thread_notices("thread-reviews"), [])

        # Printer and unrelated threads get ZERO notices and printer had ZERO recomputations!
        self.assertEqual(prt_notices, [])
        self.assertEqual(unrelated_notices, [])
        self.assertEqual(self.store.build_derivation("latest_start:printer").recompute_count, 1)

    # ------------------------------------------------------------------
    # Case (b): Harmless-edit immunity vs Autolith's whole-file SHA-256
    # ------------------------------------------------------------------
    def test_case_b_harmless_edit_immunity(self) -> None:
        doc = self.root / "request.md"
        doc.write_text(
            "## Status\n"
            "The audience test awaits a decision.\n\n"
            "## Notes\n"
            "Room A has seating for 12.\n",
            encoding="utf-8",
        )

        # Record the same fact under 3 granularities:
        # 1) markdown_section (## Status)
        # 2) normalized_quote
        # 3) exact_file (control matching Autolith applicability.lisp:110)
        sec_spec, sec_val = observe_file_spec(doc, mode="markdown_section", heading="## Status")
        quo_spec, quo_val = observe_file_spec(
            doc, mode="normalized_quote", quote="The audience test awaits a decision."
        )
        raw_spec, _ = observe_file_spec(doc, mode="exact_file")

        for pred, kind, spec in [
            ("sec_status", "file_span", sec_spec),
            ("quo_status", "quote_in_file", quo_spec),
            ("raw_status", "file_exact", raw_spec),
        ]:
            self.store.ingest_observation(
                predicate=pred, entity="audience", value="waiting", basis="observation",
                origin_stream=f"file:{doc}#{pred}", origin_event_id=f"ev_{pred}_1",
                causal_ts=100, source_kind=kind, source_spec=spec,
            )

        self.store.register_rule("ask_from_sec", lambda inp: f"ask:{inp['sec_status:audience']}")
        self.store.define_derivation("advice:ask", ["sec_status:audience"], "ask_from_sec")
        self.store.subscribe_thread("thread-brief", "derivation:advice:ask")
        self.assertEqual(self.store.build_derivation("advice:ask").recompute_count, 1)

        # Harmless edit 1: append unrelated sentence in ## Notes AND reindent/rewrap ## Status!
        doc.write_text(
            "## Status\n"
            "  The audience test\n"
            "    awaits   a decision.\n\n"
            "## Notes\n"
            "Room A has seating for 12.\n"
            "The projector is blue.\n",
            encoding="utf-8",
        )

        sec_eval = self.store.evaluate_claim("sec_status:audience")
        quo_eval = self.store.evaluate_claim("quo_status:audience")
        raw_eval = self.store.evaluate_claim("raw_status:audience")

        # Span & normalized quote survive harmless edit + rewrapping; exact_file invalidates!
        self.assertEqual(sec_eval.status, "current")
        self.assertTrue(sec_eval.modified_outside_span)  # honest diagnostic preserved
        self.assertEqual(quo_eval.status, "current")
        self.assertTrue(quo_eval.modified_outside_span)
        self.assertEqual(raw_eval.status, "stale")  # matches Autolith's whole-file hash failure

        # Early cutoff: derivation NOT recomputed, thread gets ZERO false notices!
        res = self.store.build_derivation("advice:ask")
        self.assertFalse(res.recomputed)
        self.assertEqual(res.recompute_count, 1)
        self.assertEqual(res.value, "ask:waiting")
        self.assertEqual(res.explanation["outside_span_warnings"], ["sec_status:audience"])
        self.assertEqual(self.store.poll_thread_notices("thread-brief"), [])

    # ------------------------------------------------------------------
    # Case (c): Reversal + out-of-order/duplicated Atuin provenance
    # ------------------------------------------------------------------
    def test_case_c_atuin_dedup_stale_replay_conflict_and_reversal(self) -> None:
        # 1. Patrik chooses "written" once (t=1000). Seven Atuin compaction/fork copies
        # arrive with different Atuin capture IDs, all tracing back to the SAME origin_event_id.
        first = self.store.ingest_observation(
            predicate="feedback_mode", entity="course", value="written",
            basis="user_assertion", origin_stream="speaker:patrik:course",
            origin_event_id="t3_msg:thread1:m001", causal_ts=1000, causal_seq=1,
        )
        self.assertEqual(first["outcome"], "asserted")

        for copy_idx in range(7):
            dup = self.store.ingest_observation(
                predicate="feedback_mode", entity="course", value="written",
                basis="user_assertion", origin_stream="speaker:patrik:course",
                origin_event_id="t3_msg:thread1:m001", causal_ts=1000, causal_seq=1,
                source_spec={"atuin_capture_id": f"cap_compaction_fork_{copy_idx}"},
            )
            self.assertEqual(dup["outcome"], "deduped_copy")

        ev = self.store.evaluate_claim("feedback_mode:course")
        self.assertEqual(ev.status, "current")
        self.assertEqual(ev.value, "written")
        self.assertEqual(len(ev.active_origins), 1)  # 1 support, NOT 8!

        # 2. Patrik corrects to "oral" at t=2000.
        corr = self.store.ingest_observation(
            predicate="feedback_mode", entity="course", value="oral",
            basis="user_assertion", origin_stream="speaker:patrik:course",
            origin_event_id="t3_msg:thread1:m002", causal_ts=2000, causal_seq=1,
        )
        self.assertEqual(corr["outcome"], "asserted")
        self.assertEqual(len(corr["superseded"]), 1)
        self.assertEqual(self.store.evaluate_claim("feedback_mode:course").value, "oral")

        # 3. Simulate full process restart (reopen SQLite) — watermark MUST survive restart!
        self.store.close()
        self.store = DecisionBuildStore(self.db_path)

        # 4. Out-of-order delayed replay from t=1000 (even with a different synthetic event ID
        # from a handoff brief quoting the original message at t=1000!) MUST be rejected.
        late_replay = self.store.ingest_observation(
            predicate="feedback_mode", entity="course", value="written",
            basis="user_assertion", origin_stream="speaker:patrik:course",
            origin_event_id="t3_handoff_quote:thread2:m009", causal_ts=1000, causal_seq=1,
        )
        self.assertEqual(late_replay["outcome"], "rejected_stale_replay")
        self.assertEqual(self.store.evaluate_claim("feedback_mode:course").value, "oral")

        # 5. Independent SECOND source ("speaker:coauthor:course") genuinely prefers "written".
        # Must NOT overwrite or vote; must surface explicit CONFLICT.
        second_src = self.store.ingest_observation(
            predicate="feedback_mode", entity="course", value="written",
            basis="user_assertion", origin_stream="speaker:coauthor:course",
            origin_event_id="t3_msg:thread9:m001", causal_ts=2500, causal_seq=1,
        )
        self.assertEqual(second_src["outcome"], "asserted")
        ev_conflict = self.store.evaluate_claim("feedback_mode:course")
        self.assertEqual(ev_conflict.status, "conflicted")
        self.assertEqual(set(ev_conflict.active_values), {"oral", "written"})

        # 6. Genuine 3rd decision by Patrik at t=3000 returning to "written" MUST be allowed
        # (a blanket "never accept old value again" filter would fail here!), resolving conflict!
        reversal = self.store.ingest_observation(
            predicate="feedback_mode", entity="course", value="written",
            basis="user_assertion", origin_stream="speaker:patrik:course",
            origin_event_id="t3_msg:thread1:m003", causal_ts=3000, causal_seq=1,
        )
        self.assertEqual(reversal["outcome"], "asserted")
        ev_resolved = self.store.evaluate_claim("feedback_mode:course")
        self.assertEqual(ev_resolved.status, "current")
        self.assertEqual(ev_resolved.value, "written")
        self.assertEqual(len(ev_resolved.active_origins), 2)

    # ------------------------------------------------------------------
    # Case (d): Honest unlinked-source & bad-initial-binding boundary
    # ------------------------------------------------------------------
    def test_case_d_honest_unlinked_source_and_bad_binding_boundary(self) -> None:
        # Boundary 1: Unlinked sibling file (other.txt) cannot be detected by the graph.
        req = self.root / "request.txt"
        other = self.root / "other.txt"
        req.write_text("Status: pending\n", encoding="utf-8")
        spec, val = observe_file_spec(req, mode="regex_field", pattern=r"^Status:\s*(\w+)$")
        self.store.ingest_observation(
            predicate="task_status", entity="test", value=val, basis="observation",
            origin_stream=f"file:{req}#status", origin_event_id="ev_req_1",
            causal_ts=100, source_kind="file_span", source_spec=spec,
        )
        other.write_text("Status: already running\n", encoding="utf-8")
        # Graph HONESTLY misses other.txt because no link exists.
        self.assertEqual(self.store.evaluate_claim("task_status:test").status, "current")
        self.assertEqual(self.store.evaluate_claim("task_status:test").value, "pending")

        # Boundary 2: Appending a contradicting sentence OUTSIDE the tracked regex_field span
        # in the SAME file does NOT invalidate regex_field — that is the exact precision-vs-recall
        # boundary versus whole-file hashing! However, `modified_outside_span` IS surfaced for audits.
        req.write_text("Status: pending\nUPDATE: Actually already running!\n", encoding="utf-8")
        ev_after_append = self.store.evaluate_claim("task_status:test")
        self.assertEqual(ev_after_append.status, "current")  # known blind spot of span mode
        self.assertTrue(ev_after_append.modified_outside_span)  # diagnostic signal preserved

        # Boundary 3: Bad initial binding on an unchanged file (deadlines.md bad start):
        # If an agent binds reviews to the printer's line ("14:16"), the graph faithfully
        # caches 14:08 until an explicit re-binding or direct reread corrects the link.
        sched = self.root / "both.txt"
        sched.write_text(
            "Book and film close at 14:12.\n"
            "Cover and map close at 14:16.\n",
            encoding="utf-8",
        )
        wrong_spec, wrong_val = observe_file_spec(
            sched, mode="regex_field", pattern=r"Cover and map close at (\d{2}:\d{2})\."
        )
        self.store.ingest_observation(
            predicate="due", entity="reviews_bad_bind", value=wrong_val, basis="observation",
            origin_stream=f"file:{sched}#reviews_due", origin_event_id="ev_bad_1",
            causal_ts=100, source_kind="file_span", source_spec=wrong_spec,
        )
        # Graph cannot know the initial binding pointed at the wrong line.
        self.assertEqual(self.store.evaluate_claim("due:reviews_bad_bind").status, "current")
        self.assertEqual(self.store.evaluate_claim("due:reviews_bad_bind").value, "14:16")

        # Only an explicit corrected binding (direct source reread) fixes it.
        right_spec, right_val = observe_file_spec(
            sched, mode="regex_field", pattern=r"Book and film close at (\d{2}:\d{2})\."
        )
        self.store.ingest_observation(
            predicate="due", entity="reviews_bad_bind", value=right_val, basis="observation",
            origin_stream=f"file:{sched}#reviews_due", origin_event_id="ev_fix_2",
            causal_ts=200, source_kind="file_span", source_spec=right_spec,
        )
        self.assertEqual(self.store.evaluate_claim("due:reviews_bad_bind").value, "14:12")

    # ------------------------------------------------------------------
    # Extra: Epistemic admissibility, >32 threads (no Autolith cap), compaction restore
    # ------------------------------------------------------------------
    def test_epistemic_admissibility_scaling_and_compaction_restore(self) -> None:
        # Unverified model_proposal is inadmissible by default (Autolith basis rule).
        self.store.ingest_observation(
            predicate="pickup", entity="couch", value="booked", basis="model_proposal",
            origin_stream="model:guess", origin_event_id="guess_1", causal_ts=100,
        )
        self.assertEqual(self.store.evaluate_claim("pickup:couch").status, "inadmissible")

        # User assertion upgrades it to current.
        self.store.ingest_observation(
            predicate="pickup", entity="couch", value="booked", basis="user_assertion",
            origin_stream="speaker:patrik:pickup", origin_event_id="msg_p_1", causal_ts=200,
        )
        self.assertEqual(self.store.evaluate_claim("pickup:couch").status, "current")

        # Subscribe 50 threads (> Autolith's 32-viewer LRU eviction cap in viewers.lisp:9).
        for i in range(50):
            self.store.subscribe_thread(f"thread-{i:02d}", "pickup:couch")

        # Cancellation arrives at t=300.
        self.store.ingest_observation(
            predicate="pickup", entity="couch", value="cancelled", basis="user_assertion",
            origin_stream="speaker:patrik:pickup", origin_event_id="msg_p_2", causal_ts=300,
        )
        # Even thread-00 (the oldest of 50!) STILL gets its notice — zero silent eviction!
        n0 = self.store.poll_thread_notices("thread-00")
        self.assertEqual(len(n0), 1)
        self.assertEqual((n0[0].old_value, n0[0].new_value), ("booked", "cancelled"))

        # Thread-01 compacts before polling: restore_thread_snapshot restores current truth ("cancelled")
        # and advances cursor so no stale contradiction fires afterward.
        snap = self.store.restore_thread_snapshot("thread-01")
        self.assertEqual(snap["pickup:couch"]["value"], "cancelled")
        self.assertEqual(self.store.poll_thread_notices("thread-01"), [])

    def test_multihop_early_cutoff_and_historical_vs_live_claims(self) -> None:
        # Multi-hop early cutoff: due:printer moves 14:16 -> 14:20.
        # Hop 1 (latest_start:printer) recomputes 14:08 -> 14:12.
        # Hop 2 (can_start_at_1408:printer) recomputes because hop 1 changed, producing True -> True
        # (SAME output value_hash!).
        # Hop 3 (advice:printer_1408) depends on Hop 2: sees UNCHANGED input_digest -> ZERO recomputation,
        # and thread subscribed to Hop 3 gets ZERO notices!
        self.store.ingest_observation(
            predicate="due", entity="printer", value="14:16", basis="observation",
            origin_stream="manual:schedule", origin_event_id="e1", causal_ts=100,
        )
        self.store.ingest_observation(
            predicate="duration", entity="printer", value=4, basis="observation",
            origin_stream="manual:schedule", origin_event_id="e2", causal_ts=100,
        )
        self.store.register_rule("latest_p", _latest_start_rule("due:printer", "duration:printer"))
        self.store.register_rule(
            "safe_1408",
            lambda inp: _parse_hhmm(inp["derivation:latest_p"]) >= _parse_hhmm("14:08"),
        )
        self.store.register_rule(
            "advice_1408",
            lambda inp: "go_at_1408" if inp["derivation:safe_1408"] else "start_earlier",
        )
        self.store.define_derivation("latest_p", ["due:printer", "duration:printer"], "latest_p")
        self.store.define_derivation("safe_1408", ["derivation:latest_p"], "safe_1408")
        self.store.define_derivation("advice_1408", ["derivation:safe_1408"], "advice_1408")

        self.assertEqual(self.store.subscribe_thread("thread-exec", "derivation:advice_1408"), ("current", "go_at_1408"))
        self.assertEqual(self.store.build_derivation("advice_1408").recompute_count, 1)

        # Move deadline later (14:16 -> 14:20): 14:08 is STILL safe!
        self.store.ingest_observation(
            predicate="due", entity="printer", value="14:20", basis="observation",
            origin_stream="manual:schedule", origin_event_id="e3", causal_ts=200,
        )
        hop3 = self.store.build_derivation("advice_1408")
        self.assertEqual(hop3.value, "go_at_1408")
        self.assertFalse(hop3.recomputed)          # EARLY CUTOFF: Hop 3 skipped recomputation!
        self.assertEqual(hop3.recompute_count, 1)
        self.assertEqual(self.store.poll_thread_notices("thread-exec"), [])

        # Now move deadline earlier (14:20 -> 14:12): 14:08 is NO LONGER safe!
        self.store.ingest_observation(
            predicate="due", entity="printer", value="14:12", basis="observation",
            origin_stream="manual:schedule", origin_event_id="e4", causal_ts=300,
        )
        notices = self.store.poll_thread_notices("thread-exec")
        self.assertEqual(len(notices), 1)
        self.assertEqual((notices[0].old_value, notices[0].new_value), ("go_at_1408", "start_earlier"))
        self.assertEqual(self.store.build_derivation("advice_1408").recompute_count, 2)

        # Historical pinned claim vs live claim (audit.md "two sixes" rule):
        # Historical observation pinned to git commit stays intact when live progress moves 6/16 -> 16/16.
        self.store.ingest_observation(
            predicate="scoring_progress_at_rev", entity="21e5fd8961b4", value="6/16",
            basis="observation", origin_stream="git:21e5fd8961b4:README.md",
            origin_event_id="git_pin_1", causal_ts=100, source_kind="manual",
        )
        self.store.ingest_observation(
            predicate="scoring_progress_live", entity="big_picture", value="6/16",
            basis="observation", origin_stream="live:big_picture",
            origin_event_id="live_1", causal_ts=100, source_kind="manual",
        )
        self.store.ingest_observation(
            predicate="scoring_progress_live", entity="big_picture", value="16/16",
            basis="observation", origin_stream="live:big_picture",
            origin_event_id="live_2", causal_ts=200, source_kind="manual",
        )
        self.assertEqual(self.store.evaluate_claim("scoring_progress_at_rev:21e5fd8961b4").value, "6/16")
        self.assertEqual(self.store.evaluate_claim("scoring_progress_live:big_picture").value, "16/16")


if __name__ == "__main__":
    unittest.main(verbosity=2)
