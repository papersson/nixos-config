#!/usr/bin/env python3
"""Deterministic 5-tier respawn guard + 2-strike block-loop breaker (stdlib-only CLI).

Ported from Hermes Agent's ``hermes_cli/kanban_db_respawn_guard.py``,
``agent/retry_utils.py`` (``reset_instant_from_message``), and
``hermes_cli/kanban_db.py`` (``_route_block`` / ``BLOCK_RECURRENCE_LIMIT = 2``).

Designed as a lightweight, zero-daemon SQLite state guard for unattended
``t3 workflow`` runs, T3 ``scheduled_tasks.gate_script``, and ``labjob`` wrappers.

Guard priority order (``check``):
  0. ``block_loop_escalated``   Task hit 2-strike same-``block_kind`` recurrence -> ``triage``.
  1. ``infrastructure_cooldown`` Host/config refusal; flat cooldown, zero retry penalty.
  2. ``rate_limit_cooldown``    Exit 75 (``EX_TEMPFAIL``); honours provider reset instant
                                (up to 14d) or exponential backoff per same-route streak
                                (up to 6h); transient 5xx/timeouts stay flat; lifted
                                immediately on route change or operator unblock; zero
                                retry penalty.
  3. ``blocker_auth``           Exit 78 (``EX_CONFIG``) 1-strike park, or curated auth/quota
                                regex over latest non-crash run's own error while
                                ``last_failure_error`` latch is set (cleared by ``unblock``).
  4. ``recent_success``         (ready lane only) Completed run within 1h unless re-queued.
  5. ``active_pr``              (ready lane only) PR URL recorded within 24h unless an
                                inter-route handoff or ``changes_requested`` followed it
                                strictly after the PR timestamp.

Exit codes for ``check``:
  0  Allowed to spawn.
  1  Guarded / held / parked (see JSON ``guard`` and ``detail``).
  2  CLI / DB error.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

UTC = timezone.utc

EXIT_ALLOW = 0
EXIT_GUARDED = 1
EXIT_ERROR = 2

EX_TEMPFAIL = 75
EX_CONFIG = 78

DEFAULT_DB_PATH = Path.home() / ".local" / "state" / "agent-learning" / "respawn-guard.sqlite"

DEFAULT_BASE_COOLDOWN_S = 300        # 5 minutes
DEFAULT_MAX_COOLDOWN_S = 21600       # 6 hours
DEFAULT_RESET_MAX_S = 1209600        # 14 days
DEFAULT_SUCCESS_WINDOW_S = 3600      # 1 hour
DEFAULT_PR_WINDOW_S = 86400          # 24 hours
BLOCK_RECURRENCE_LIMIT = 2

VALID_BLOCK_KINDS = frozenset({"needs_input", "capability", "transient", "dependency"})
_QUOTA_BACKOFF_REASONS = frozenset({"rate_limit", "upstream_rate_limit", "billing"})
_STAMPING_OUTCOMES = frozenset({"blocker_auth", "failed", "timed_out", "gave_up"})

_QUOTA_TEXT_RE = re.compile(
    r"\b(rate[\s_\-]?limit|429|402|quota|billing|usage[\s_\-]?(?:limit|window)|"
    r"daily[\s_\-]?limit|weekly[\s_\-]?limit|credits?\s+exhausted|too\s+many\s+requests)\b",
    re.IGNORECASE,
)
_TEMPORARY_TEXT_RE = re.compile(
    r"\b(500|502|503|504|529|overloaded|server[\s_\-]?error|service[\s_\-]?unavailable|"
    r"bad[\s_\-]?gateway|timed?[\s_\-]?out|timeout|temporarily[\s_\-]?unavailable)\b",
    re.IGNORECASE,
)

# Curated auth/quota blocker pattern (Hermes #117009: explicitly avoids open `auth\w*`
# so ordinary prose like "author"/"authored"/"authoritative" never parks a healthy task).
_RESPAWN_BLOCKER_RE = re.compile(
    r"\b(quota|rate[\s_\-]?limit|429|403|401|"
    r"auth|authenticat(?:e|es|ed|ing|ion)|authoriz(?:e|es|ed|ing|ation)|"
    r"authoris(?:e|es|ed|ing|ation)|authz|"
    r"unauthorized|forbidden|billing|subscription|"
    r"access[\s_]denied|permission[\s_]denied|"
    r"invalid[\s_]api[\s_]key)\b",
    re.IGNORECASE,
)

_PR_URL_RE = re.compile(
    r"https?://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*",
    re.IGNORECASE,
)

# --- Provider reset-instant parsing (ported from Hermes agent/retry_utils.py) ---

_MONTH_NUMBERS = {
    name: idx
    for idx, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}
_LIMIT_CONTEXT_RE = re.compile(r"rate[\s_-]?limit|limit|quota|usage|window|429", re.IGNORECASE)
_UNIT_END = r"(?![a-z])"

_ABSOLUTE_RESET_RE = re.compile(
    r"resets?\s+(?:at\s+)?(?:"
    r"(?P<iso>\d{4}-\d{2}-\d{2})[T ](?P<iso_time>\d{2}:\d{2}(?::\d{2})?)"
    r"(?P<iso_zone>Z|[+-]\d{2}:?\d{2})?"
    r"|(?:(?P<mon>[a-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>am|pm)?)"
    r")(?:\s*\((?P<zone>[A-Za-z][A-Za-z0-9_+\-/]*)\))?",
    re.IGNORECASE,
)
_TIME_FIRST_RESET_RE = re.compile(
    r"resets?\s+(?:at\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>am|pm)?"
    r"(?:\s*\((?P<zone>[A-Za-z][A-Za-z0-9_+\-/]*)\))?"
    r"\s+on\s+(?P<mon>[a-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})\b"
    r"(?:\s*\((?P<zone_after>[A-Za-z][A-Za-z0-9_+\-/]*)\))?",
    re.IGNORECASE,
)
_CLOCK_IN_DELTA_RE = (
    r"(?:\s*\(\s*in\s*~?\s*"
    rf"(?:(?P<in_d>\d+)\s*(?:d|day|days){_UNIT_END}\s*,?\s*)?"
    rf"(?:(?P<in_h>\d+)\s*(?:h|hr|hrs|hour|hours){_UNIT_END}\s*,?\s*)?"
    rf"(?:(?P<in_m>\d+)\s*(?:m|min|mins|minute|minutes){_UNIT_END}\s*,?\s*)?"
    rf"(?:(?P<in_s>\d+)\s*(?:s|sec|secs|second|seconds){_UNIT_END})?"
    r"\s*\))?"
)
_CLOCK_RESET_RE = re.compile(
    r"resets?\s+(?:at\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>am|pm)?"
    r"(?!\s+\d{1,2}:\d{2})(?=[\s(]|[.,;]|$)"
    r"(?:\s*\((?P<zone>[A-Za-z][A-Za-z0-9_+\-/]*)\))?"
    + _CLOCK_IN_DELTA_RE,
    re.IGNORECASE,
)
_TRAILING_ON_DATE_RE = re.compile(
    r"\s+on\s+(?:[A-Za-z]{3,9}\.?\s+\d{1,2}|\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
_RESETS_IN_SECONDS_FIELD_RE = re.compile(
    r"\bresets_in_seconds['\"]?\s*[:=]\s*(?P<quote>['\"]?)(\d+(?:\.\d+)?)(?P=quote)(?=\s*[,}\]]|\s*$)",
    re.IGNORECASE,
)
_RESETS_IN_RE = re.compile(
    r"(?:resets?|try\s+again|retry|available(?:\s+again)?)\s+(?:in|after)\s+"
    rf"(?:(\d+(?:\.\d+)?)\s*(?:d|day|days){_UNIT_END}\s*,?\s*)?"
    rf"(?:(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours){_UNIT_END}\s*,?\s*)?"
    rf"(?:(\d+(?:\.\d+)?)\s*(?:m|min|mins|minute|minutes){_UNIT_END}\s*,?\s*)?"
    rf"(?:(\d+(?:\.\d+)?)\s*(?:s|sec|secs|second|seconds){_UNIT_END})?",
    re.IGNORECASE,
)


def _iso_utc(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(epoch)))


def _finite_positive_float(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        fval = float(value)
        if math.isfinite(fval) and fval > 0:
            return fval
    return None


def _resolve_zone(name: Optional[str]):
    if not name:
        return datetime.now().astimezone().tzinfo
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        return None


def _parse_clock_hm(
    hour_str: str, minute_str: Optional[str], meridiem_str: Optional[str]
) -> Optional[tuple[int, int]]:
    meridiem = (meridiem_str or "").lower()
    if minute_str is None and not meridiem:
        return None
    try:
        hour = int(hour_str)
        minute = int(minute_str or 0)
    except (TypeError, ValueError):
        return None
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        hour = (hour % 12) + (12 if meridiem == "pm" else 0)
    elif hour > 23:
        return None
    return (hour, minute) if 0 <= minute <= 59 else None


def _dated_reset_instant(
    match: re.Match[str], now: float, zone_name: Optional[str], horizon: float
) -> Optional[float]:
    month = _MONTH_NUMBERS.get((match.group("mon") or "").lower()[:3])
    hm = _parse_clock_hm(match.group("hour"), match.group("minute"), match.group("meridiem"))
    tzinfo = _resolve_zone(zone_name)
    if month is None or hm is None or tzinfo is None:
        return None
    try:
        local_now = datetime.fromtimestamp(now, tz=tzinfo)
        instant = datetime(local_now.year, month, int(match.group("day")), hm[0], hm[1], tzinfo=tzinfo)
        if instant.timestamp() < now - 86400.0:
            instant = instant.replace(year=instant.year + 1)
    except (TypeError, ValueError, OverflowError):
        return None
    epoch = instant.timestamp()
    return epoch if now - 86400.0 < epoch <= now + horizon else None


def _absolute_reset_instant(match: re.Match[str], now: float, horizon: float) -> Optional[float]:
    if not match.group("iso"):
        return _dated_reset_instant(match, now, match.group("zone"), horizon)
    try:
        instant = datetime.fromisoformat(f"{match.group('iso')}T{match.group('iso_time')}")
        designator = match.group("iso_zone")
        if designator:
            tzinfo = (
                UTC
                if designator.upper() == "Z"
                else datetime.strptime(designator.replace(":", ""), "%z").tzinfo
            )
        else:
            tzinfo = _resolve_zone(match.group("zone"))
        if tzinfo is None:
            return None
        epoch = instant.replace(tzinfo=tzinfo).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None
    return epoch if now - 86400.0 < epoch <= now + horizon else None


def _clock_reset_instant(match: re.Match[str], now: float, _horizon: float) -> Optional[float]:
    if _TRAILING_ON_DATE_RE.match(match.string, match.end()):
        return None
    delta_parts = (match.group("in_d"), match.group("in_h"), match.group("in_m"), match.group("in_s"))
    if any(delta_parts):
        days, hours, minutes, seconds = (int(p or 0) for p in delta_parts)
        return now + days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds
    hm = _parse_clock_hm(match.group("hour"), match.group("minute"), match.group("meridiem"))
    if hm is None:
        return None
    tzinfo = _resolve_zone(match.group("zone"))
    if tzinfo is None:
        return None
    local_now = datetime.fromtimestamp(now, tz=tzinfo)
    instant = local_now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    if instant.timestamp() < now - 60.0:
        instant += timedelta(days=1)
    return instant.timestamp()


def reset_instant_from_message(
    message: Optional[str], *, now: Optional[float] = None, horizon: float = DEFAULT_RESET_MAX_S
) -> Optional[float]:
    """Parse provider quota reset instant (epoch seconds) from error text, or None."""
    if not message:
        return None
    text = str(message)
    ref = time.time() if now is None else float(now)

    # 1. Explicit absolute / dated / clock-with-delta expressions preceded by limit context.
    for pattern, parser in (
        (_ABSOLUTE_RESET_RE, _absolute_reset_instant),
        (
            _TIME_FIRST_RESET_RE,
            lambda m, r, h: _dated_reset_instant(m, r, m.group("zone") or m.group("zone_after"), h),
        ),
        (_CLOCK_RESET_RE, _clock_reset_instant),
    ):
        for match in pattern.finditer(text):
            context = text[max(0, match.start() - 90) : match.start()]
            if not _LIMIT_CONTEXT_RE.search(context):
                continue
            instant = parser(match, ref, horizon)
            if instant is not None and ref - 86400.0 < instant <= ref + horizon:
                return instant

    # 2. Structured `resets_in_seconds: N` field.
    m_field = _RESETS_IN_SECONDS_FIELD_RE.search(text)
    if m_field:
        secs = float(m_field.group(2))
        if math.isfinite(secs) and 0 < secs <= horizon:
            return ref + secs

    # 3. Relative "resets in 4hr 5min" / "try again in 15m" when limit context is present.
    if _LIMIT_CONTEXT_RE.search(text):
        for m_rel in _RESETS_IN_RE.finditer(text):
            if not any(m_rel.groups()):
                continue
            days, hours, minutes, seconds = (float(g or 0) for g in m_rel.groups())
            secs = days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds
            if math.isfinite(secs) and 0 < secs <= horizon:
                return ref + secs
    return None


def is_temporary_rate_limit(failure_reason: Optional[str], error_text: Optional[str]) -> bool:
    """True for transient non-quota exit-75 errors (5xx, timeout, overload) -> flat cooldown."""
    if isinstance(failure_reason, str) and failure_reason.strip():
        return failure_reason.strip() not in _QUOTA_BACKOFF_REASONS
    if not error_text:
        return False
    return bool(_TEMPORARY_TEXT_RE.search(error_text) and not _QUOTA_TEXT_RE.search(error_text))


# --- SQLite Storage ---

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id              TEXT PRIMARY KEY,
    status               TEXT NOT NULL DEFAULT 'ready',
    route                TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_failure_error   TEXT,
    block_kind           TEXT,
    block_recurrences    INTEGER NOT NULL DEFAULT 0,
    updated_at           INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS task_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id        TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    outcome        TEXT NOT NULL,
    exit_code      INTEGER,
    route          TEXT,
    failure_reason TEXT,
    quota_resets_at REAL,
    error          TEXT,
    ended_at       INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_runs_task_ended
    ON task_runs (task_id, ended_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS task_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    run_id     INTEGER,
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_events_task_kind
    ON task_events (task_id, kind, created_at DESC, id DESC);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(_SCHEMA)
    return conn


def _ensure_task(conn: sqlite3.Connection, task_id: str, now: int, route: Optional[str] = None) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO tasks (task_id, status, route, updated_at) VALUES (?, 'ready', ?, ?)",
            (task_id, route, now),
        )
        row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return row


def _append_event(
    conn: sqlite3.Connection,
    task_id: str,
    kind: str,
    payload: dict[str, Any],
    now: int,
    *,
    run_id: Optional[int] = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
        (task_id, run_id, kind, json.dumps(payload, sort_keys=True), now),
    )
    return int(cur.lastrowid)


def route_block(
    kind: Optional[str],
    reason: Optional[str],
    *,
    prev_kind: Optional[str],
    prev_recurrences: int,
    has_open_parent: bool = False,
    recurrence_limit: int = BLOCK_RECURRENCE_LIMIT,
) -> dict[str, Any]:
    """Port of Hermes ``kanban_db._route_block`` + dependency re-kinding.

    - ``dependency`` with an open parent parks in ``todo`` (no recurrence count).
    - ``dependency`` with NO open parent is re-kinded to sticky ``needs_input``
      (preventing context-free respawn loops).
    - Every other kind increments ``block_recurrences`` when ``prev_kind == kind``
      (and resets to 1 when switching block kinds). At ``recurrence_limit`` (default 2),
      routes to ``triage`` with ``event_kind = 'block_loop_detected'``.
    """
    if kind is not None and kind not in VALID_BLOCK_KINDS:
        raise ValueError(f"block_kind must be one of {sorted(VALID_BLOCK_KINDS)} or None")

    requested_kind = kind
    rekind_reason = None
    if kind == "dependency" and not has_open_parent:
        kind = "needs_input"
        rekind_reason = "no_open_parent"

    if kind == "dependency":
        return {
            "status": "todo",
            "event_kind": "dependency_wait",
            "block_kind": kind,
            "block_recurrences": prev_recurrences,
            "escalated": False,
            "payload": {"kind": kind, "reason": reason},
        }

    recurrences = (prev_recurrences + 1) if (prev_recurrences > 0 and prev_kind == kind) else 1
    payload: dict[str, Any] = {"kind": kind, "reason": reason, "recurrences": recurrences}
    if rekind_reason:
        payload["requested_kind"] = requested_kind
        payload["rekind_reason"] = rekind_reason

    if recurrences >= recurrence_limit:
        payload["limit"] = recurrence_limit
        return {
            "status": "triage",
            "event_kind": "block_loop_detected",
            "block_kind": kind,
            "block_recurrences": recurrences,
            "escalated": True,
            "payload": payload,
        }
    return {
        "status": "blocked",
        "event_kind": "blocked",
        "block_kind": kind,
        "block_recurrences": recurrences,
        "escalated": False,
        "payload": payload,
    }


def classify_exit_code(
    exit_code: int, *, infrastructure: bool = False, crashed: bool = False
) -> str:
    if infrastructure:
        return "infrastructure"
    if exit_code == 0:
        return "completed"
    if exit_code == EX_TEMPFAIL:
        return "rate_limit"
    if exit_code == EX_CONFIG:
        return "blocker_auth"
    if crashed:
        return "crashed"
    return "failed"


def record_run(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    outcome: Optional[str] = None,
    exit_code: Optional[int] = None,
    infrastructure: bool = False,
    crashed: bool = False,
    route: Optional[str] = None,
    failure_reason: Optional[str] = None,
    error: Optional[str] = None,
    resets_at: Optional[float] = None,
    pr_url: Optional[str] = None,
    block_kind: Optional[str] = None,
    has_open_parent: bool = False,
    now: Optional[int] = None,
) -> dict[str, Any]:
    """Record a run outcome (or explicit block) in one atomic transaction."""
    ts = int(time.time()) if now is None else int(now)

    if outcome is None:
        if block_kind is not None:
            outcome = "blocked"
        elif infrastructure:
            outcome = "infrastructure"
        elif exit_code is not None:
            outcome = classify_exit_code(exit_code, infrastructure=infrastructure, crashed=crashed)
        else:
            raise ValueError("Provide --outcome, --exit-code, --infrastructure, or --block-kind")

    valid_outcomes = {
        "completed",
        "infrastructure",
        "rate_limit",
        "blocker_auth",
        "failed",
        "crashed",
        "blocked",
    }
    if outcome not in valid_outcomes:
        raise ValueError(f"outcome must be one of {sorted(valid_outcomes)}")

    conn.execute("BEGIN IMMEDIATE")
    try:
        task = _ensure_task(conn, task_id, ts, route=route)
        eff_route = route if route is not None else task["route"]

        parsed_reset: Optional[float] = None
        if outcome == "rate_limit":
            if not is_temporary_rate_limit(failure_reason, error):
                explicit = _finite_positive_float(resets_at)
                if explicit is not None:
                    parsed_reset = explicit if (explicit <= ts or (explicit - ts) <= DEFAULT_RESET_MAX_S) else None
                else:
                    parsed_reset = reset_instant_from_message(error, now=ts)

        cur = conn.execute(
            """
            INSERT INTO task_runs (task_id, outcome, exit_code, route, failure_reason, quota_resets_at, error, ended_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (task_id, outcome, exit_code, eff_route, failure_reason, parsed_reset, error, ts),
        )
        run_id = int(cur.lastrowid)

        result_extra: dict[str, Any] = {}

        if outcome == "completed":
            conn.execute(
                """
                UPDATE tasks
                   SET status = 'completed',
                       route = COALESCE(?, route),
                       consecutive_failures = 0,
                       last_failure_error = NULL,
                       block_kind = NULL,
                       block_recurrences = 0,
                       updated_at = ?
                 WHERE task_id = ?
                """,
                (route, ts, task_id),
            )
            _append_event(conn, task_id, "completed", {"route": eff_route}, ts, run_id=run_id)
        elif outcome == "infrastructure":
            # Zero retry penalty: never increments consecutive_failures and never touches last_failure_error.
            conn.execute(
                "UPDATE tasks SET status = 'ready', route = COALESCE(?, route), updated_at = ? WHERE task_id = ?",
                (route, ts, task_id),
            )
            _append_event(
                conn, task_id, "infrastructure_refused", {"error": error, "route": eff_route}, ts, run_id=run_id
            )
        elif outcome == "rate_limit":
            # Zero retry penalty: quota walls are not the task's failure.
            conn.execute(
                "UPDATE tasks SET status = 'ready', route = COALESCE(?, route), updated_at = ? WHERE task_id = ?",
                (route, ts, task_id),
            )
            _append_event(
                conn,
                task_id,
                "rate_limited",
                {
                    "route": eff_route,
                    "failure_reason": failure_reason,
                    "quota_resets_at": parsed_reset,
                },
                ts,
                run_id=run_id,
            )
        elif outcome == "blocker_auth":
            # 1-strike park on exit 78 (EX_CONFIG).
            stamp = error or "exit 78 (EX_CONFIG): auth/configuration blocker"
            conn.execute(
                """
                UPDATE tasks
                   SET status = 'blocked',
                       route = COALESCE(?, route),
                       consecutive_failures = consecutive_failures + 1,
                       last_failure_error = ?,
                       updated_at = ?
                 WHERE task_id = ?
                """,
                (route, stamp, ts, task_id),
            )
            _append_event(
                conn, task_id, "blocker_auth_parked", {"error": stamp, "route": eff_route}, ts, run_id=run_id
            )
        elif outcome == "blocked":
            routed = route_block(
                block_kind,
                error,
                prev_kind=task["block_kind"],
                prev_recurrences=int(task["block_recurrences"] or 0),
                has_open_parent=has_open_parent,
            )
            conn.execute(
                """
                UPDATE tasks
                   SET status = ?,
                       route = COALESCE(?, route),
                       block_kind = ?,
                       block_recurrences = ?,
                       updated_at = ?
                 WHERE task_id = ?
                """,
                (routed["status"], route, routed["block_kind"], routed["block_recurrences"], ts, task_id),
            )
            _append_event(conn, task_id, routed["event_kind"], routed["payload"], ts, run_id=run_id)
            result_extra["block_routing"] = routed
        else:
            # failed or crashed
            stamp = error or f"run ended with {outcome} (exit_code={exit_code})"
            conn.execute(
                """
                UPDATE tasks
                   SET status = 'ready',
                       route = COALESCE(?, route),
                       consecutive_failures = consecutive_failures + 1,
                       last_failure_error = ?,
                       updated_at = ?
                 WHERE task_id = ?
                """,
                (route, stamp, ts, task_id),
            )
            _append_event(
                conn,
                task_id,
                outcome,
                {"exit_code": exit_code, "error": stamp, "route": eff_route},
                ts,
                run_id=run_id,
            )

        if pr_url:
            if not _PR_URL_RE.search(pr_url):
                raise ValueError(f"Invalid GitHub PR URL: {pr_url!r}")
            _append_event(conn, task_id, "pr_opened", {"url": pr_url, "route": eff_route}, ts, run_id=run_id)

        updated = dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())
        conn.execute("COMMIT")
        return {
            "recorded": True,
            "run_id": run_id,
            "task_id": task_id,
            "outcome": outcome,
            "quota_resets_at": parsed_reset,
            "quota_resets_at_iso": _iso_utc(parsed_reset) if parsed_reset is not None else None,
            "task": updated,
            **result_extra,
        }
    except Exception:
        conn.execute("ROLLBACK")
        raise


def unblock_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    reason: Optional[str] = None,
    handoff_to: Optional[str] = None,
    changes_requested: bool = False,
    reset_loop: bool = False,
    now: Optional[int] = None,
) -> dict[str, Any]:
    """Operator unblock / retry / handoff action.

    Clears ``last_failure_error`` (operator retry latch) and moves ``blocked``/``completed``
    back to ``ready``. Preserves ``block_kind`` & ``block_recurrences`` unless ``reset_loop=True``
    so a repeated identical block after unblock still triggers the 2-strike loop breaker.
    """
    ts = int(time.time()) if now is None else int(now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        task = _ensure_task(conn, task_id, ts)
        old_route = task["route"]
        new_route = handoff_to if handoff_to is not None else old_route

        if task["status"] == "triage" and not reset_loop:
            # Must explicitly pass reset_loop to release a 2-strike escalated triage task
            # unless the caller is deliberately resetting the loop breaker.
            conn.execute("ROLLBACK")
            return {
                "unblocked": False,
                "task_id": task_id,
                "detail": (
                    "Task is escalated in 'triage' after hitting block recurrence limit; "
                    "pass --reset-loop after resolving root cause."
                ),
            }

        if reset_loop:
            conn.execute(
                """
                UPDATE tasks
                   SET status = 'ready',
                       route = ?,
                       last_failure_error = NULL,
                       consecutive_failures = 0,
                       block_kind = NULL,
                       block_recurrences = 0,
                       updated_at = ?
                 WHERE task_id = ?
                """,
                (new_route, ts, task_id),
            )
        else:
            conn.execute(
                """
                UPDATE tasks
                   SET status = 'ready',
                       route = ?,
                       last_failure_error = NULL,
                       updated_at = ?
                 WHERE task_id = ?
                """,
                (new_route, ts, task_id),
            )

        _append_event(conn, task_id, "unblocked", {"reason": reason, "reset_loop": reset_loop}, ts)
        if handoff_to is not None and handoff_to != old_route:
            _append_event(
                conn, task_id, "assigned", {"from": old_route, "to": handoff_to, "reason": reason}, ts
            )
        if changes_requested:
            _append_event(conn, task_id, "changes_requested", {"reason": reason}, ts)

        updated = dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())
        conn.execute("COMMIT")
        return {"unblocked": True, "task_id": task_id, "task": updated}
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _rate_limit_streak(
    conn: sqlite3.Connection, task_id: str, route: Optional[str], limit: int = 16
) -> int:
    rows = conn.execute(
        "SELECT outcome, route, failure_reason, error FROM task_runs "
        "WHERE task_id = ? ORDER BY ended_at DESC, id DESC LIMIT ?",
        (task_id, limit),
    ).fetchall()
    streak = 0
    for row in rows:
        if row["outcome"] != "rate_limit":
            break
        if is_temporary_rate_limit(row["failure_reason"], row["error"]):
            break
        if route is not None and row["route"] != route:
            break
        streak += 1
    return streak


def _unblocked_since_rate_limit(conn: sqlite3.Connection, task_id: str, run_id: int) -> bool:
    row = conn.execute(
        "SELECT MAX(id) AS rl_id FROM task_events WHERE task_id = ? AND run_id = ? AND kind = 'rate_limited'",
        (task_id, run_id),
    ).fetchone()
    if row is None or row["rl_id"] is None:
        return False
    rl_id = int(row["rl_id"])
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'unblocked' AND id > ?",
        (task_id, rl_id),
    ).fetchall()
    for ev in rows:
        data = json.loads(ev["payload"] or "{}")
        if data.get("reason") != "scheduled_wake":
            return True
    return False


def _blocker_evidence(stamp: Optional[str], latest_run: Optional[sqlite3.Row]) -> Optional[str]:
    if stamp is None:
        return None
    if latest_run is None:
        return stamp
    if latest_run["error"] is not None:
        return str(latest_run["error"])
    return stamp if latest_run["outcome"] in _STAMPING_OUTCOMES else None


def check_guard(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    lane: str = "ready",
    current_route: Optional[str] = None,
    now: Optional[int] = None,
    base_cooldown_s: int = DEFAULT_BASE_COOLDOWN_S,
    max_cooldown_s: int = DEFAULT_MAX_COOLDOWN_S,
    reset_max_s: int = DEFAULT_RESET_MAX_S,
    success_window_s: int = DEFAULT_SUCCESS_WINDOW_S,
    pr_window_s: int = DEFAULT_PR_WINDOW_S,
) -> dict[str, Any]:
    """Evaluate all guard tiers and return a structured decision dict."""
    ts = int(time.time()) if now is None else int(now)
    max_cd = max(int(max_cooldown_s), int(base_cooldown_s))

    task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if task is None:
        return {
            "allow": True,
            "guard": None,
            "task_id": task_id,
            "lane": lane,
            "retry_after_seconds": 0,
            "retry_at": None,
            "detail": "No prior guard state; spawn allowed.",
            "state": None,
        }

    state = dict(task)

    def _deny(guard: str, detail: str, retry_after: Optional[int] = None) -> dict[str, Any]:
        ra = None if retry_after is None else max(0, int(retry_after))
        return {
            "allow": False,
            "guard": guard,
            "task_id": task_id,
            "lane": lane,
            "retry_after_seconds": ra,
            "retry_at": _iso_utc(ts + ra) if ra is not None else None,
            "detail": detail,
            "state": state,
        }

    def _allow(detail: str) -> dict[str, Any]:
        return {
            "allow": True,
            "guard": None,
            "task_id": task_id,
            "lane": lane,
            "retry_after_seconds": 0,
            "retry_at": None,
            "detail": detail,
            "state": state,
        }

    # Tier 0: 2-strike block-loop escalation to triage.
    if task["status"] == "triage":
        return _deny(
            "block_loop_escalated",
            f"Task escalated to triage after {task['block_recurrences']} consecutive "
            f"blocks of kind {task['block_kind']!r}; human intervention required.",
        )

    latest_run = conn.execute(
        "SELECT * FROM task_runs WHERE task_id = ? ORDER BY ended_at DESC, id DESC LIMIT 1",
        (task_id,),
    ).fetchone()

    # Tier 1: infrastructure_cooldown (no retry penalty, never falls through to blocker_auth).
    is_infra = latest_run is not None and latest_run["outcome"] == "infrastructure"
    if is_infra and base_cooldown_s > 0:
        elapsed = ts - int(latest_run["ended_at"])
        if elapsed < base_cooldown_s:
            rem = base_cooldown_s - elapsed
            return _deny(
                "infrastructure_cooldown",
                f"Infrastructure refusal cooldown active ({rem}s remaining; zero retry penalty).",
                retry_after=rem,
            )

    # Tier 2: rate_limit_cooldown (exit 75; precedes blocker_auth and does NOT fall through on expiry).
    if latest_run is not None and latest_run["outcome"] == "rate_limit":
        if base_cooldown_s <= 0:
            return _allow("Rate-limit cooldown disabled; spawn allowed.")
        eff_current_route = current_route if current_route is not None else task["route"]
        run_route = latest_run["route"]
        route_changed = bool(run_route and eff_current_route and eff_current_route != run_route)
        if route_changed:
            return _allow(f"Rate-limit hold lifted: route changed ({run_route} -> {eff_current_route}).")
        if _unblocked_since_rate_limit(conn, task_id, int(latest_run["id"])):
            return _allow("Rate-limit hold lifted by explicit operator unblock.")

        ended_at = int(latest_run["ended_at"])
        elapsed = ts - ended_at

        # Transient non-quota 5xx / timeout / overload stays on flat base_cooldown.
        if is_temporary_rate_limit(latest_run["failure_reason"], latest_run["error"]):
            if elapsed < base_cooldown_s:
                rem = base_cooldown_s - elapsed
                return _deny(
                    "rate_limit_cooldown",
                    f"Transient provider failure cooldown ({rem}s remaining).",
                    retry_after=rem,
                )
            return _allow("Transient rate-limit cooldown elapsed.")

        streak = _rate_limit_streak(conn, task_id, run_route)
        resets_at = _finite_positive_float(latest_run["quota_resets_at"])
        if resets_at is None:
            resets_at = reset_instant_from_message(latest_run["error"], now=ended_at, horizon=reset_max_s)

        if resets_at is not None:
            if ts >= resets_at:
                # Per-minute 429 anti-spin: if streak > 1, never retry faster than base_cooldown.
                if streak > 1 and elapsed < base_cooldown_s:
                    rem = base_cooldown_s - elapsed
                    return _deny(
                        "rate_limit_cooldown",
                        f"Repeated rate-limit streak={streak}; minimum cooldown active ({rem}s remaining).",
                        retry_after=rem,
                    )
                return _allow(f"Provider quota window reopened at {_iso_utc(resets_at)}.")
            if 0 < (resets_at - ts) <= reset_max_s:
                rem = int(math.ceil(resets_at - ts))
                return _deny(
                    "rate_limit_cooldown",
                    f"Holding until provider reset instant {_iso_utc(resets_at)} ({rem}s remaining).",
                    retry_after=rem,
                )

        # Exponential backoff doubling per consecutive quota-wall run on the same route up to 6h.
        hold = base_cooldown_s
        for _ in range(max(0, streak - 1)):
            if hold >= max_cd:
                break
            hold = min(hold * 2, max_cd)
        if elapsed < hold:
            rem = hold - elapsed
            return _deny(
                "rate_limit_cooldown",
                f"Quota-wall exponential backoff (streak={streak}, hold={hold}s, {rem}s remaining).",
                retry_after=rem,
            )
        return _allow(f"Quota-wall backoff elapsed (streak={streak}, hold={hold}s).")

    # Tier 3: blocker_auth (exit 78 1-strike park OR curated regex on latest non-crash run error).
    stamp = task["last_failure_error"]
    if latest_run is not None and latest_run["outcome"] == "blocker_auth" and stamp is not None:
        return _deny(
            "blocker_auth",
            f"1-strike auth/config park (exit 78): {stamp}. Fix credentials/config and run `unblock`.",
        )

    evidence = _blocker_evidence(stamp, latest_run)
    latest_outcome = latest_run["outcome"] if latest_run is not None else None
    if (
        evidence
        and latest_outcome != "crashed"
        and not is_infra
        and _RESPAWN_BLOCKER_RE.search(evidence)
    ):
        return _deny(
            "blocker_auth",
            f"Auth/quota blocker pattern matched latest error: {evidence[:160]}. Run `unblock` to retry.",
        )

    # Review lane stops here: recent success & active PR are inputs to a review handoff.
    if lane == "review":
        return _allow("Review lane guard checks passed.")

    # Tier 4: recent_success (ready lane only, 1h window unless re-queued after completion).
    if success_window_s > 0:
        row_ok = conn.execute(
            "SELECT MAX(ended_at) AS last_ok FROM task_runs "
            "WHERE task_id = ? AND outcome = 'completed' AND ended_at > ?",
            (task_id, ts - success_window_s),
        ).fetchone()
        if row_ok is not None and row_ok["last_ok"] is not None:
            last_ok = int(row_ok["last_ok"])
            requeued = conn.execute(
                "SELECT 1 FROM task_events WHERE task_id = ? "
                "AND kind IN ('unblocked', 'requeued') AND created_at >= ? LIMIT 1",
                (task_id, last_ok),
            ).fetchone()
            if requeued is None:
                rem = (last_ok + success_window_s) - ts
                return _deny(
                    "recent_success",
                    f"Completed run within {success_window_s}s dedup window ({rem}s remaining); "
                    "run `unblock` to deliberately re-run.",
                    retry_after=rem,
                )

    # Tier 5: active_pr (ready lane only, 24h window unless strict-after handoff or changes_requested).
    if pr_window_s > 0:
        row_pr = conn.execute(
            "SELECT MAX(created_at) AS last_pr FROM task_events "
            "WHERE task_id = ? AND kind = 'pr_opened' AND created_at > ?",
            (task_id, ts - pr_window_s),
        ).fetchone()
        if row_pr is not None and row_pr["last_pr"] is not None:
            last_pr = int(row_pr["last_pr"])
            handoffs = conn.execute(
                "SELECT kind, payload FROM task_events "
                "WHERE task_id = ? AND kind IN ('assigned', 'changes_requested') AND created_at > ?",
                (task_id, last_pr),
            ).fetchall()
            lifted = False
            for ev in handoffs:
                if ev["kind"] == "changes_requested":
                    lifted = True
                    break
                data = json.loads(ev["payload"] or "{}")
                if data.get("to") and "from" in data and data["from"] != data["to"]:
                    lifted = True
                    break
            if not lifted:
                rem = (last_pr + pr_window_s) - ts
                return _deny(
                    "active_pr",
                    f"Active PR already opened within {pr_window_s}s window; "
                    "refusing duplicate PR spawn until handoff or changes_requested.",
                    retry_after=rem,
                )

    return _allow("All guard tiers passed; spawn allowed.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="respawn-guard",
        description="5-tier respawn guard + 2-strike block-loop breaker backed by SQLite.",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("RESPAWN_GUARD_DB", str(DEFAULT_DB_PATH)),
        help=f"SQLite state path (default: {DEFAULT_DB_PATH})",
    )
    parser.add_argument("--compact", action="store_true", help="Compact single-line JSON output")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="Check whether task_id may spawn now (exit 0=allow, 1=guarded)")
    p_check.add_argument("task_id")
    p_check.add_argument("--lane", choices=("ready", "review"), default="ready")
    p_check.add_argument("--route", help="Current execution route (e.g. provider:model); lifts rate_limit on change")
    p_check.add_argument("--now", type=int, help="Override epoch seconds (for deterministic testing)")
    p_check.add_argument("--base-cooldown", type=int, default=DEFAULT_BASE_COOLDOWN_S)
    p_check.add_argument("--max-cooldown", type=int, default=DEFAULT_MAX_COOLDOWN_S)
    p_check.add_argument("--success-window", type=int, default=DEFAULT_SUCCESS_WINDOW_S)
    p_check.add_argument("--pr-window", type=int, default=DEFAULT_PR_WINDOW_S)

    p_rec = sub.add_parser("record", help="Record a run outcome or block event")
    p_rec.add_argument("task_id")
    p_rec.add_argument(
        "--outcome",
        choices=("completed", "infrastructure", "rate_limit", "blocker_auth", "failed", "crashed", "blocked"),
    )
    p_rec.add_argument("--exit-code", type=int, help="Subprocess exit code (0, 75=rate_limit, 78=blocker_auth)")
    p_rec.add_argument("--infrastructure", action="store_true", help="Mark as infrastructure refusal (no retry penalty)")
    p_rec.add_argument("--crashed", action="store_true", help="Mark non-zero exit as crash (excluded from auth regex)")
    p_rec.add_argument("--route", help="Execution route identifier (e.g. claude:opus-4.6)")
    p_rec.add_argument("--reason", help="Structured failure_reason (e.g. rate_limit, billing, timeout, 5xx)")
    p_rec.add_argument("--error", help="Error text (parsed for reset instant & auth blocker patterns)")
    p_rec.add_argument("--resets-at", type=float, help="Explicit provider reset epoch seconds")
    p_rec.add_argument("--pr-url", help="GitHub PR URL opened during this run")
    p_rec.add_argument("--block-kind", choices=sorted(VALID_BLOCK_KINDS), help="Block kind for 2-strike loop breaker")
    p_rec.add_argument("--has-open-parent", action="store_true", help="With --block-kind dependency: parent still open")
    p_rec.add_argument("--now", type=int)

    p_unb = sub.add_parser("unblock", help="Operator retry / unblock / handoff")
    p_unb.add_argument("task_id")
    p_unb.add_argument("--reason", help="Why the task is unblocked")
    p_unb.add_argument("--handoff-to", help="Reassign to a different route/agent (lifts active_pr)")
    p_unb.add_argument("--changes-requested", action="store_true", help="Mark review changes_requested (lifts active_pr)")
    p_unb.add_argument("--reset-loop", action="store_true", help="Reset 2-strike block_loop triage escalation")
    p_unb.add_argument("--now", type=int)

    p_st = sub.add_parser("status", help="Inspect stored guard state and recent runs for task_id")
    p_st.add_argument("task_id")

    sub.add_parser("list", help="List all tracked tasks and their guard status")

    p_wrap = sub.add_parser("wrap", help="Check guard, run command if allowed, and record its exit code")
    p_wrap.add_argument("task_id")
    p_wrap.add_argument("--route", help="Execution route identifier")
    p_wrap.add_argument("--lane", choices=("ready", "review"), default="ready")
    p_wrap.add_argument("command", nargs="*", help="Command after `--`")

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    wrap_cmd: Optional[list[str]] = None
    if "--" in raw_argv:
        sep = raw_argv.index("--")
        parse_argv = raw_argv[:sep]
        wrap_cmd = raw_argv[sep + 1 :]
    else:
        parse_argv = raw_argv
    args = parser.parse_args(parse_argv)
    indent = None if args.compact else 2

    try:
        conn = connect(Path(args.db))
    except Exception as exc:
        print(json.dumps({"error": f"Failed to open guard DB: {exc}"}, indent=indent))
        return EXIT_ERROR

    try:
        if args.cmd == "check":
            res = check_guard(
                conn,
                args.task_id,
                lane=args.lane,
                current_route=args.route,
                now=args.now,
                base_cooldown_s=args.base_cooldown,
                max_cooldown_s=args.max_cooldown,
                success_window_s=args.success_window,
                pr_window_s=args.pr_window,
            )
            print(json.dumps(res, indent=indent))
            return EXIT_ALLOW if res["allow"] else EXIT_GUARDED

        if args.cmd == "record":
            res = record_run(
                conn,
                args.task_id,
                outcome=args.outcome,
                exit_code=args.exit_code,
                infrastructure=args.infrastructure,
                crashed=args.crashed,
                route=args.route,
                failure_reason=args.reason,
                error=args.error,
                resets_at=args.resets_at,
                pr_url=args.pr_url,
                block_kind=args.block_kind,
                has_open_parent=args.has_open_parent,
                now=args.now,
            )
            print(json.dumps(res, indent=indent))
            return 0

        if args.cmd == "unblock":
            res = unblock_task(
                conn,
                args.task_id,
                reason=args.reason,
                handoff_to=args.handoff_to,
                changes_requested=args.changes_requested,
                reset_loop=args.reset_loop,
                now=args.now,
            )
            print(json.dumps(res, indent=indent))
            return 0 if res["unblocked"] else EXIT_GUARDED

        if args.cmd == "status":
            task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (args.task_id,)).fetchone()
            runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM task_runs WHERE task_id = ? ORDER BY ended_at DESC, id DESC LIMIT 10",
                    (args.task_id,),
                ).fetchall()
            ]
            events = [
                {**dict(e), "payload": json.loads(e["payload"] or "{}")}
                for e in conn.execute(
                    "SELECT * FROM task_events WHERE task_id = ? ORDER BY created_at DESC, id DESC LIMIT 10",
                    (args.task_id,),
                ).fetchall()
            ]
            print(
                json.dumps(
                    {"task": dict(task) if task else None, "recent_runs": runs, "recent_events": events},
                    indent=indent,
                )
            )
            return 0

        if args.cmd == "list":
            rows = [
                dict(r)
                for r in conn.execute("SELECT * FROM tasks ORDER BY updated_at DESC, task_id ASC").fetchall()
            ]
            print(json.dumps({"tasks": rows}, indent=indent))
            return 0

        if args.cmd == "wrap":
            cmd = list(wrap_cmd if wrap_cmd is not None else args.command)
            if not cmd:
                print(json.dumps({"error": "wrap requires a command after `--`"}, indent=indent))
                return EXIT_ERROR
            verdict = check_guard(conn, args.task_id, lane=args.lane, current_route=args.route)
            if not verdict["allow"]:
                print(json.dumps(verdict, indent=indent), file=sys.stderr)
                return EXIT_GUARDED
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if proc.stdout:
                sys.stdout.write(proc.stdout)
            if proc.stderr:
                sys.stderr.write(proc.stderr)
            tail = (proc.stderr or proc.stdout or "")[-2000:].strip() or None
            pr_match = _PR_URL_RE.search((proc.stdout or "") + "\n" + (proc.stderr or ""))
            record_run(
                conn,
                args.task_id,
                exit_code=proc.returncode,
                route=args.route,
                error=None if proc.returncode == 0 else tail,
                pr_url=pr_match.group(0) if pr_match else None,
            )
            return proc.returncode

        return EXIT_ERROR
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, indent=indent))
        return EXIT_ERROR
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
