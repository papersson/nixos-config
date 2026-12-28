"""Decision & Evidence Build System (DEB) — minimal offline PoC for T3 + Atuin + Git.

Combines:
- Autolith's typed keyed claims, epistemic basis admissibility, explicit conflict
  preservation, causal explanations, and dependency-scoped invalidation.
- Hermes's prefix-cache-safe, one-shot per-turn delivery notices (without Hermes's
  profile-wide broadcast or Autolith's 32-viewer LRU eviction cap).
- Build Systems a la Carte early-cutoff recomputation on canonical extracted values.

Explicitly fixes four failure modes verified in Autolith 0.80.0 and Hermes:
1. Selective invalidation (recompute and notify only dependent decisions/threads).
2. Harmless-edit immunity (anchored span/section/field hashing instead of whole-file SHA-256).
3. Monotonic origin-aware ingestion (dedup Atuin forks/compactions, reject late replays,
   preserve legitimate reversals and cross-origin conflicts durably across restarts).
4. Explicit unlinked-source & outside-span boundaries (diagnostic visibility without
   pretending a dependency graph can catch unlinked edits or bad initial bindings).

Standard library only. Zero external dependencies. Zero network calls.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Optional


ESTABLISHED_BASES = frozenset({"observation", "user_assertion"})
ALL_BASES = frozenset({"observation", "user_assertion", "model_proposal", "assumption"})


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_ws(text: str) -> str:
    return " ".join(text.split())


def extract_markdown_section(text: str, heading: str) -> Optional[str]:
    """Return the normalized body under exact markdown heading line (e.g. '## Reviews')."""
    target_match = re.match(r"^(#{1,6})\s+(.*)$", heading.strip())
    if not target_match:
        return None
    target_level = len(target_match.group(1))
    target_title = normalize_ws(target_match.group(2))
    lines = text.splitlines()
    start_idx: Optional[int] = None
    for idx, line in enumerate(lines):
        m = re.match(r"^(#{1,6})\s+(.*)$", line.strip())
        if m and len(m.group(1)) == target_level and normalize_ws(m.group(2)) == target_title:
            start_idx = idx + 1
            break
    if start_idx is None:
        return None
    body_lines: list[str] = []
    for line in lines[start_idx:]:
        m = re.match(r"^(#{1,6})\s+(.*)$", line.strip())
        if m and len(m.group(1)) <= target_level:
            break
        body_lines.append(line)
    return normalize_ws("\n".join(body_lines))


@dataclass(frozen=True)
class FileCheckResult:
    state: str  # current | changed | missing | unreadable
    extracted_value: Optional[str]
    span_hash: Optional[str]
    file_hash: Optional[str]
    modified_outside_span: bool
    reason: Optional[str] = None


def check_file_source(spec: dict[str, Any]) -> FileCheckResult:
    """Verify a file-backed source spec at its declared granularity."""
    path = Path(spec["path"])
    if not path.exists():
        return FileCheckResult("missing", None, None, None, False, f"file missing: {path.name}")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return FileCheckResult("unreadable", None, None, None, False, f"unreadable: {exc}")

    file_hash = sha256_text(raw)
    observed_file_hash = spec.get("observed_file_hash")
    expected_span_hash = spec.get("expected_span_hash")
    mode = spec.get("mode", "exact_file")

    if mode == "exact_file":
        if file_hash == expected_span_hash:
            return FileCheckResult("current", raw, file_hash, file_hash, False)
        return FileCheckResult("changed", raw, file_hash, file_hash, False, "file bytes changed")

    if mode == "normalized_quote":
        norm_quote = normalize_ws(spec["quote"])
        norm_text = normalize_ws(raw)
        if norm_quote in norm_text:
            span_hash = sha256_text(norm_quote)
            if span_hash == expected_span_hash:
                outside = bool(observed_file_hash and file_hash != observed_file_hash)
                return FileCheckResult("current", norm_quote, span_hash, file_hash, outside)
        return FileCheckResult("changed", None, None, file_hash, False, "quoted passage no longer found")

    if mode == "regex_field":
        m = re.search(spec["pattern"], raw, flags=re.MULTILINE)
        if not m:
            return FileCheckResult("changed", None, None, file_hash, False, f"pattern {spec['pattern']!r} missing")
        group = spec.get("group", 1)
        extracted = normalize_ws(m.group(group))
        span_hash = sha256_text(extracted)
        if span_hash == expected_span_hash:
            outside = bool(observed_file_hash and file_hash != observed_file_hash)
            return FileCheckResult("current", extracted, span_hash, file_hash, outside)
        return FileCheckResult(
            "changed", extracted, span_hash, file_hash, False,
            f"extracted field changed to {extracted!r}",
        )

    if mode == "markdown_section":
        body = extract_markdown_section(raw, spec["heading"])
        if body is None:
            return FileCheckResult("changed", None, None, file_hash, False, f"heading {spec['heading']!r} missing")
        span_hash = sha256_text(body)
        if span_hash == expected_span_hash:
            outside = bool(observed_file_hash and file_hash != observed_file_hash)
            return FileCheckResult("current", body, span_hash, file_hash, outside)
        return FileCheckResult(
            "changed", body, span_hash, file_hash, False,
            f"section {spec['heading']!r} changed",
        )

    raise ValueError(f"Unknown file source mode: {mode}")


def observe_file_spec(
    path: Path | str,
    *,
    mode: str,
    quote: Optional[str] = None,
    pattern: Optional[str] = None,
    group: int = 1,
    heading: Optional[str] = None,
) -> tuple[dict[str, Any], str]:
    """Capture an initial verified file source spec and its canonical extracted text."""
    p = Path(path).resolve()
    raw = p.read_text(encoding="utf-8")
    file_hash = sha256_text(raw)

    if mode == "exact_file":
        extracted = raw
        span_hash = file_hash
        spec: dict[str, Any] = {
            "mode": mode,
            "path": str(p),
            "expected_span_hash": span_hash,
            "observed_file_hash": file_hash,
        }
        return spec, extracted

    if mode == "normalized_quote":
        if not quote:
            raise ValueError("normalized_quote requires quote")
        norm_quote = normalize_ws(quote)
        if norm_quote not in normalize_ws(raw):
            raise ValueError(f"Quote not found in {p}")
        span_hash = sha256_text(norm_quote)
        spec = {
            "mode": mode,
            "path": str(p),
            "quote": quote,
            "expected_span_hash": span_hash,
            "observed_file_hash": file_hash,
        }
        return spec, norm_quote

    if mode == "regex_field":
        if not pattern:
            raise ValueError("regex_field requires pattern")
        m = re.search(pattern, raw, flags=re.MULTILINE)
        if not m:
            raise ValueError(f"Pattern {pattern!r} not found in {p}")
        extracted = normalize_ws(m.group(group))
        span_hash = sha256_text(extracted)
        spec = {
            "mode": mode,
            "path": str(p),
            "pattern": pattern,
            "group": group,
            "expected_span_hash": span_hash,
            "observed_file_hash": file_hash,
        }
        return spec, extracted

    if mode == "markdown_section":
        if not heading:
            raise ValueError("markdown_section requires heading")
        body = extract_markdown_section(raw, heading)
        if body is None:
            raise ValueError(f"Heading {heading!r} not found in {p}")
        span_hash = sha256_text(body)
        spec = {
            "mode": mode,
            "path": str(p),
            "heading": heading,
            "expected_span_hash": span_hash,
            "observed_file_hash": file_hash,
        }
        return spec, body

    raise ValueError(f"Unknown file source mode: {mode}")


@dataclass(frozen=True)
class ClaimEvaluation:
    claim_key: str
    status: str  # current | conflicted | stale | missing | inadmissible
    value: Any
    value_hash: str
    active_values: tuple[Any, ...]
    active_origins: tuple[str, ...]
    stale_reasons: tuple[str, ...]
    modified_outside_span: bool


@dataclass(frozen=True)
class DerivationResult:
    target_id: str
    status: str  # current | conflicted | stale | missing_input | inadmissible
    value: Any
    value_hash: str
    recomputed: bool
    recompute_count: int
    explanation: dict[str, Any]


@dataclass(frozen=True)
class ThreadNotice:
    thread_id: str
    node_id: str
    kind: str  # changed | became_stale | became_conflicted | recovered
    old_status: str
    new_status: str
    old_value: Any
    new_value: Any
    why: list[str]


class DecisionBuildStore:
    """SQLite-backed Decision & Evidence Build System."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._rules: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                CREATE TABLE IF NOT EXISTS claims (
                    claim_key TEXT PRIMARY KEY,
                    predicate TEXT NOT NULL,
                    entity TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS supports (
                    support_id TEXT PRIMARY KEY,
                    claim_key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    value_hash TEXT NOT NULL,
                    basis TEXT NOT NULL,
                    origin_stream TEXT NOT NULL,
                    origin_event_id TEXT NOT NULL,
                    causal_ts INTEGER NOT NULL,
                    causal_seq INTEGER NOT NULL,
                    source_kind TEXT NOT NULL,
                    source_spec_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    retraction_reason TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_supports_claim ON supports(claim_key, status);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_supports_event
                    ON supports(claim_key, origin_stream, origin_event_id);

                CREATE TABLE IF NOT EXISTS origin_watermarks (
                    claim_key TEXT NOT NULL,
                    origin_stream TEXT NOT NULL,
                    max_causal_ts INTEGER NOT NULL,
                    max_causal_seq INTEGER NOT NULL,
                    latest_event_id TEXT NOT NULL,
                    latest_support_id TEXT NOT NULL,
                    PRIMARY KEY (claim_key, origin_stream)
                );

                CREATE TABLE IF NOT EXISTS derivations (
                    target_id TEXT PRIMARY KEY,
                    deps_json TEXT NOT NULL,
                    rule_name TEXT NOT NULL,
                    cached_input_digest TEXT,
                    cached_value_json TEXT,
                    cached_value_hash TEXT,
                    cached_status TEXT,
                    recompute_count INTEGER NOT NULL DEFAULT 0,
                    explanation_json TEXT
                );

                CREATE TABLE IF NOT EXISTS thread_subscriptions (
                    thread_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    last_delivered_hash TEXT NOT NULL,
                    last_delivered_status TEXT NOT NULL,
                    last_delivered_value_json TEXT NOT NULL,
                    PRIMARY KEY (thread_id, node_id)
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    detail_json TEXT NOT NULL
                );
                """
            )

    def _log(self, kind: str, detail: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO audit_log(kind, detail_json) VALUES (?, ?)",
            (kind, canonical_json(detail)),
        )

    def audit_events(self, kind: Optional[str] = None) -> list[dict[str, Any]]:
        if kind:
            rows = self._conn.execute(
                "SELECT id, kind, detail_json FROM audit_log WHERE kind=? ORDER BY id",
                (kind,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT id, kind, detail_json FROM audit_log ORDER BY id"
            ).fetchall()
        return [{"id": r["id"], "kind": r["kind"], "detail": json.loads(r["detail_json"])} for r in rows]

    @staticmethod
    def claim_key(predicate: str, entity: str) -> str:
        return f"{predicate}:{entity}"

    def ingest_observation(
        self,
        *,
        predicate: str,
        entity: str,
        value: Any,
        basis: str,
        origin_stream: str,
        origin_event_id: str,
        causal_ts: int,
        causal_seq: int = 0,
        source_kind: str = "atuin_event",
        source_spec: Optional[dict[str, Any]] = None,
        replace_same_origin: bool = True,
    ) -> dict[str, Any]:
        """Record an observation with exact-event deduplication and monotonic same-origin replacement.

        Returns dict with ``outcome`` in:
        - ``deduped_copy``: exact ``(claim_key, origin_stream, origin_event_id)`` already ingested.
        - ``rejected_stale_replay``: same ``origin_stream`` already has a newer or equal
          ``(causal_ts, causal_seq)`` from a different event.
        - ``asserted``: new support activated (superseding any earlier active support from
          the same ``origin_stream`` when ``replace_same_origin=True``).
        """
        if basis not in ALL_BASES:
            raise ValueError(f"Invalid basis: {basis}")
        ckey = self.claim_key(predicate, entity)
        val_json = canonical_json(value)
        val_hash = sha256_text(val_json)
        spec_json = canonical_json(source_spec or {})

        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO claims(claim_key, predicate, entity) VALUES (?, ?, ?)",
                (ckey, predicate, entity),
            )

            # 1. Exact event deduplication (Atuin forks, compaction copies, retried ingestion).
            dup = self._conn.execute(
                """
                SELECT support_id, status FROM supports
                WHERE claim_key=? AND origin_stream=? AND origin_event_id=?
                """,
                (ckey, origin_stream, origin_event_id),
            ).fetchone()
            if dup is not None:
                self._log(
                    "deduped_copy",
                    {
                        "claim_key": ckey,
                        "origin_stream": origin_stream,
                        "origin_event_id": origin_event_id,
                        "existing_support_id": dup["support_id"],
                    },
                )
                return {"outcome": "deduped_copy", "support_id": dup["support_id"], "claim_key": ckey}

            # 2. Monotonic causal watermark guard per (claim_key, origin_stream).
            wm = self._conn.execute(
                """
                SELECT max_causal_ts, max_causal_seq, latest_event_id, latest_support_id
                FROM origin_watermarks
                WHERE claim_key=? AND origin_stream=?
                """,
                (ckey, origin_stream),
            ).fetchone()
            incoming_order = (causal_ts, causal_seq)
            if replace_same_origin and wm is not None:
                current_order = (wm["max_causal_ts"], wm["max_causal_seq"])
                if incoming_order <= current_order:
                    self._log(
                        "rejected_stale_replay",
                        {
                            "claim_key": ckey,
                            "origin_stream": origin_stream,
                            "origin_event_id": origin_event_id,
                            "incoming": list(incoming_order),
                            "watermark": list(current_order),
                            "latest_event_id": wm["latest_event_id"],
                        },
                    )
                    return {
                        "outcome": "rejected_stale_replay",
                        "claim_key": ckey,
                        "watermark": current_order,
                        "incoming": incoming_order,
                    }

            # 3. Supersede earlier active supports from the SAME origin_stream only.
            superseded_ids: list[str] = []
            if replace_same_origin:
                rows = self._conn.execute(
                    """
                    SELECT support_id FROM supports
                    WHERE claim_key=? AND origin_stream=? AND status='active'
                    """,
                    (ckey, origin_stream),
                ).fetchall()
                superseded_ids = [r["support_id"] for r in rows]
                if superseded_ids:
                    self._conn.execute(
                        """
                        UPDATE supports
                        SET status='superseded', retraction_reason='superseded by newer event from same origin'
                        WHERE claim_key=? AND origin_stream=? AND status='active'
                        """,
                        (ckey, origin_stream),
                    )

            support_id = "sup_" + sha256_text(
                f"{ckey}|{origin_stream}|{origin_event_id}|{causal_ts}|{causal_seq}|{val_hash}"
            )[:16]
            self._conn.execute(
                """
                INSERT INTO supports(
                    support_id, claim_key, value_json, value_hash, basis,
                    origin_stream, origin_event_id, causal_ts, causal_seq,
                    source_kind, source_spec_json, status, retraction_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL)
                """,
                (
                    support_id,
                    ckey,
                    val_json,
                    val_hash,
                    basis,
                    origin_stream,
                    origin_event_id,
                    causal_ts,
                    causal_seq,
                    source_kind,
                    spec_json,
                ),
            )
            if wm is None or incoming_order > (wm["max_causal_ts"], wm["max_causal_seq"]):
                self._conn.execute(
                    """
                    INSERT INTO origin_watermarks(
                        claim_key, origin_stream, max_causal_ts, max_causal_seq,
                        latest_event_id, latest_support_id
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(claim_key, origin_stream) DO UPDATE SET
                        max_causal_ts=excluded.max_causal_ts,
                        max_causal_seq=excluded.max_causal_seq,
                        latest_event_id=excluded.latest_event_id,
                        latest_support_id=excluded.latest_support_id
                    """,
                    (ckey, origin_stream, causal_ts, causal_seq, origin_event_id, support_id),
                )
            self._log(
                "asserted",
                {
                    "claim_key": ckey,
                    "support_id": support_id,
                    "origin_stream": origin_stream,
                    "origin_event_id": origin_event_id,
                    "value": value,
                    "superseded": superseded_ids,
                },
            )
            return {
                "outcome": "asserted",
                "support_id": support_id,
                "claim_key": ckey,
                "superseded": superseded_ids,
            }

    def retract_support(self, support_id: str, reason: str) -> bool:
        with self._conn:
            cur = self._conn.execute(
                """
                UPDATE supports SET status='retracted', retraction_reason=?
                WHERE support_id=? AND status='active'
                """,
                (reason, support_id),
            )
            if cur.rowcount:
                self._log("retracted", {"support_id": support_id, "reason": reason})
                return True
            return False

    def evaluate_claim(
        self,
        claim_key: str,
        *,
        accepted_bases: frozenset[str] = ESTABLISHED_BASES,
    ) -> ClaimEvaluation:
        """Evaluate all active supports for claim_key against live file spans and basis rules."""
        rows = self._conn.execute(
            "SELECT * FROM supports WHERE claim_key=? AND status='active' ORDER BY causal_ts, causal_seq",
            (claim_key,),
        ).fetchall()
        if not rows:
            return ClaimEvaluation(claim_key, "missing", None, sha256_text("missing"), (), (), ("no active support",), False)

        admissible_entries: list[tuple[Any, str, str]] = []  # (value, value_hash, origin_stream)
        inadmissible_only = False
        stale_reasons: list[str] = []
        modified_outside_span = False

        for row in rows:
            spec = json.loads(row["source_spec_json"])
            if row["source_kind"] in ("file_span", "file_exact", "quote_in_file"):
                fres = check_file_source(spec)
                if fres.state != "current":
                    stale_reasons.append(f"{row['origin_stream']}: {fres.reason or fres.state}")
                    continue
                if fres.modified_outside_span:
                    modified_outside_span = True
            if row["basis"] not in accepted_bases:
                inadmissible_only = True
                continue
            val = json.loads(row["value_json"])
            admissible_entries.append((val, row["value_hash"], row["origin_stream"]))

        if not admissible_entries:
            if stale_reasons:
                status = "stale"
                h = sha256_text("stale:" + "|".join(sorted(stale_reasons)))
                return ClaimEvaluation(
                    claim_key, status, None, h, (), (), tuple(stale_reasons), modified_outside_span
                )
            if inadmissible_only:
                return ClaimEvaluation(
                    claim_key, "inadmissible", None, sha256_text("inadmissible"),
                    (), (), ("only non-admissible basis supports remain",), modified_outside_span,
                )
            return ClaimEvaluation(claim_key, "missing", None, sha256_text("missing"), (), (), ("no active support",), False)

        distinct_hashes: dict[str, Any] = {}
        origins: list[str] = []
        for val, vh, orig in admissible_entries:
            distinct_hashes.setdefault(vh, val)
            origins.append(orig)

        if len(distinct_hashes) > 1:
            ordered_vals = tuple(distinct_hashes[k] for k in sorted(distinct_hashes))
            conflict_hash = sha256_text("conflict:" + canonical_json(ordered_vals))
            return ClaimEvaluation(
                claim_key,
                "conflicted",
                list(ordered_vals),
                conflict_hash,
                ordered_vals,
                tuple(origins),
                tuple(stale_reasons),
                modified_outside_span,
            )

        only_hash, only_val = next(iter(distinct_hashes.items()))
        return ClaimEvaluation(
            claim_key,
            "current",
            only_val,
            only_hash,
            (only_val,),
            tuple(origins),
            tuple(stale_reasons),
            modified_outside_span,
        )

    def register_rule(self, name: str, fn: Callable[[dict[str, Any]], Any]) -> None:
        self._rules[name] = fn

    def define_derivation(self, target_id: str, deps: list[str], rule_name: str) -> None:
        if rule_name not in self._rules:
            raise KeyError(f"Rule {rule_name!r} not registered")
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO derivations(target_id, deps_json, rule_name)
                VALUES (?, ?, ?)
                ON CONFLICT(target_id) DO UPDATE SET
                    deps_json=excluded.deps_json,
                    rule_name=excluded.rule_name
                """,
                (target_id, canonical_json(deps), rule_name),
            )

    def build_derivation(
        self,
        target_id: str,
        *,
        accepted_bases: frozenset[str] = ESTABLISHED_BASES,
    ) -> DerivationResult:
        """Selectively rebuild target_id ONLY when its input digest changed (early cutoff)."""
        row = self._conn.execute("SELECT * FROM derivations WHERE target_id=?", (target_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown derivation target: {target_id}")
        deps: list[str] = json.loads(row["deps_json"])
        evals: dict[str, ClaimEvaluation] = {}
        outside_warnings: list[str] = []
        for dep in deps:
            if dep.startswith("derivation:"):
                up = self.build_derivation(dep[len("derivation:"):], accepted_bases=accepted_bases)
                evals[dep] = ClaimEvaluation(
                    claim_key=dep,
                    status=up.status,
                    value=up.value,
                    value_hash=up.value_hash,
                    active_values=(up.value,) if up.status == "current" else (),
                    active_origins=(dep,),
                    stale_reasons=tuple(up.explanation.get("reasons", [])) if up.status != "current" else (),
                    modified_outside_span=bool(up.explanation.get("outside_span_warnings")),
                )
                outside_warnings.extend(up.explanation.get("outside_span_warnings", []))
            else:
                ev = self.evaluate_claim(dep, accepted_bases=accepted_bases)
                evals[dep] = ev
                if ev.modified_outside_span:
                    outside_warnings.append(dep)

        input_signature = {
            dep: {"status": ev.status, "value_hash": ev.value_hash}
            for dep, ev in evals.items()
        }
        input_digest = sha256_text(canonical_json(input_signature))
        outside_warnings = sorted(set(outside_warnings))

        # Early cutoff: identical input statuses and canonical value hashes -> zero recomputation!
        if row["cached_input_digest"] == input_digest and row["cached_status"] is not None:
            explanation = json.loads(row["explanation_json"] or "{}")
            explanation["outside_span_warnings"] = outside_warnings
            return DerivationResult(
                target_id=target_id,
                status=row["cached_status"],
                value=json.loads(row["cached_value_json"]) if row["cached_value_json"] is not None else None,
                value_hash=row["cached_value_hash"],
                recomputed=False,
                recompute_count=row["recompute_count"],
                explanation=explanation,
            )

        # Otherwise recompute ONLY this target.
        non_current = {dep: ev for dep, ev in evals.items() if ev.status != "current"}
        if non_current:
            statuses = {ev.status for ev in non_current.values()}
            if "conflicted" in statuses:
                new_status = "conflicted"
            elif "stale" in statuses:
                new_status = "stale"
            elif "inadmissible" in statuses:
                new_status = "inadmissible"
            else:
                new_status = "missing_input"
            new_value = None
            reasons = [
                f"{dep} is {ev.status}" + (f" ({'; '.join(ev.stale_reasons)})" if ev.stale_reasons else "")
                for dep, ev in non_current.items()
            ]
        else:
            rule_fn = self._rules[row["rule_name"]]
            inputs = {dep: ev.value for dep, ev in evals.items()}
            new_value = rule_fn(inputs)
            new_status = "current"
            reasons = [f"{dep}={ev.value!r}" for dep, ev in evals.items()]

        new_value_json = canonical_json(new_value)
        new_value_hash = sha256_text(f"{new_status}:{new_value_json}")
        new_count = row["recompute_count"] + 1
        explanation = {
            "deps": {
                dep: {
                    "status": ev.status,
                    "value": ev.value,
                    "origins": list(ev.active_origins),
                    "stale_reasons": list(ev.stale_reasons),
                }
                for dep, ev in evals.items()
            },
            "reasons": reasons,
            "outside_span_warnings": outside_warnings,
        }
        with self._conn:
            self._conn.execute(
                """
                UPDATE derivations
                SET cached_input_digest=?, cached_value_json=?, cached_value_hash=?,
                    cached_status=?, recompute_count=?, explanation_json=?
                WHERE target_id=?
                """,
                (
                    input_digest,
                    new_value_json,
                    new_value_hash,
                    new_status,
                    new_count,
                    canonical_json(explanation),
                    target_id,
                ),
            )
        return DerivationResult(
            target_id=target_id,
            status=new_status,
            value=new_value,
            value_hash=new_value_hash,
            recomputed=True,
            recompute_count=new_count,
            explanation=explanation,
        )

    def _evaluate_node(self, node_id: str) -> tuple[str, Any, str, list[str]]:
        if node_id.startswith("derivation:"):
            res = self.build_derivation(node_id[len("derivation:"):])
            return res.status, res.value, res.value_hash, list(res.explanation.get("reasons", []))
        ev = self.evaluate_claim(node_id)
        why = list(ev.stale_reasons) if ev.stale_reasons else [f"{node_id}={ev.value!r} ({ev.status})"]
        return ev.status, ev.value, ev.value_hash, why

    def subscribe_thread(self, thread_id: str, node_id: str) -> tuple[str, Any]:
        """Record that thread_id consumed node_id at its current evaluated value/hash."""
        status, value, value_hash, _ = self._evaluate_node(node_id)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO thread_subscriptions(
                    thread_id, node_id, last_delivered_hash,
                    last_delivered_status, last_delivered_value_json
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(thread_id, node_id) DO UPDATE SET
                    last_delivered_hash=excluded.last_delivered_hash,
                    last_delivered_status=excluded.last_delivered_status,
                    last_delivered_value_json=excluded.last_delivered_value_json
                """,
                (thread_id, node_id, value_hash, status, canonical_json(value)),
            )
        return status, value

    def poll_thread_notices(self, thread_id: str, *, consume: bool = True) -> list[ThreadNotice]:
        """Return one-shot notices ONLY for nodes this specific thread subscribed to that changed."""
        rows = self._conn.execute(
            "SELECT * FROM thread_subscriptions WHERE thread_id=? ORDER BY node_id",
            (thread_id,),
        ).fetchall()
        notices: list[ThreadNotice] = []
        updates: list[tuple[str, str, str, str, str]] = []
        for row in rows:
            node_id = row["node_id"]
            old_hash = row["last_delivered_hash"]
            old_status = row["last_delivered_status"]
            old_value = json.loads(row["last_delivered_value_json"])
            new_status, new_value, new_hash, why = self._evaluate_node(node_id)
            if new_hash == old_hash and new_status == old_status:
                continue
            if new_status == "conflicted":
                kind = "became_conflicted"
            elif new_status in ("stale", "missing", "missing_input", "inadmissible"):
                kind = "became_stale"
            elif old_status != "current" and new_status == "current":
                kind = "recovered"
            else:
                kind = "changed"
            notices.append(
                ThreadNotice(
                    thread_id=thread_id,
                    node_id=node_id,
                    kind=kind,
                    old_status=old_status,
                    new_status=new_status,
                    old_value=old_value,
                    new_value=new_value,
                    why=why,
                )
            )
            updates.append((new_hash, new_status, canonical_json(new_value), thread_id, node_id))

        if consume and updates:
            with self._conn:
                self._conn.executemany(
                    """
                    UPDATE thread_subscriptions
                    SET last_delivered_hash=?, last_delivered_status=?, last_delivered_value_json=?
                    WHERE thread_id=? AND node_id=?
                    """,
                    updates,
                )
        return notices

    def restore_thread_snapshot(self, thread_id: str) -> dict[str, dict[str, Any]]:
        """Post-compaction restore (mirrors goal-bookmark.py SessionStart): return current truth for
        all subscribed nodes of this thread and advance its cursors to match."""
        rows = self._conn.execute(
            "SELECT node_id FROM thread_subscriptions WHERE thread_id=? ORDER BY node_id",
            (thread_id,),
        ).fetchall()
        snapshot: dict[str, dict[str, Any]] = {}
        for row in rows:
            node_id = row["node_id"]
            status, value, value_hash, why = self._evaluate_node(node_id)
            snapshot[node_id] = {"status": status, "value": value, "why": why}
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE thread_subscriptions
                    SET last_delivered_hash=?, last_delivered_status=?, last_delivered_value_json=?
                    WHERE thread_id=? AND node_id=?
                    """,
                    (value_hash, status, canonical_json(value), thread_id, node_id),
                )
        return snapshot


# ── CLI Entrypoint ────────────────────────────────────────────────────

def _cli_main() -> int:
    import argparse, os, sys, time
    parser = argparse.ArgumentParser(description="Opt-in Decision & Evidence Build System (SQLite WAL).")
    parser.add_argument("--db", default=None, help="Override SQLite DB path.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_a = sub.add_parser("assert", help="Assert a keyed claim (optionally anchored to a file section/quote/regex).")
    p_a.add_argument("claim_key")
    p_a.add_argument("value", help="JSON value or plain string.")
    p_a.add_argument("--basis", choices=sorted(ALL_BASES), default="user_assertion")
    p_a.add_argument("--origin", default="manual")
    p_a.add_argument("--event-id", default=None)
    p_a.add_argument("--ts", type=int, default=None)
    p_a.add_argument("--file", default=None)
    p_a.add_argument("--mode", choices=("exact_file", "markdown_section", "normalized_quote", "regex_field"), default="exact_file")
    p_a.add_argument("--heading", default=None)
    p_a.add_argument("--quote", default=None)
    p_a.add_argument("--pattern", default=None)

    p_c = sub.add_parser("check", help="Evaluate one claim key against live file spans and basis rules.")
    p_c.add_argument("claim_key")

    p_s = sub.add_parser("subscribe", help="Subscribe a thread to a claim or derivation node.")
    p_s.add_argument("node_id")
    p_s.add_argument("--thread", default=None)

    p_n = sub.add_parser("notices", help="Poll one-shot change notices for a thread.")
    p_n.add_argument("--thread", default=None)
    p_n.add_argument("--peek", action="store_true")

    p_r = sub.add_parser("restore", help="Restore current truth for all nodes subscribed by a thread.")
    p_r.add_argument("--thread", default=None)

    args = parser.parse_args()
    db_path = Path(args.db).expanduser() if args.db else (Path.home() / ".local/state/agent-learning/decision-claims.sqlite")
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = DecisionBuildStore(db_path)
    try:
        if args.cmd == "assert":
            try:
                val = json.loads(args.value)
            except json.JSONDecodeError:
                val = args.value
            ts = args.ts if args.ts is not None else int(time.time() * 1000)
            eid = args.event_id or f"ev_{ts}_{sha256_text(str(val))[:8]}"
            source_kind = "chat_message"
            spec: dict[str, Any] = {}
            if args.file:
                fpath = Path(args.file).expanduser().resolve()
                raw = fpath.read_text(encoding="utf-8")
                obs_hash = sha256_text(raw)
                if args.mode == "markdown_section":
                    source_kind = "file_span"
                    extracted = extract_markdown_section(raw, args.heading or "")
                    if extracted is None:
                        raise SystemExit(f"Heading not found: {args.heading}")
                    spec = {"path": str(fpath), "mode": "markdown_section", "heading": args.heading, "expected_span_hash": sha256_text(extracted), "observed_file_hash": obs_hash}
                elif args.mode == "normalized_quote":
                    source_kind = "quote_in_file"
                    nq = normalize_ws(args.quote or "")
                    spec = {"path": str(fpath), "mode": "normalized_quote", "quote": nq, "expected_span_hash": sha256_text(nq), "observed_file_hash": obs_hash}
                elif args.mode == "regex_field":
                    source_kind = "file_span"
                    m = re.search(args.pattern or "", raw, flags=re.MULTILINE)
                    if not m:
                        raise SystemExit(f"Pattern not matched: {args.pattern}")
                    ex = normalize_ws(m.group(1))
                    spec = {"path": str(fpath), "mode": "regex_field", "pattern": args.pattern, "group": 1, "expected_span_hash": sha256_text(ex), "observed_file_hash": obs_hash}
                else:
                    source_kind = "file_exact"
                    spec = {"path": str(fpath), "mode": "exact_file", "expected_span_hash": obs_hash, "observed_file_hash": obs_hash}
            res = db.assert_support(
                args.claim_key, val, basis=args.basis, origin_stream=args.origin,
                origin_event_id=eid, causal_ts=ts, source_kind=source_kind, source_spec=spec,
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0
        if args.cmd == "check":
            ev = db.evaluate_claim(args.claim_key)
            print(json.dumps({
                "claim_key": ev.claim_key, "status": ev.status, "value": ev.value,
                "origins": list(ev.origins), "stale_reasons": list(ev.stale_reasons),
                "modified_outside_span": ev.modified_outside_span,
            }, ensure_ascii=False))
            return 0 if ev.status == "current" else 1
        thread = args.thread or os.environ.get("T3CODE_THREAD_ID") or "manual"
        if args.cmd == "subscribe":
            st, val = db.subscribe_thread(thread, args.node_id)
            print(json.dumps({"thread": thread, "node_id": args.node_id, "status": st, "value": val}, ensure_ascii=False))
            return 0
        if args.cmd == "notices":
            ns = db.poll_thread_notices(thread, consume=not args.peek)
            print(json.dumps([
                {"node_id": n.node_id, "kind": n.kind, "old_status": n.old_status, "new_status": n.new_status,
                 "old_value": n.old_value, "new_value": n.new_value, "why": n.why}
                for n in ns
            ], ensure_ascii=False))
            return 0
        if args.cmd == "restore":
            print(json.dumps(db.restore_thread_snapshot(thread), ensure_ascii=False))
            return 0
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
