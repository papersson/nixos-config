#!/usr/bin/env python3
"""Closed-loop agent friction tracker (Autolith papercuts pattern).

Tracks recurring friction across threads with Jaccard similarity deduplication
and enforces Autolith's core closed-loop invariant: a papercut CANNOT be closed
while its latest verification assessment is `worse`, `unchanged`, or `too-early`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

VALID_ASSESSMENTS = ("improved", "worse", "unchanged", "too-early")
BLOCKING_ASSESSMENTS = frozenset({"worse", "unchanged", "too-early"})
TOKEN_RE = re.compile(r"[a-z0-9_]+")


def default_store() -> Path:
    env = os.environ.get("PAPERCUTS_STORE")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local/state/agent-learning/papercuts.jsonl"


def _tokens(text: str) -> set[str]:
    return set(TOKEN_RE.findall((text or "").lower()))


def jaccard(a: str, b: str) -> float:
    sa, sb = _tokens(a), _tokens(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def load_all(store: Path) -> list[dict]:
    if not store.exists():
        return []
    items: list[dict] = []
    for line in store.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            items.append(json.loads(line))
    return items


def save_all(store: Path, items: list[dict]) -> None:
    store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=store.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            for item in items:
                out.write(json.dumps(item, ensure_ascii=False) + "\n")
            out.close()
            os.chmod(tmp, 0o600)
            tmp.replace(store)
        finally:
            tmp.unlink(missing_ok=True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def record_papercut(
    store: Path,
    *,
    title: str,
    detail: str = "",
    area: str = "general",
    thread_id: str | None = None,
    skill: str | None = None,
) -> tuple[str, dict]:
    items = load_all(store)
    thread = thread_id or os.environ.get("T3CODE_THREAD_ID") or "manual"
    best_idx, best_score = -1, 0.0
    for idx, it in enumerate(items):
        if it.get("status") == "closed":
            continue
        t_sim = jaccard(title, it.get("title", ""))
        d_sim = jaccard(f"{title} {detail}", f"{it.get('title', '')} {it.get('detail', '')}")
        # Autolith thresholds: title Jaccard >= 0.60 or combined >= 0.40 in same area
        if t_sim >= 0.60 or (it.get("area") == area and d_sim >= 0.40):
            score = max(t_sim, d_sim)
            if score > best_score:
                best_score = score
                best_idx = idx

    now = _now()
    if best_idx >= 0:
        it = items[best_idx]
        it["occurrences"] = int(it.get("occurrences", 1)) + 1
        threads = list(it.get("threads") or [])
        if thread not in threads:
            threads.append(thread)
        it["threads"] = threads
        if skill and skill not in (it.get("skills") or []):
            it.setdefault("skills", []).append(skill)
        if detail and detail not in (it.get("detail") or ""):
            it["detail"] = (it.get("detail") + "\n" + detail).strip()
        it["updated_at"] = now
        save_all(store, items)
        return "merged", it

    pid = "pc-" + hashlib.sha256(f"{now}:{title}".encode("utf-8")).hexdigest()[:8]
    entry = {
        "id": pid,
        "title": title.strip(),
        "detail": detail.strip(),
        "area": area.strip() or "general",
        "status": "open",
        "occurrences": 1,
        "threads": [thread],
        "skills": [skill] if skill else [],
        "fix": None,
        "assessments": [],
        "created_at": now,
        "updated_at": now,
    }
    items.append(entry)
    save_all(store, items)
    return "created", entry


def assess_papercut(store: Path, pid: str, outcome: str, note: str = "", fix: str | None = None) -> dict:
    if outcome not in VALID_ASSESSMENTS:
        raise ValueError(f"outcome must be one of {VALID_ASSESSMENTS}")
    items = load_all(store)
    for it in items:
        if it["id"] == pid:
            if fix:
                it["fix"] = fix
            it.setdefault("assessments", []).append({
                "outcome": outcome,
                "note": note.strip(),
                "at": _now(),
            })
            it["updated_at"] = _now()
            save_all(store, items)
            return it
    raise ValueError(f"Unknown papercut id: {pid}")


def close_papercut(store: Path, pid: str, note: str = "") -> dict:
    items = load_all(store)
    for it in items:
        if it["id"] == pid:
            assessments = it.get("assessments") or []
            if not assessments:
                raise ValueError(
                    f"Cannot close {pid}: no effectiveness assessment recorded yet. "
                    "Run `papercuts assess <id> --outcome improved` after verifying the fix."
                )
            latest = assessments[-1]["outcome"]
            if latest in BLOCKING_ASSESSMENTS:
                raise ValueError(
                    f"Cannot close {pid}: latest assessment is '{latest}' (must be 'improved' before closure)."
                )
            it["status"] = "closed"
            it["closed_at"] = _now()
            if note:
                it["close_note"] = note.strip()
            it["updated_at"] = it["closed_at"]
            save_all(store, items)
            return it
    raise ValueError(f"Unknown papercut id: {pid}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", default=None, help="Override papercuts JSONL path.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="Record or deduplicate a recurring friction item.")
    p_add.add_argument("title")
    p_add.add_argument("--detail", default="")
    p_add.add_argument("--area", default="general")
    p_add.add_argument("--thread", default=None)
    p_add.add_argument("--skill", default=None)

    p_ls = sub.add_parser("list", help="List papercuts sorted by thread frequency.")
    p_ls.add_argument("--all", action="store_true", help="Include closed items.")
    p_ls.add_argument("--json", action="store_true")

    p_ass = sub.add_parser("assess", help="Record a verification outcome after attempting a fix.")
    p_ass.add_argument("id")
    p_ass.add_argument("--outcome", choices=VALID_ASSESSMENTS, required=True)
    p_ass.add_argument("--fix", default=None)
    p_ass.add_argument("--note", default="")

    p_cl = sub.add_parser("close", help="Close a papercut (refused unless latest assessment is 'improved').")
    p_cl.add_argument("id")
    p_cl.add_argument("--note", default="")

    args = parser.parse_args()
    store = Path(args.store).expanduser() if args.store else default_store()

    try:
        if args.cmd == "add":
            action, item = record_papercut(
                store, title=args.title, detail=args.detail, area=args.area, thread_id=args.thread, skill=args.skill
            )
            print(json.dumps({"action": action, "item": item}, ensure_ascii=False))
            return 0
        if args.cmd == "list":
            items = load_all(store)
            if not args.all:
                items = [i for i in items if i.get("status") != "closed"]
            items.sort(key=lambda i: (-len(i.get("threads") or []), -int(i.get("occurrences", 1)), i.get("created_at", "")))
            if args.json:
                print(json.dumps(items, indent=2, ensure_ascii=False))
            else:
                if not items:
                    print("No open papercuts.")
                for i in items:
                    latest = (i.get("assessments") or [{}])[-1].get("outcome", "unassessed")
                    print(f"{i['id']} [{i['status']}/{latest}] ({len(i.get('threads') or [])}t/{i['occurrences']}x) [{i['area']}] {i['title']}")
            return 0
        if args.cmd == "assess":
            item = assess_papercut(store, args.id, args.outcome, note=args.note, fix=args.fix)
            print(json.dumps(item, ensure_ascii=False))
            return 0
        if args.cmd == "close":
            item = close_papercut(store, args.id, note=args.note)
            print(json.dumps(item, ensure_ascii=False))
            return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
