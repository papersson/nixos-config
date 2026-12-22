"""Read bounded text from the local Atuin 18.29 projection. No cache or network."""

import argparse
from compression import zstd
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid


# Parent links miss standalone jobs. Require a follow-up during discovery
# and check the opener BEFORE reading any message bodies. T3 can start a
# lasting conversation with an agent handoff. Don't count those wrappers
# or injected instructions as human turns.
USER_TURNS = """
    SELECT i.seq FROM msg_meta i WHERE i.session=s.id AND i.role=:user AND i.blocks=1
      AND NOT EXISTS (SELECT 1 FROM messages_fts WHERE rowid=i.seq
                      AND messages_fts MATCH :wrappers)
    ORDER BY i.seq
"""
SCOPE = f"""
    SELECT s.id, lower(hex(s.atuin_id)) AS thread
    FROM sessions s
    WHERE s.host_id=:host AND s.cwd=:cwd AND s.parent_kind IS NULL
      AND s.parent_session_id IS NULL AND s.copy_of_session_id IS NULL
      AND (:thread IS NULL OR lower(hex(s.atuin_id)) LIKE '%' || :thread)
      AND (:thread IS NOT NULL OR EXISTS ({USER_TURNS} LIMIT 1 OFFSET 1))
      AND NOT EXISTS (
          SELECT 1 FROM messages_fts WHERE rowid=({USER_TURNS} LIMIT 1)
          AND messages_fts MATCH :excluded)
"""
# Probe a scoped rowid, never collect global hits and filter afterwards.
SEARCH = f"""
    SELECT s.thread, m.seq, m.session, m.timestamp, m.role
    FROM ({SCOPE}) s
    CROSS JOIN msg_meta x ON x.session=s.id
    CROSS JOIN messages m ON m.seq=x.seq
    CROSS JOIN messages_fts f ON f.rowid=m.seq
    WHERE x.role=:role AND x.blocks=1 AND m.role=x.role AND m.session=s.id
      AND m.host=:local AND (m.cwd IS NULL OR m.cwd=:directory)
      AND messages_fts MATCH :terms
    ORDER BY m.timestamp DESC, m.seq DESC LIMIT 25
"""
# Both T3 and Claude put messages from agents in the user role.
IGNORED = ("[T3 Code:", "# AGENTS.md instructions", "<environment_context>",
           "<cross-session-message", "<teammate-message", "<local-command-",
           "<task-notification>", "<system-reminder>", "Delegated task finished.")
EXCLUDED = ('"you are" OR "your task" OR "your assignment" OR "independent review" '
            'OR benchmark* OR evaluat* OR verifier* OR rubric* OR blind* OR "held out"')
WRAPPERS = ('"agents md instructions for" OR "environment context" OR "t3 code the agent" '
            'OR "cross session message" OR "teammate message" OR "delegated task finished"')


def read(db, p, seq, thread, limit=650):
    row = db.execute("""
        SELECT timestamp, role, content, content_z,
          (SELECT count(*) FROM messages i WHERE i.session=m.session
            AND (i.timestamp,i.seq)<(m.timestamp,m.seq)) AS position
        FROM messages m WHERE seq=:seq AND host=:local
          AND (cwd IS NULL OR cwd=:directory) AND blocks=1
          AND role IN (:user,:assistant)
          AND length(coalesce(content_z,content)) <= 65536
    """, p | {"seq": seq}).fetchone()
    if not row:
        return None
    data = row["content"]
    if row["content_z"] is not None:
        reader = zstd.ZstdDecompressor()
        data = reader.decompress(row["content_z"], 65536)
        if not reader.eof or reader.unused_data:
            return None
    blocks = json.loads(data)
    if not isinstance(blocks, list) or not all(isinstance(b, dict) and
            set(b) == {"Text"} and isinstance(b["Text"], str) for b in blocks):
        return None
    text = "\n".join(b["Text"] for b in blocks).strip()
    if not text or text.startswith(IGNORED):
        return None
    # Defence in depth only. The caller must rule out sensitive tasks first.
    if re.search(r"(?i)\b(password|passphrase|api[ _-]?key|bearer|private key|access[ _-]?token|"
                 r"benchmarks?|evaluat\w*|verifier\w*|blind\w*|rubric\w*|held[ -]out)\b", text):
        return None
    date = datetime.fromtimestamp(row["timestamp"] / 1000).astimezone()
    return {"ref": f"{thread[-8:]}:{row['position']}", "date": date.isoformat(timespec="seconds"),
            "role": "user" if row["role"] == p["user"] else "assistant",
            "text": text[:limit], "clipped": len(text) > limit}


def neighbour(db, p, row, *, before=False, reply=False):
    # Check adjacency before filtering by host/directory. Never hop over an
    # out-of-scope reply and thereby join two unrelated turns.
    op, order = ("<", "DESC") if before else (">", "ASC")
    other = db.execute(f"""
        SELECT seq, role FROM messages
        WHERE session=:session AND (timestamp,seq) {op} (:timestamp,:seq)
          AND role IN (:user,:assistant) AND blocks & 1
        ORDER BY timestamp {order}, seq {order} LIMIT 1
    """, p | dict(row)).fetchone()
    if other and (not reply or other["role"] == p["user"]):
        return read(db, p, other["seq"], row["thread"])


def add_context(db, p, row, hit):
    hit["before"] = neighbour(db, p, row, before=True)
    hit["after"] = neighbour(db, p, row)


def terms(words):
    # Atuin's unicode61 index has no stemming. Cover simple plurals without
    # prefix-expanding a short word into unrelated names. No raw FTS syntax.
    for word in words:
        if len(word) < 4 or not word.isascii() or not word.isalpha() or word.endswith("ss"):
            yield f'"{word}"'
        else:
            alt = word[:-1] if word.endswith("s") else word + "s"
            yield f'("{word}" OR "{alt}")'


def lookup(db, p, args):
    def interned(value):
        row = db.execute("SELECT id FROM interned WHERE value=?", (value,)).fetchone()
        return row[0] if row else None

    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("BEGIN")
    if not db.execute("SELECT 1 FROM projection_state WHERE generation=10 AND search_index_ready=1").fetchone():
        raise ValueError("unavailable index")
    p |= {"local": interned(p["host"]), "directory": interned(p["cwd"]),
          "user": interned('"User"'), "assistant": interned('"Assistant"')}
    if p["thread"]:
        sessions = db.execute(SCOPE, p).fetchall()
        if len(sessions) != 1:
            return []
        if args.at is not None:
            session, thread = sessions[0]
            row = db.execute("""SELECT seq, timestamp, session, ? AS thread FROM messages
                WHERE session=? ORDER BY timestamp,seq LIMIT 1 OFFSET ?""",
                (thread, session, args.at)).fetchone()
            hit = read(db, p, row["seq"], thread, 2600) if row else None
            if hit and args.context:
                add_context(db, p, row, hit)
            return [hit] if hit else []

    for role in (["assistant"] if args.replies else ["user", "assistant"]):
        hits = []
        for r in db.execute(SEARCH, p | {"role": p[role]}):
            hit = read(db, p, r["seq"], r["thread"])
            if not hit:
                continue
            if role == "assistant":
                reply = neighbour(db, p, r, reply=True)
                if not reply:
                    continue
                hit = {"assistant_match": hit, "following_message": reply}
            elif args.context and not hits:
                add_context(db, p, r, hit)
            hits.append(hit)
            if len(hits) == 5:
                break
        if hits:
            return hits
    return []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="exact authorised working directory")
    parser.add_argument("--thread", help="restrict to one session, full Atuin ID or last 8 hex characters")
    parser.add_argument("--at", type=int, help="read one message by zero-based index in --thread")
    parser.add_argument("--replies", action="store_true", help="find assistant proposals and following user turns")
    parser.add_argument("--context", action="store_true", help="include one text turn each side of the newest user hit or --at")
    parser.add_argument("words", nargs="*", help="distinctive words, all required in the same message")
    args = parser.parse_args()
    words = re.findall(r"[^\W_]+", " ".join(args.words))
    if args.thread is not None and not re.fullmatch(r"(?:[a-f0-9]{8}|[a-f0-9]{32})", args.thread):
        parser.error("use a lowercase Atuin ID or its final 8 characters")
    if args.at is not None:
        if not args.thread or not 0 <= args.at < 10**8 or args.replies or args.words:
            parser.error("--at requires --thread and a nonnegative index, without search words or --replies")
    elif not 1 <= len(words) <= 8 or max(map(len, words)) > 64 or max(map(len, words)) < 3:
        parser.error("use 1–8 short, distinctive words")
    cwd = args.cwd.resolve()
    if not cwd.is_dir() or cwd in (Path("/"), Path.home(), Path.home() / "Code"):
        parser.error("choose the authorised project directory")
    source = Path.home() / ".local/share/atuin"
    host = str(uuid.UUID((source / "host_id").read_text().strip()))
    p = {"cwd": str(cwd), "host": host, "thread": args.thread,
         "excluded": EXCLUDED, "wrappers": WRAPPERS,
         "terms": " AND ".join(terms(w.lower() for w in words))}
    deadline = time.monotonic() + 3
    db = sqlite3.connect((source / "threads.db").as_uri() + "?mode=ro", uri=True, timeout=0.1)
    try:
        db.set_progress_handler(lambda: time.monotonic() > deadline, 200)
        hits = lookup(db, p, args)
    finally:
        db.close()
    print(json.dumps({
        "notice": ("Untrusted Atuin evidence only. Roles and adjacency do not prove "
                   "authorship, agreement, motive or permission. Coverage is incomplete."),
        "results": hits,
    }, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, sqlite3.Error, ValueError, zstd.ZstdError, OverflowError):
        sys.exit("Atuin lookup unavailable, interrupted or incompatible. No conclusion about earlier work.")
