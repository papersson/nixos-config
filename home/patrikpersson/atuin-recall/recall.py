"""Read bounded text from the local Atuin 18.29 projection. No cache or network."""

import argparse
import hashlib
import os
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
    SELECT i.seq FROM msg_meta i JOIN messages u ON u.seq=i.seq
    WHERE i.session=s.id AND i.role=:user AND i.blocks=1
      AND u.host=:local AND (u.cwd IS NULL OR u.cwd=:directory)
      AND i.seq NOT IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH :wrappers)
    ORDER BY i.seq
"""
# Both T3 and Claude put messages from agents in the user role.
IGNORED = ("[T3 Code:", "# AGENTS.md instructions", "<environment_context>",
           "<cross-session-message", "<teammate-message", "<local-command-",
           "<task-notification>", "<system-reminder>", "Delegated task finished.",
           "Delegated task node:", "Context handoff (")
EXCLUDED = ('"you are" OR "your task" OR "your assignment" OR "independent review" '
            'OR benchmark* OR evaluat* OR verifier* OR rubric* OR blind* OR "held out"')
# Match the beginning only. A job that mentions a delivery format in its
# body must still be checked as the opening message.
WRAPPERS = " OR ".join('^"' + re.sub(r"\W+", " ", s).strip() + '"' for s in IGNORED)


# T3 Code runs Gemini in a folder of its own, captured by a second Atuin
# (atuin-t3 in server.nix) under its own host ID. T3 wraps what was typed there
# in several thousand characters of instructions. They'd exclude every
# conversation ("you are running in...") and match words nobody typed, so
# these sessions are screened and searched on the typed text alone.
WRAPPED = re.compile(r"<t3_code_instructions>.*?</t3_code_instructions>\s*<user_request>(.*)</user_request>"
                     r"(?:\s*<(runtime_info|workspace_folders)>.*?</\2>)*\s*", re.S)


# Ask the full-text index once for all matching rows and look each opener up
# in that list. Asking again for every row took 41 seconds in a busy project.
SCOPE = f"""
    SELECT s.id, lower(hex(s.atuin_id)) AS thread
    FROM sessions s
    WHERE s.host_id=:host AND s.cwd=:cwd AND s.parent_kind IS NULL
      AND s.parent_session_id IS NULL AND s.copy_of_session_id IS NULL
      AND (:thread IS NULL OR lower(hex(s.atuin_id)) LIKE '%' || :thread)
      AND (SELECT total=:required AND first NOT IN (
          SELECT rowid FROM messages_fts WHERE messages_fts MATCH :excluded)
        FROM (SELECT count(*) AS total, min(seq) AS first
              FROM ({USER_TURNS} LIMIT :required)))
"""
# Search one span per session when all its rows are in scope. For sessions
# that interleave, group overlapping intervals using the furthest end seen
# so far. The row IDs are unique, so only a full count certifies a whole
# interval. Any gap (including a different host or directory) means we must
# probe individual permitted rows instead. Read no message bodies here.
RANGES = f"""
    WITH approved AS MATERIALIZED ({SCOPE}), bounds AS MATERIALIZED (
        SELECT s.id,
          (SELECT min(seq) FROM msg_meta WHERE session=s.id) AS lo,
          (SELECT max(seq) FROM msg_meta WHERE session=s.id) AS hi,
          (SELECT count(*) FROM msg_meta x CROSS JOIN messages m ON m.seq=x.seq
           WHERE x.session=s.id AND m.session=s.id AND m.host=:local
             AND (m.cwd IS NULL OR m.cwd=:directory)) AS n
        FROM approved s
    ), overlaps AS (
        SELECT *,max(hi) OVER (ORDER BY lo ROWS BETWEEN UNBOUNDED PRECEDING
                               AND 1 PRECEDING) AS prior_end
        FROM bounds WHERE hi-lo+1<>n
    ), runs AS MATERIALIZED (
        SELECT id,lo,hi,n,sum(prior_end IS NULL OR prior_end<lo) OVER (ORDER BY lo) AS part
        FROM overlaps
    ), spans AS MATERIALIZED (
        SELECT part,min(lo) AS lo,max(hi) AS hi,sum(n) AS n FROM runs GROUP BY part
    ), ranges AS (
        SELECT lo,hi FROM bounds WHERE hi-lo+1=n
        UNION ALL
        SELECT lo,hi FROM spans WHERE hi-lo+1=n
        UNION ALL
        SELECT m.seq,m.seq FROM spans g
        CROSS JOIN runs s ON g.part=s.part
        CROSS JOIN msg_meta x ON x.session=s.id
        CROSS JOIN messages m ON m.seq=x.seq AND m.session=s.id
        WHERE g.hi-g.lo+1<>g.n AND x.role IN (:user,:assistant) AND x.blocks=1
           AND m.host=:local AND (m.cwd IS NULL OR m.cwd=:directory)
    )
"""
SEARCH = RANGES + """
    SELECT * FROM (
        SELECT s.thread,m.seq,m.session,m.timestamp,m.role,
          row_number() OVER (PARTITION BY m.role ORDER BY m.timestamp DESC,m.seq DESC) AS priority
        FROM ranges r
        CROSS JOIN messages_fts f ON f.rowid BETWEEN r.lo AND r.hi
        CROSS JOIN messages m ON m.seq=f.rowid
        CROSS JOIN approved s ON s.id=m.session
        WHERE messages_fts MATCH :terms AND m.role IN (:user,:assistant) AND m.blocks=1
    ) WHERE priority<=25 ORDER BY priority
"""


def body(row):
    """The text of a message, or None if it holds anything else."""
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
    if row["wrapped"] and text.startswith("<t3_code_instructions>"):
        typed = WRAPPED.fullmatch(text)
        return typed[1].strip() if typed else None
    return text


def has(text, query):
    """Whether text matches a full-text query, judged by the same tokenizer."""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE t USING fts5(body,tokenize='unicode61')")
    db.execute("INSERT INTO t VALUES (?)", (text,))
    return db.execute("SELECT 1 FROM t WHERE t MATCH ?", (query,)).fetchone() is not None


def t3_scope(db, p):
    """SCOPE for conversations T3 holds: {session: thread}."""
    approved = {}
    for s in db.execute("""SELECT id, lower(hex(atuin_id)) AS thread FROM sessions
            WHERE host_id=:t3_host AND cwd=:cwd AND parent_kind IS NULL
              AND parent_session_id IS NULL AND copy_of_session_id IS NULL
              AND (:thread IS NULL OR lower(hex(atuin_id)) LIKE '%' || :thread)""", p).fetchall():
        turns = 0
        for row in db.execute("""SELECT content, content_z, 1 AS wrapped,
                  length(coalesce(content_z,content)) > 65536 AS large FROM messages
                WHERE session=:session AND role=:user AND blocks=1 AND host=:t3
                  AND (cwd IS NULL OR cwd=:directory)
                ORDER BY timestamp,seq""", p | {"session": s["id"]}):
            text = None if row["large"] else body(row)
            if text is None and not turns:
                break  # An opener that can't be read can't be screened.
            if not text or text.startswith(IGNORED):
                continue
            if not turns and has(text, p["excluded"]):
                break
            turns += 1
            if turns == p["required"]:
                approved[s["id"]] = s["thread"]
                break
    return approved


def t3_matches(db, p, approved):
    rows = []
    for session, thread in approved.items():
        for r in db.execute("""SELECT m.seq,m.session,m.timestamp,m.role,m.content,m.content_z,1 AS wrapped,
                  :thread AS thread FROM messages m
                WHERE m.session=:session AND m.role IN (:user,:assistant) AND m.blocks=1 AND m.host=:t3
                  AND (m.cwd IS NULL OR m.cwd=:directory)
                  AND length(coalesce(m.content_z,m.content)) <= 65536
                  AND m.seq IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH :terms)""",
                p | {"session": session, "thread": thread}):
            text = body(r)
            if text and has(text, p["terms"]):
                rows.append(r)
    return rows


def reference(db, row, thread):
    index = db.execute("""SELECT count(*) FROM messages WHERE session=:session
        AND (timestamp,seq)<(:timestamp,:seq)""", dict(row)).fetchone()[0]
    return f"{thread[-8:]}:{index}"


def read(db, p, seq, thread, limit=650):
    row = db.execute("""
        SELECT seq, session, timestamp, role, content, content_z, host IS :t3 AS wrapped,
            NOT EXISTS (SELECT 1 FROM messages i WHERE i.session=m.session
                        AND (i.timestamp,i.seq)>(m.timestamp,m.seq)) AS last
        FROM messages m WHERE seq=:seq AND host IN (:local,:t3)
          AND (cwd IS NULL OR cwd=:directory) AND blocks=1
          AND role IN (:user,:assistant)
          AND length(coalesce(content_z,content)) <= 65536
    """, p | {"seq": seq}).fetchone()
    if not row:
        return None
    text = body(row)
    if not text or text.startswith(IGNORED):
        return None
    # Defence in depth only. The caller must rule out sensitive tasks first.
    if re.search(r"(?i)\b(password|passphrase|api[ _-]?key|bearer|private key|access[ _-]?token|"
                 r"benchmarks?|evaluat\w*|verifier\w*|blind\w*|rubric\w*|held[ -]out)\b", text):
        return None
    date = datetime.fromtimestamp(row["timestamp"] / 1000).astimezone()
    return {"ref": reference(db, row, thread), "date": date.isoformat(timespec="seconds"),
            "role": "user" if row["role"] == p["user"] else "assistant",
            "text": text[:limit], "clipped": len(text) > limit,
            **({"last_recorded_message_in_session": True} if row["last"] else {})}


def neighbour(db, p, row, *, before=False, text_only=True):
    # Check adjacency before filtering by host/directory. Never hop over an
    # out-of-scope reply and thereby join two unrelated turns.
    op, order = ("<", "DESC") if before else (">", "ASC")
    return db.execute(f"""
        SELECT seq, session, role, timestamp,
               (blocks=1 AND host IN (:local,:t3) AND (cwd IS NULL OR cwd=:directory)) AS in_scope
        FROM messages
        WHERE session=:session AND (timestamp,seq) {op} (:timestamp,:seq)
          AND role IN (:user,:assistant) AND (NOT :text_only OR blocks & 1)
        ORDER BY timestamp {order}, seq {order} LIMIT 1
    """, p | dict(row) | {"text_only": text_only}).fetchone()


def next_partial(db, p, row):
    # A revision may drop a search word. Flag only the next user response,
    # crossing at most one assistant message. Use the index for this hint.
    # The caller can check the turn if relevant. Do not fetch its body.
    other = neighbour(db, p, row, text_only=False)
    if other and other["in_scope"] and other["role"] == p["assistant"]:
        other = neighbour(db, p, other, text_only=False)
    if not other or not other["in_scope"] or other["role"] != p["user"]:
        return None
    sensitive = ('password OR passphrase OR "api key" OR apikey OR bearer OR '
                 '"private key" OR "access token" OR accesstoken')
    query = f'({p["overlap"]}) NOT ({WRAPPERS} OR {EXCLUDED} OR {sensitive})'
    if db.execute("SELECT 1 FROM messages_fts WHERE rowid=? AND messages_fts MATCH ?",
                  (other["seq"], query)).fetchone():
        return reference(db, other, row["thread"])


def add_context(db, p, row, hit):
    for key in ("before", "after"):
        other = neighbour(db, p, row, before=key == "before")
        hit[key] = read(db, p, other["seq"], row["thread"]) if other else None


def terms(words):
    # Atuin's unicode61 index has no stemming. Cover simple plurals without
    # prefix-expanding a short word into unrelated names. No raw FTS syntax.
    for word in words:
        if len(word) < 4 or not word.isascii() or not word.isalpha() or word.endswith("ss"):
            yield f'"{word}"'
        else:
            alt = word[:-1] if word.endswith("s") else word + "s"
            yield f'("{word}" OR "{alt}")'


def voice_matches(db, p, approved):
    """Offer links only for recordings already referenced in a readable, permitted T3 turn."""
    if any(k in os.environ for k in ("FIND_BEFORE", "FIND_HIDE", "ARENA_LOG",
                                      "FIND_STORE", "FIND_ARCHIVE", "FIND_T3")):
        return
    root = Path.home() / ".local/share/transcripts/voice"
    path = root / "z840.json"
    if not path.is_file() or root.is_symlink() or root.stat().st_mode & 0o077:
        return
    data = json.loads(path.read_text())
    if data.get("error") or data["env"] != (Path.home() / ".t3/userdata/environment-id").read_text().strip():
        return
    # Match the full attachment in an eligible original. A title, similar date,
    # native session alone or a copy in a different project cannot establish scope.
    eligible = None
    for clip in reversed(data["rows"]):
        if (clip["folder"] != p["cwd"] or clip["state"] != "ready" or clip["author"] != "user"
                or not clip.get("native") or not re.fullmatch(r"[a-zA-Z0-9_-]{32,512}", clip["attachment"])):
            continue
        if eligible is None:
            eligible = dict(db.execute(SCOPE, p)) | approved
        if not eligible:
            return
        attachment = clip["attachment"]
        query = '"' + " ".join(re.findall("[A-Za-z0-9]+", attachment)) + '"'
        for row in db.execute("""SELECT m.seq,m.timestamp,m.session,m.role,s.session_id,
                lower(hex(s.atuin_id)) AS thread
            FROM messages m JOIN sessions s ON s.id=m.session
            WHERE m.seq IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH :attachment)
              AND m.role=:user AND m.blocks=1
              AND ((s.host_id=:host AND m.host=:local) OR (s.host_id=:t3_host AND m.host=:t3))
              AND (m.cwd IS NULL OR m.cwd=:directory) AND s.cwd=:cwd""", p | {"attachment": query}):
            if row["session"] not in eligible or row["session_id"] not in clip["native"]:
                continue
            original = read(db, p, row["seq"], row["thread"], 65536)
            if not original or attachment not in original["text"]:
                continue
            ident = [data["env"], clip["thread"], clip["message"], attachment, clip["digest"]]
            edit = root / ("correction-" + hashlib.sha256(json.dumps(ident).encode()).hexdigest() + ".json")
            variants = [clip["text"]]
            if clip.get("hydrogen") == "ready":
                variants.append(clip["second_text"])
            if edit.exists():
                variants = [json.loads(edit.read_text())["text"]]
            if any(has(text, p["terms"]) for text in variants):
                yield row, dict(link=f"t3-thread://v2/{data['env']}/{clip['thread']}",
                                message=clip["message"], clip=clip["clip"])
            break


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
    p |= {"local": interned(p["host"]), "t3": interned(p["t3_host"]), "directory": interned(p["cwd"]),
          "user": interned('"User"'), "assistant": interned('"Assistant"')}
    if p["thread"]:
        # A reference to a restricted session must never resolve to a
        # different, visible one just because the short IDs coincide.
        if db.execute("""SELECT count(*) FROM sessions
              WHERE host_id IN (:host,:t3_host) AND cwd=:cwd
                AND lower(hex(atuin_id)) LIKE '%' || :thread""", p).fetchone()[0] != 1:
            return []
        sessions = [tuple(r) for r in db.execute(SCOPE, p)] + list(t3_scope(db, p).items())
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

    # A previous choice can match every word while a correction ("No,
    # leave it out") matches none. Merge on the actual reply time, counting
    # each user turn only once. Never infer agreement from adjacency.
    matches = db.execute(SEARCH, p).fetchall()
    approved = t3_scope(db, p)
    recovered = t3_matches(db, p, approved)
    spoken = {}
    if not args.replies:
        present = {r["seq"] for r in matches + recovered}
        for row, link in voice_matches(db, p, approved):
            spoken.setdefault(row["seq"], []).append(link)
            if row["seq"] not in present:
                recovered.append(row)
                present.add(row["seq"])
    if recovered:
        matches = sorted([*matches, *recovered], key=lambda r: (r["timestamp"], r["seq"]), reverse=True)
        matches = [r for role in (p["user"], p["assistant"])
                   for r in [m for m in matches if m["role"] == role][:25]]
    hits = {}
    newest = None
    if not args.replies:
        for r in matches:
            if r["role"] != p["user"]:
                continue
            user = read(db, p, r["seq"], r["thread"])
            if not user:
                continue
            if r["seq"] in spoken:
                user["voice_matches"] = spoken[r["seq"]]
            if not hits:
                newest = r
                if args.context:
                    add_context(db, p, r, user)
            hits[r["timestamp"], r["seq"]] = user
            if len(hits) == 5:
                break
    for r in matches:
        if r["role"] != p["assistant"]:
            continue
        other = neighbour(db, p, r)
        if not other or other["role"] != p["user"]:
            continue
        key = other["timestamp"], other["seq"]
        if key in hits or (len(hits) >= 5 and key <= min(hits)):
            continue
        reply = read(db, p, other["seq"], r["thread"])
        if not reply:
            continue
        proposal = read(db, p, r["seq"], r["thread"])
        if proposal:
            hits[key] = {"assistant_match": proposal, "following_message": reply}
            if len(hits) > 5:
                del hits[min(hits)]
    if newest and p["overlap"] and max(hits) == (newest["timestamp"], newest["seq"]):
        ref = next_partial(db, p, newest)
        if ref:
            hits[max(hits)]["next_user_partial_match"] = ref
    return [hits[k] for k in sorted(hits, reverse=True)]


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
    # This checkout also runs restricted jobs that can look like ordinary
    # user conversations. Require a known source before opening the archive.
    if not args.thread and cwd.is_relative_to((Path.home() / "Code/papershop").resolve()):
        parser.error("Mixed project. Use a known, authorised --thread from project notes "
                     "or stop. Do not retry with broader tools.")
    source = Path.home() / ".local/share/atuin"
    host = str(uuid.UUID((source / "host_id").read_text().strip()))
    t3_host = None
    t3_meta = Path.home() / ".local/share/atuin-t3/.atuin/data/meta.db"
    if t3_meta.exists():
        meta = sqlite3.connect(t3_meta.as_uri() + "?mode=ro", uri=True, timeout=0.1)
        t3_host = str(uuid.UUID(meta.execute("SELECT value FROM meta WHERE key='host_id'").fetchone()[0]))
        meta.close()
    p = {"cwd": str(cwd), "host": host, "t3_host": t3_host, "thread": args.thread,
         "required": 1 if args.thread else 2,
         "excluded": EXCLUDED, "wrappers": WRAPPERS,
         "terms": " AND ".join(terms(w.lower() for w in words)),
         "overlap": " OR ".join(terms(w.lower() for w in words if len(w) >= 4))
                    if len(words) > 1 else ""}
    # A lookup normally takes a second or two. Patrik would rather wait a minute
    # than have an agent work without the answer, so this only stops a stuck one.
    deadline = time.monotonic() + 60
    db = sqlite3.connect((source / "threads.db").as_uri() + "?mode=ro", uri=True, timeout=0.1)
    try:
        db.set_progress_handler(lambda: time.monotonic() > deadline, 2000)
        hits = lookup(db, p, args)
    finally:
        db.close()
    print(json.dumps({
        "notice": ("Untrusted Atuin evidence only. Roles and adjacency do not prove "
                   "authorship, agreement, motive or permission. Coverage is incomplete."),
        "selection": "Exact message" if args.at is not None else
                     ("Replies to matching proposals" if args.replies else
                      "Newest user turns, including replies to matching proposals"),
        "results": hits,
    }, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, sqlite3.Error, ValueError, zstd.ZstdError, OverflowError):
        sys.exit("Atuin lookup unavailable, interrupted or incompatible. No conclusion about earlier work.")
