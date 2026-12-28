#!/usr/bin/env python3
"""Exact-rational runtime cost ledger and hard pre-request cost-limit circuit breaker.

Distilled from Autolith's ``cl-llm-provider-api/src/cost.lisp``,
``src/provider/cost.lisp``, ``src/provider/anthropic/client.lisp:52-95``, and
``src/provider/client.lisp:1035-1046``:
  - Uses Python ``fractions.Fraction`` for exact rational arithmetic (zero float drift).
  - Persists BOTH succeeded AND failed/aborted attempts to SQLite (or JSONL),
    keeping exact numerator/denominator so re-loaded totals remain exact.
  - Tracks four explicit bases (``reported``, ``estimated``, ``unpriced``, ``unknown``)
    so unpriced models never silently masquerade as free.
  - Enforces a hard pre-request ``cost_limit_usd`` breaker (raising
    ``CostLimitReached`` in Python / exiting with code ``42`` on CLI) before every
    attempt, including retries.

Zero external dependencies — Python 3.11+ stdlib only.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

EXIT_COST_LIMIT = 42
TOKENS_PER_MILLION = Fraction(1_000_000)


class CostGuardError(Exception):
    """Base exception for cost_guard."""


class ModelPriceError(CostGuardError):
    """Raised on invalid model price rates or currency."""


class CostLimitReached(CostGuardError):
    """Raised when recorded spending has reached or would exceed the configured limit."""

    def __init__(
        self,
        *,
        limit: Fraction,
        spent: Fraction,
        currency: str = "USD",
        projected: Fraction | None = None,
    ) -> None:
        self.limit = limit
        self.spent = spent
        self.currency = currency
        self.projected = projected
        if projected is not None:
            msg = (
                f"Cost limit reached ({format_currency(limit, currency)}): "
                f"spent={format_currency(spent, currency)} + projected={format_currency(projected, currency)} "
                f"> limit."
            )
        else:
            msg = (
                f"Cost limit reached ({format_currency(limit, currency)}): "
                f"recorded spending is {format_currency(spent, currency)}."
            )
        super().__init__(msg)


# ---------------------------------------------------------------------------
# Exact rational helpers
# ---------------------------------------------------------------------------

def to_fraction(value: Fraction | int | str | Decimal | float, *, name: str = "value") -> Fraction:
    """Parse *value* into a nonnegative exact Fraction without binary float drift."""
    if isinstance(value, bool):
        raise ModelPriceError(f"{name} must not be boolean")
    if isinstance(value, Fraction):
        frac = value
    elif isinstance(value, int):
        frac = Fraction(value)
    elif isinstance(value, Decimal):
        frac = Fraction(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ModelPriceError(f"{name} must be non-empty")
        try:
            frac = Fraction(s)
        except ValueError as exc:
            raise ModelPriceError(f"Invalid rational {name}: {value!r}") from exc
    elif isinstance(value, float):
        # Convert through str() rather than binary IEEE-754 representation so 0.1 -> 1/10!
        try:
            frac = Fraction(str(value))
        except ValueError as exc:
            raise ModelPriceError(f"Invalid float {name}: {value!r}") from exc
    else:
        raise ModelPriceError(f"Unsupported type for {name}: {type(value).__name__}")

    if frac < 0:
        raise ModelPriceError(f"{name} must be nonnegative, got {frac}")
    return frac


def fraction_to_decimal_str(value: Fraction, places: int = 6) -> str:
    """Format an exact Fraction as a fixed-precision decimal string for display."""
    quant = Decimal(10) ** (-places)
    # Exact scaled division using integer arithmetic (never via float).
    scale = 10 ** (places + 4)
    scaled_int = (value.numerator * scale) // value.denominator
    dec = Decimal(scaled_int) / Decimal(scale)
    return str(dec.quantize(quant, rounding=ROUND_HALF_UP))


def format_currency(value: Fraction, currency: str = "USD", places: int = 6) -> str:
    return f"{fraction_to_decimal_str(value, places=places)} {currency}"


# ---------------------------------------------------------------------------
# Pricing model & curated exact-rational table
# (Anchored to Autolith src/provider/anthropic/client.lisp:52-95)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ModelPrice:
    """Exact rational rates per 1,000,000 tokens in one currency."""

    input: Fraction
    output: Fraction
    cache_read: Fraction | None = None
    cache_write: Fraction | None = None
    currency: str = "USD"
    source: str = "custom"

    def __post_init__(self) -> None:
        if not self.currency:
            raise ModelPriceError("currency must be non-empty")
        for fname in ("input", "output", "cache_read", "cache_write"):
            val = getattr(self, fname)
            if val is not None and (not isinstance(val, Fraction) or val < 0):
                raise ModelPriceError(f"{fname} must be a nonnegative Fraction, got {val!r}")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, default_source: str = "override") -> "ModelPrice":
        if "input" not in data or "output" not in data:
            raise ModelPriceError("Model price requires 'input' and 'output' rates")
        return cls(
            input=to_fraction(data["input"], name="input"),
            output=to_fraction(data["output"], name="output"),
            cache_read=(
                to_fraction(data["cache_read"], name="cache_read")
                if data.get("cache_read") is not None
                else None
            ),
            cache_write=(
                to_fraction(data["cache_write"], name="cache_write")
                if data.get("cache_write") is not None
                else None
            ),
            currency=str(data.get("currency") or "USD"),
            source=str(data.get("source") or default_source),
        )


# Built-in exact rational USD/1M token prices (input, cache_read, output).
# Anthropic rates mirror Autolith src/provider/anthropic/client.lisp:52-95.
_ANTHROPIC_BUILTIN: dict[str, tuple[Fraction, Fraction, Fraction]] = {
    "claude-fable-5-2": (Fraction(8), Fraction(1, 5), Fraction(40)),
    "claude-fable-5-1": (Fraction(10), Fraction(1, 4), Fraction(50)),
    "claude-fable-5": (Fraction(10), Fraction(1), Fraction(50)),
    "claude-opus-5-5": (Fraction(4), Fraction(1, 5), Fraction(20)),
    "claude-opus-5": (Fraction(5), Fraction(1, 2), Fraction(25)),
    "claude-opus-4-8": (Fraction(5), Fraction(1, 2), Fraction(25)),
    "claude-opus-4-7": (Fraction(5), Fraction(1, 2), Fraction(25)),
    "claude-opus-4-6": (Fraction(5), Fraction(1, 2), Fraction(25)),
    "claude-sonnet-5-5": (Fraction(2), Fraction(1, 10), Fraction(10)),
    "claude-sonnet-5": (Fraction(2), Fraction(1, 5), Fraction(10)),
    "claude-sonnet-4-6": (Fraction(3), Fraction(3, 10), Fraction(15)),
    "claude-haiku-4-5": (Fraction(1), Fraction(1, 10), Fraction(5)),
}


class PricingTable:
    """Model pricing resolver with exact-rational overrides and prompt-length tiers."""

    def __init__(self, overrides: Mapping[str, Mapping[str, Any] | ModelPrice] | None = None) -> None:
        self._overrides: dict[str, ModelPrice] = {}
        if overrides:
            for model, spec in overrides.items():
                if isinstance(spec, ModelPrice):
                    self._overrides[model] = spec
                else:
                    self._overrides[model] = ModelPrice.from_dict(spec, default_source="model-prices override")

    @classmethod
    def from_json_file(cls, path: str | Path) -> "PricingTable":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ModelPriceError(f"Pricing JSON must be an object mapping model -> rates: {path}")
        return cls(data)

    def resolve(
        self,
        model: str | None,
        *,
        total_input_tokens: int | None = None,
        cache_ttl: str = "5m",
    ) -> ModelPrice | None:
        if not model:
            return None
        if model in self._overrides:
            return self._overrides[model]

        # Tiered Haiku 5.5 pricing from Autolith src/provider/anthropic/client.lisp:81-86.
        cache_write_mult = Fraction(2) if cache_ttl == "1h" else Fraction(5, 4)
        if model == "claude-haiku-5-5":
            if total_input_tokens is None:
                return None
            if total_input_tokens <= 100_000:
                inp, cr, out = Fraction(1, 10), Fraction(1, 100), Fraction(1, 2)
            else:
                inp, cr, out = Fraction(1, 2), Fraction(1, 20), Fraction(5, 2)
            return ModelPrice(
                input=inp,
                cache_read=cr,
                cache_write=inp * cache_write_mult,
                output=out,
                currency="USD",
                source="Autolith Anthropic list prices (tiered <=100k/>100k)",
            )

        if model in _ANTHROPIC_BUILTIN:
            inp, cr, out = _ANTHROPIC_BUILTIN[model]
            return ModelPrice(
                input=inp,
                cache_read=cr,
                cache_write=inp * cache_write_mult,
                output=out,
                currency="USD",
                source="Autolith Anthropic list prices",
            )
        return None


# ---------------------------------------------------------------------------
# Token normalization & exact cost calculation
# ---------------------------------------------------------------------------

def _int_field(usage: Mapping[str, Any], *names: str) -> int | None:
    for name in names:
        val = usage.get(name)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def extract_token_categories(
    usage: Mapping[str, Any] | None,
    *,
    usage_style: str = "portable",
) -> dict[str, int] | None:
    """Normalize *usage* into ``{input, cache_read, cache_write, output, total_input}``.

    - ``portable`` (Autolith/OpenAI style): ``input_tokens`` ALREADY includes
      ``cached_input_tokens`` and ``cache_creation_input_tokens``.
    - ``anthropic`` (raw Anthropic Messages API): ``input_tokens`` is uncached
      tail only; ``cache_read_input_tokens`` and ``cache_creation_input_tokens``
      are separate.
    """
    if not isinstance(usage, Mapping):
        return None
    raw_input = _int_field(usage, "input_tokens", "prompt_tokens")
    output = _int_field(usage, "output_tokens", "completion_tokens")
    if raw_input is None or output is None:
        return None

    cache_read = _int_field(usage, "cached_input_tokens", "cache_read_input_tokens") or 0
    cache_write = _int_field(usage, "cache_creation_input_tokens", "cache_write_input_tokens") or 0

    if usage_style == "anthropic":
        uncached_input = raw_input
        total_input = raw_input + cache_read + cache_write
    elif usage_style == "portable":
        uncached_input = max(0, raw_input - cache_read - cache_write)
        total_input = raw_input
    else:
        raise CostGuardError(f"Unknown usage_style: {usage_style!r} (expected 'portable' or 'anthropic')")

    return {
        "input": uncached_input,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "output": output,
        "total_input": total_input,
    }


def compute_exact_cost(tokens: Mapping[str, int], price: ModelPrice) -> Fraction:
    """Compute exact rational monetary cost for normalized token categories."""
    cr_rate = price.cache_read if price.cache_read is not None else price.input
    cw_rate = price.cache_write if price.cache_write is not None else price.input
    numerator_total = (
        Fraction(tokens["input"]) * price.input
        + Fraction(tokens["cache_read"]) * cr_rate
        + Fraction(tokens["cache_write"]) * cw_rate
        + Fraction(tokens["output"]) * price.output
    )
    return numerator_total / TOKENS_PER_MILLION


def extract_reported_cost(usage: Mapping[str, Any] | None) -> tuple[Fraction | None, str | None]:
    """Return provider-reported exact cost (e.g., OpenRouter ``usage.cost``) if present."""
    if not isinstance(usage, Mapping):
        return None, None
    raw_cost = usage.get("cost")
    if raw_cost is None or isinstance(raw_cost, bool):
        return None, None
    try:
        frac = to_fraction(raw_cost, name="reported cost")
    except ModelPriceError:
        return None, None
    currency = str(usage.get("currency") or "USD")
    return frac, currency


# ---------------------------------------------------------------------------
# Persistent Cost Ledger (SQLite WAL or JSONL with flock)
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cost_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL,
    model TEXT,
    route TEXT,
    basis TEXT NOT NULL,
    currency TEXT,
    amount_num TEXT,
    amount_den TEXT,
    input_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    price_source TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_cost_entries_currency ON cost_entries(currency);
CREATE INDEX IF NOT EXISTS idx_cost_entries_run_id ON cost_entries(run_id);
"""


class CostLedger:
    """Persistent exact-rational ledger supporting SQLite (default) and JSONL backends."""

    def __init__(
        self,
        path: str | Path,
        *,
        backend: str = "sqlite",
        pricing: PricingTable | None = None,
        fsync: bool = True,
    ) -> None:
        if backend not in ("sqlite", "jsonl"):
            raise CostGuardError(f"Unsupported backend: {backend!r} (use 'sqlite' or 'jsonl')")
        self.path = Path(path).resolve()
        self.backend = backend
        self.pricing = pricing or PricingTable()
        self.fsync = bool(fsync)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.backend == "sqlite":
            self._init_sqlite()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL" if self.fsync else "PRAGMA synchronous=NORMAL")
            yield conn
        finally:
            conn.close()

    def _init_sqlite(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    @contextlib.contextmanager
    def _jsonl_lock(self) -> Iterator[None]:
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def record(
        self,
        usage: Mapping[str, Any] | None,
        *,
        model: str | None = None,
        route: str | None = None,
        status: str = "succeeded",
        run_id: str = "default",
        usage_style: str = "portable",
        cache_ttl: str = "5m",
        price: ModelPrice | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Record ONE attempt (succeeded, failed, or aborted) into the persistent ledger."""
        if status not in ("succeeded", "failed", "aborted"):
            raise CostGuardError(f"Invalid status {status!r}; expected succeeded|failed|aborted")

        reported, reported_currency = extract_reported_cost(usage)
        tokens = extract_token_categories(usage, usage_style=usage_style)
        resolved_price = price or self.pricing.resolve(
            model,
            total_input_tokens=tokens["total_input"] if tokens else None,
            cache_ttl=cache_ttl,
        )
        estimate = compute_exact_cost(tokens, resolved_price) if (tokens and resolved_price) else None

        if reported is not None:
            basis = "reported"
            currency = reported_currency or "USD"
            amount: Fraction | None = reported
        elif estimate is not None:
            basis = "estimated"
            currency = resolved_price.currency if resolved_price else "USD"
            amount = estimate
        elif tokens is None:
            basis = "unknown"
            currency = None
            amount = None
        else:
            basis = "unpriced"
            currency = None
            amount = None

        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        record_obj: dict[str, Any] = {
            "timestamp": ts,
            "run_id": run_id,
            "status": status,
            "model": model,
            "route": route,
            "basis": basis,
            "currency": currency,
            "amount_num": str(amount.numerator) if amount is not None else None,
            "amount_den": str(amount.denominator) if amount is not None else None,
            "amount_frac": f"{amount.numerator}/{amount.denominator}" if amount is not None else None,
            "amount_decimal": fraction_to_decimal_str(amount) if amount is not None else None,
            "tokens": tokens,
            "price_source": resolved_price.source if resolved_price else None,
            "note": note,
        }

        if self.backend == "sqlite":
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO cost_entries (
                            timestamp, run_id, status, model, route, basis, currency,
                            amount_num, amount_den, input_tokens, cache_read_tokens,
                            cache_write_tokens, output_tokens, price_source, note
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ts,
                            run_id,
                            status,
                            model,
                            route,
                            basis,
                            currency,
                            record_obj["amount_num"],
                            record_obj["amount_den"],
                            tokens["input"] if tokens else None,
                            tokens["cache_read"] if tokens else None,
                            tokens["cache_write"] if tokens else None,
                            tokens["output"] if tokens else None,
                            record_obj["price_source"],
                            note,
                        ),
                    )
                    record_obj["id"] = cur.lastrowid
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        else:
            with self._jsonl_lock():
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record_obj, ensure_ascii=False) + "\n")
                    fh.flush()
                    if self.fsync:
                        os.fsync(fh.fileno())

        return record_obj

    def _iter_rows(self, *, run_id: str | None = None) -> list[dict[str, Any]]:
        if self.backend == "sqlite":
            with self._connect() as conn:
                if run_id is not None:
                    rows = conn.execute(
                        "SELECT id, timestamp, run_id, status, model, route, basis, currency, "
                        "amount_num, amount_den, input_tokens, cache_read_tokens, "
                        "cache_write_tokens, output_tokens, price_source, note "
                        "FROM cost_entries WHERE run_id = ? ORDER BY id ASC",
                        (run_id,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id, timestamp, run_id, status, model, route, basis, currency, "
                        "amount_num, amount_den, input_tokens, cache_read_tokens, "
                        "cache_write_tokens, output_tokens, price_source, note "
                        "FROM cost_entries ORDER BY id ASC"
                    ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                num, den = r[8], r[9]
                frac = Fraction(int(num), int(den)) if (num is not None and den is not None) else None
                out.append(
                    {
                        "id": r[0],
                        "timestamp": r[1],
                        "run_id": r[2],
                        "status": r[3],
                        "model": r[4],
                        "route": r[5],
                        "basis": r[6],
                        "currency": r[7],
                        "amount": frac,
                        "tokens": (
                            {
                                "input": r[10],
                                "cache_read": r[11],
                                "cache_write": r[12],
                                "output": r[13],
                            }
                            if r[10] is not None
                            else None
                        ),
                        "price_source": r[14],
                        "note": r[15],
                    }
                )
            return out

        if not self.path.is_file():
            return []
        with self._jsonl_lock():
            lines = self.path.read_text(encoding="utf-8").splitlines()
        out = []
        for idx, line in enumerate(lines, start=1):
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if run_id is not None and obj.get("run_id") != run_id:
                continue
            num, den = obj.get("amount_num"), obj.get("amount_den")
            frac = Fraction(int(num), int(den)) if (num is not None and den is not None) else None
            obj["id"] = idx
            obj["amount"] = frac
            out.append(obj)
        return out

    def total(self, *, currency: str = "USD", run_id: str | None = None) -> Fraction:
        """Return exact rational sum of all recorded spending in *currency*."""
        acc = Fraction(0)
        for row in self._iter_rows(run_id=run_id):
            if row["currency"] == currency and row["amount"] is not None:
                acc += row["amount"]
        return acc

    def summary(self, *, run_id: str | None = None) -> dict[str, Any]:
        totals: dict[str, Fraction] = {}
        basis_counts = {"reported": 0, "estimated": 0, "unpriced": 0, "unknown": 0}
        status_counts = {"succeeded": 0, "failed": 0, "aborted": 0}
        failed_cost_by_currency: dict[str, Fraction] = {}

        rows = self._iter_rows(run_id=run_id)
        for row in rows:
            b = row["basis"]
            if b in basis_counts:
                basis_counts[b] += 1
            st = row["status"]
            if st in status_counts:
                status_counts[st] += 1
            amt: Fraction | None = row["amount"]
            cur = row["currency"]
            if amt is not None and cur:
                totals[cur] = totals.get(cur, Fraction(0)) + amt
                if st != "succeeded":
                    failed_cost_by_currency[cur] = failed_cost_by_currency.get(cur, Fraction(0)) + amt

        return {
            "ledger_path": str(self.path),
            "backend": self.backend,
            "run_id": run_id,
            "total_entries": len(rows),
            "totals": {
                cur: {
                    "exact_fraction": f"{val.numerator}/{val.denominator}",
                    "decimal": fraction_to_decimal_str(val),
                }
                for cur, val in sorted(totals.items())
            },
            "failed_attempt_spend": {
                cur: {
                    "exact_fraction": f"{val.numerator}/{val.denominator}",
                    "decimal": fraction_to_decimal_str(val),
                }
                for cur, val in sorted(failed_cost_by_currency.items())
            },
            "basis_counts": basis_counts,
            "status_counts": status_counts,
        }

    def check_limit(
        self,
        cost_limit_usd: Fraction | int | str | Decimal | float | None,
        *,
        currency: str = "USD",
        run_id: str | None = None,
        projected_cost: Fraction | int | str | Decimal | float | None = None,
    ) -> Fraction:
        """Pre-request circuit breaker. Raises ``CostLimitReached`` when over cap.

        Returns the current exact rational total when under limit.
        """
        spent = self.total(currency=currency, run_id=run_id)
        if cost_limit_usd is None:
            return spent
        limit = to_fraction(cost_limit_usd, name="cost_limit_usd")
        if limit == 0:
            raise CostLimitReached(limit=limit, spent=spent, currency=currency)
        if spent >= limit:
            raise CostLimitReached(limit=limit, spent=spent, currency=currency)
        if projected_cost is not None:
            proj = to_fraction(projected_cost, name="projected_cost")
            if spent + proj > limit:
                raise CostLimitReached(limit=limit, spent=spent, currency=currency, projected=proj)
        return spent


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cost_guard",
        description="Exact-rational API cost ledger and pre-request cost-limit breaker.",
    )
    parser.add_argument("--ledger", required=True, help="Path to SQLite (.db) or JSONL (.jsonl) ledger")
    parser.add_argument("--backend", choices=("sqlite", "jsonl"), default="sqlite")
    parser.add_argument("--prices", default=None, help="Optional JSON model pricing override file")
    parser.add_argument("--run-id", default=None, help="Optional run scope filter/tag")
    parser.add_argument("--currency", default="USD")
    parser.add_argument("--json", action="store_true")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help=f"Pre-request breaker (exits {EXIT_COST_LIMIT} when >= limit)")
    p_check.add_argument("--limit", required=True, help="Exact rational or decimal cost cap (e.g. 0.50 or 1/2)")
    p_check.add_argument("--projected", default=None, help="Optional projected next-call cost")

    p_rec = sub.add_parser("record", help="Record a succeeded, failed, or aborted attempt")
    p_rec.add_argument("--model", default=None)
    p_rec.add_argument("--route", default=None)
    p_rec.add_argument("--status", choices=("succeeded", "failed", "aborted"), default="succeeded")
    p_rec.add_argument("--usage-json", default=None, help="JSON usage object (or '-' for stdin)")
    p_rec.add_argument("--input-tokens", type=int, default=None)
    p_rec.add_argument("--cache-read-tokens", type=int, default=0)
    p_rec.add_argument("--cache-write-tokens", type=int, default=0)
    p_rec.add_argument("--output-tokens", type=int, default=None)
    p_rec.add_argument("--reported-cost", default=None, help="Provider-reported exact cost")
    p_rec.add_argument("--usage-style", choices=("portable", "anthropic"), default="portable")
    p_rec.add_argument("--cache-ttl", choices=("5m", "1h"), default="5m")
    p_rec.add_argument("--note", default="")

    sub.add_parser("summary", help="Print exact rational ledger summary")

    p_guard = sub.add_parser("guard", help="Check limit BEFORE running a command (refuses with exit 42 if over cap)")
    p_guard.add_argument("--limit", required=True)
    p_guard.add_argument("command", nargs=argparse.REMAINDER, help="Command to run (prefix with --)")

    args = parser.parse_args(argv)
    try:
        pricing = PricingTable.from_json_file(args.prices) if args.prices else PricingTable()
        ledger = CostLedger(args.ledger, backend=args.backend, pricing=pricing)

        if args.cmd == "check":
            spent = ledger.check_limit(
                args.limit,
                currency=args.currency,
                run_id=args.run_id,
                projected_cost=args.projected,
            )
            limit = to_fraction(args.limit, name="limit")
            remaining = limit - spent
            payload = {
                "allowed": True,
                "currency": args.currency,
                "spent_fraction": f"{spent.numerator}/{spent.denominator}",
                "spent_decimal": fraction_to_decimal_str(spent),
                "limit_fraction": f"{limit.numerator}/{limit.denominator}",
                "limit_decimal": fraction_to_decimal_str(limit),
                "remaining_decimal": fraction_to_decimal_str(remaining),
            }
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                print(
                    f"OK: spent {format_currency(spent, args.currency)} / "
                    f"limit {format_currency(limit, args.currency)} "
                    f"(remaining {format_currency(remaining, args.currency)})"
                )
            return 0

        if args.cmd == "record":
            usage: dict[str, Any] = {}
            if args.usage_json:
                raw = sys.stdin.read() if args.usage_json == "-" else args.usage_json
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise CostGuardError("--usage-json must decode to a JSON object")
                usage.update(parsed)
            if args.input_tokens is not None:
                usage["input_tokens"] = args.input_tokens
            if args.output_tokens is not None:
                usage["output_tokens"] = args.output_tokens
            if args.cache_read_tokens:
                usage["cached_input_tokens"] = args.cache_read_tokens
            if args.cache_write_tokens:
                usage["cache_creation_input_tokens"] = args.cache_write_tokens
            if args.reported_cost is not None:
                usage["cost"] = args.reported_cost

            entry = ledger.record(
                usage or None,
                model=args.model,
                route=args.route,
                status=args.status,
                run_id=args.run_id or "default",
                usage_style=args.usage_style,
                cache_ttl=args.cache_ttl,
                note=args.note,
            )
            if args.json:
                print(json.dumps(entry, indent=2))
            else:
                amt_disp = (
                    f"{entry['amount_decimal']} {entry['currency']}"
                    if entry["amount_decimal"] is not None
                    else f"({entry['basis']})"
                )
                print(
                    f"Recorded status={entry['status']} basis={entry['basis']} "
                    f"model={entry['model']} amount={amt_disp}"
                )
            return 0

        if args.cmd == "summary":
            summ = ledger.summary(run_id=args.run_id)
            if args.json:
                print(json.dumps(summ, indent=2))
            else:
                print(f"Ledger: {summ['ledger_path']} ({summ['backend']}, entries={summ['total_entries']})")
                for cur, vals in summ["totals"].items():
                    print(f"  Total {cur}: {vals['decimal']} (exact={vals['exact_fraction']})")
                print(f"  Bases:    {summ['basis_counts']}")
                print(f"  Statuses: {summ['status_counts']}")
            return 0

        if args.cmd == "guard":
            cmd = list(args.command)
            if cmd and cmd[0] == "--":
                cmd = cmd[1:]
            if not cmd:
                raise CostGuardError("guard requires a command after --")
            ledger.check_limit(args.limit, currency=args.currency, run_id=args.run_id)
            proc = subprocess.run(cmd, check=False)
            return proc.returncode

    except CostLimitReached as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "allowed": False,
                        "error": str(exc),
                        "currency": exc.currency,
                        "spent_fraction": f"{exc.spent.numerator}/{exc.spent.denominator}",
                        "spent_decimal": fraction_to_decimal_str(exc.spent),
                        "limit_fraction": f"{exc.limit.numerator}/{exc.limit.denominator}",
                        "limit_decimal": fraction_to_decimal_str(exc.limit),
                    },
                    indent=2,
                )
            )
        else:
            sys.stderr.write(f"COST_LIMIT_REACHED: {exc}\n")
        return EXIT_COST_LIMIT
    except CostGuardError as exc:
        sys.stderr.write(f"cost_guard error: {exc}\n")
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
