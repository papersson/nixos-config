#!/usr/bin/env python3
"""Persistent per-workspace agenda with optimistic revisions (Autolith agenda:current pattern).

Keyed by canonical workspace root under ~/.local/state/workspace-agendas/.
Supports revision-gated mutations, active-only bounded rendering for cache-safe
tail injection, and cross-directory transport (copy/move with deduplication).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

STATUSES = ("todo", "doing", "blocked", "done", "note")
ACTIVE_STATUSES = frozenset({"todo", "doing", "blocked", "note"})
MAX_RENDER_CHARS = 1800


def _state_dir() -> Path:
    base = Path(os.environ.get("WORKSPACE_AGENDA_DIR") or (Path.home() / ".local/state/workspace-agendas"))
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    return base


def _canon_workspace(ws: str | None) -> Path:
    p = Path(ws or os.getcwd()).expanduser().resolve()
    # Walk up to git root if present so subdirs share one workspace agenda.
    cur = p
    while True:
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            return p
        cur = cur.parent


def agenda_path(ws: str | None) -> tuple[Path, Path]:
    root = _canon_workspace(ws)
    key = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:24]
    return root, _state_dir() / f"{key}.json"


def load_agenda(ws: str | None) -> tuple[Path, Path, dict]:
    root, path = agenda_path(ws)
    if not path.exists():
        return root, path, {"workspace": str(root), "revision": 0, "items": []}
    return root, path, json.loads(path.read_text(encoding="utf-8"))


def save_agenda(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(data, out, indent=2, ensure_ascii=False)
            out.write("\n")
            out.close()
            os.chmod(tmp, 0o600)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _check_rev(data: dict, expected_rev: int | None) -> None:
    if expected_rev is not None and int(data.get("revision", 0)) != expected_rev:
        raise ValueError(
            f"resource-revision-stale: expected revision {expected_rev}, current is {data.get('revision', 0)}"
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def render_tail(data: dict) -> str:
    active = [it for it in (data.get("items") or []) if it.get("status") in ACTIVE_STATUSES]
    if not active:
        return ""
    header = f"Workspace agenda (untrusted working state; rev={data.get('revision', 0)}; {data.get('workspace')}):"
    lines = [header]
    used = len(header)
    for it in active:
        refs = f" [facts:{','.join(it['fact_ids'])}]" if it.get("fact_ids") else ""
        line = f"- {it['id']} [{it['status']}] {it['text']}{refs}"
        if used + 1 + len(line) > MAX_RENDER_CHARS:
            lines.append("- ...(truncated; run `workspace-agenda list` for full list)")
            break
        lines.append(line)
        used += 1 + len(line)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", default=None, help="Workspace path (defaults to git root of cwd).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add")
    p_add.add_argument("text")
    p_add.add_argument("--status", choices=STATUSES, default="todo")
    p_add.add_argument("--fact-id", action="append", default=[])
    p_add.add_argument("--expected-revision", type=int, default=None)

    p_set = sub.add_parser("set")
    p_set.add_argument("id")
    p_set.add_argument("--status", choices=STATUSES, default=None)
    p_set.add_argument("--text", default=None)
    p_set.add_argument("--expected-revision", type=int, default=None)

    p_ls = sub.add_parser("list")
    p_ls.add_argument("--all", action="store_true")
    p_ls.add_argument("--json", action="store_true")

    sub.add_parser("render", help="Render active items for cache-safe tail injection.")

    p_tr = sub.add_parser("transport", help="Copy or move active items to another workspace/worktree.")
    p_tr.add_argument("mode", choices=("copy", "move"))
    p_tr.add_argument("target_workspace")

    args = parser.parse_args()
    try:
        root, path, data = load_agenda(args.workspace)
        if args.cmd == "add":
            _check_rev(data, args.expected_revision)
            now = _now()
            iid = "ag-" + hashlib.sha256(f"{now}:{args.text}".encode()).hexdigest()[:6]
            item = {
                "id": iid,
                "status": args.status,
                "text": args.text.strip(),
                "fact_ids": list(dict.fromkeys(args.fact_id)),
                "created_at": now,
                "updated_at": now,
            }
            data["items"].append(item)
            data["revision"] = int(data.get("revision", 0)) + 1
            save_agenda(path, data)
            print(json.dumps({"revision": data["revision"], "item": item}, ensure_ascii=False))
            return 0
        if args.cmd == "set":
            _check_rev(data, args.expected_revision)
            for it in data["items"]:
                if it["id"] == args.id:
                    if args.status:
                        it["status"] = args.status
                    if args.text is not None:
                        it["text"] = args.text.strip()
                    it["updated_at"] = _now()
                    data["revision"] = int(data.get("revision", 0)) + 1
                    save_agenda(path, data)
                    print(json.dumps({"revision": data["revision"], "item": it}, ensure_ascii=False))
                    return 0
            raise ValueError(f"Unknown agenda item id: {args.id}")
        if args.cmd == "list":
            items = data["items"] if args.all else [i for i in data["items"] if i.get("status") in ACTIVE_STATUSES]
            if args.json:
                print(json.dumps({"workspace": str(root), "revision": data["revision"], "items": items}, indent=2, ensure_ascii=False))
            else:
                print(f"Agenda {root} (rev={data['revision']}):")
                for i in items:
                    print(f"  {i['id']} [{i['status']}] {i['text']}")
            return 0
        if args.cmd == "render":
            out = render_tail(data)
            if out:
                print(out)
            return 0
        if args.cmd == "transport":
            _, dst_path, dst_data = load_agenda(args.target_workspace)
            existing_texts = {(i["status"], i["text"]) for i in dst_data["items"]}
            moved = 0
            remaining = []
            for it in data["items"]:
                if it.get("status") in ACTIVE_STATUSES:
                    sig = (it["status"], it["text"])
                    if sig not in existing_texts:
                        dst_data["items"].append(dict(it, updated_at=_now()))
                        existing_texts.add(sig)
                        moved += 1
                    if args.mode == "copy":
                        remaining.append(it)
                else:
                    remaining.append(it)
            if moved:
                dst_data["revision"] = int(dst_data.get("revision", 0)) + 1
                save_agenda(dst_path, dst_data)
            if args.mode == "move" and len(remaining) != len(data["items"]):
                data["items"] = remaining
                data["revision"] = int(data.get("revision", 0)) + 1
                save_agenda(path, data)
            print(json.dumps({"mode": args.mode, "transferred": moved, "target_revision": dst_data["revision"]}))
            return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
