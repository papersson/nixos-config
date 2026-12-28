#!/usr/bin/env python3
"""Home Assistant notifier for z840 with quiet-hours digest and [SILENT] filtering.

Backward compatible with:
  ha-notify <message>
  ha-notify <title> <message>

Additions (borrowed from Hermes response_filters + quiet-hours discipline):
- Suppresses agent no-op tokens (`[SILENT]`, `NO_REPLY`, `[NO_REPLY]`, empty text).
- During quiet hours (22:30-07:30 Europe/Stockholm by default), non-urgent alerts
  queue to a local JSONL file and flush as a single digest at 07:30 via `--flush`.
- `--urgent` (or HA_NOTIFY_URGENT=1) always delivers immediately (for UPS/ZFS/service-down).
"""
from __future__ import annotations

import argparse
from datetime import datetime, time as dtime
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unicodedata
from urllib import request as urlrequest
from zoneinfo import ZoneInfo

DEFAULT_WEBHOOK = "http://127.0.0.1:8123/api/webhook/z840_notify"
DEFAULT_TZ = "Europe/Stockholm"
QUIET_START = dtime(22, 30)
QUIET_END = dtime(7, 30)

_SILENT_TOKENS = frozenset({
    "[silent]",
    "silent",
    "no_reply",
    "[no_reply]",
    "no-reply",
    "[no-reply]",
    "[slent]",
    "[silemt]",
    "[静默]",
    "[沉默]",
    "[审核]",
})


def default_queue_path() -> Path:
    env = os.environ.get("HA_NOTIFY_QUEUE")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local/state/ha-notify-queue.jsonl"


def is_silent_message(text: str) -> bool:
    """Detect empty or Hermes-style [SILENT]/NO_REPLY agent outputs (stripping zero-width chars)."""
    cleaned = "".join(ch for ch in (text or "") if unicodedata.category(ch) != "Cf").strip()
    if not cleaned:
        return True
    norm = re.sub(r"\s+", " ", cleaned).strip().casefold()
    return norm in _SILENT_TOKENS


def is_quiet_hours(now: datetime | None = None, tz_name: str = DEFAULT_TZ) -> bool:
    tz = ZoneInfo(tz_name)
    local = (now or datetime.now(tz)).astimezone(tz)
    t = local.time()
    if QUIET_START > QUIET_END:
        return t >= QUIET_START or t < QUIET_END
    return QUIET_START <= t < QUIET_END


def post_webhook(url: str, title: str, message: str, timeout: float = 10.0) -> None:
    payload = json.dumps({"title": title, "message": message}, ensure_ascii=False).encode("utf-8")
    req = urlrequest.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Webhook returned HTTP {resp.status}")


def enqueue(queue_path: Path, title: str, message: str, now: datetime) -> None:
    queue_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    rec = {"ts": now.isoformat(), "title": title, "message": message}
    with queue_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    try:
        os.chmod(queue_path, 0o600)
    except OSError:
        pass


def flush_queue(queue_path: Path, url: str) -> int:
    if not queue_path.is_file():
        return 0
    lines = [ln for ln in queue_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        queue_path.unlink(missing_ok=True)
        return 0
    items = []
    for ln in lines:
        try:
            items.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    if not items:
        queue_path.unlink(missing_ok=True)
        return 0
    if len(items) == 1:
        title = items[0].get("title") or "z840"
        body = items[0].get("message") or ""
    else:
        title = f"z840 morning digest ({len(items)} notices)"
        body = "\n".join(
            f"- [{it.get('ts', '')[11:16]}] {it.get('title', 'z840')}: {it.get('message', '')}"
            for it in items
        )
    post_webhook(url, title, body)
    # Only clear queue after successful delivery.
    with tempfile.NamedTemporaryFile(mode="w", dir=queue_path.parent, delete=False) as tf:
        tmp = Path(tf.name)
    tmp.replace(queue_path)
    queue_path.unlink(missing_ok=True)
    return len(items)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--urgent", action="store_true", help="Bypass quiet hours and deliver immediately.")
    parser.add_argument("--flush", action="store_true", help="Send queued quiet-hours alerts as one digest.")
    parser.add_argument("--webhook", default=os.environ.get("HA_NOTIFY_WEBHOOK", DEFAULT_WEBHOOK))
    parser.add_argument("--queue", default=None)
    parser.add_argument("--now", default=None, help="Override ISO timestamp (for offline tests).")
    parser.add_argument("text", nargs="*", help="<message> OR <title> <message...>")
    args = parser.parse_args(argv)

    queue_path = Path(args.queue).expanduser() if args.queue else default_queue_path()
    tz = ZoneInfo(os.environ.get("HA_NOTIFY_TZ", DEFAULT_TZ))
    now = datetime.fromisoformat(args.now).astimezone(tz) if args.now else datetime.now(tz)

    if args.flush:
        sent = flush_queue(queue_path, args.webhook)
        if sent:
            print(f"ha-notify: flushed {sent} queued alert(s)")
        return 0

    if not args.text:
        parser.print_usage(sys.stderr)
        return 2

    if len(args.text) == 1:
        title = "z840"
        message = args.text[0]
    else:
        title = args.text[0]
        message = " ".join(args.text[1:])

    if is_silent_message(message):
        return 0

    urgent = args.urgent or os.environ.get("HA_NOTIFY_URGENT") == "1"
    if not urgent and is_quiet_hours(now, os.environ.get("HA_NOTIFY_TZ", DEFAULT_TZ)):
        enqueue(queue_path, title, message, now)
        return 0

    post_webhook(args.webhook, title, message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
