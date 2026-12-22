"""Build-time checks on invented messages. Never touch the real Atuin home."""

from compression import zstd
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from uuid import UUID


program = Path(sys.argv[1]).resolve()
host = UUID(int=1)
with tempfile.TemporaryDirectory() as work:
    home = Path(work)
    project = home / "example"
    project.mkdir()
    source = home / ".local/share/atuin"
    source.mkdir(parents=True)
    (source / "host_id").write_text(host.hex)
    db = sqlite3.connect(source / "threads.db")
    db.executescript("""
        CREATE TABLE projection_state(generation,search_index_ready);
        INSERT INTO projection_state VALUES(10,1);
        CREATE TABLE interned(id INTEGER PRIMARY KEY,value TEXT UNIQUE);
        INSERT INTO interned VALUES (1,'"User"'),(2,'"Assistant"'),(3,'"Tool"');
        CREATE TABLE sessions(id INTEGER PRIMARY KEY,atuin_id,host_id,cwd,parent_kind,
                              parent_session_id,copy_of_session_id);
        CREATE TABLE messages(seq INTEGER PRIMARY KEY,session,timestamp,role,blocks,
                              host,cwd,content TEXT,content_z BLOB);
        CREATE TABLE msg_meta(seq INTEGER PRIMARY KEY,session,role,blocks);
        CREATE VIRTUAL TABLE messages_fts USING fts5(body,content='');
    """)
    db.executemany("INSERT INTO interned VALUES(?,?)", [(4, str(host)), (5, str(project))])
    for n in range(1, 7):
        db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)", (
            n, UUID(int=n).bytes, str(host) if n != 2 else "remote",
            str(project) if n != 3 else str(home), 0 if n == 4 else None,
            "parent" if n == 5 else None, "copy" if n == 6 else None))

    def message(n, role, text, *, session=1, host_id=4, cwd=5, blocks=1, packed=False):
        data = json.dumps([{"Text": text}])
        db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?)", (
            n, session, 100000 * n, role, blocks, host_id, cwd, "" if packed else data,
            zstd.compress(data.encode()) if packed else None))
        db.execute("INSERT INTO msg_meta VALUES (?,?,?,?)", (n, session, role, blocks))
        db.execute("INSERT INTO messages_fts(rowid,body) VALUES (?,?)", (n, text))

    message(1, 1, "Start the lantern guide in blue.")
    message(2, 1, "Use green for the lantern guide instead.", packed=True)
    message(3, 2, "Should the appendix go into the field manual?")
    message(4, 3, "machine event", blocks=4)
    message(5, 1, "No. Keep it separate.", cwd=None)
    message(6, 1, "[T3 Code: the agent] lantern guide")
    message(7, 1, "lantern guide", blocks=5)
    message(8, 1, "lantern guide", cwd=99)
    message(9, 1, "lantern guide", host_id=99)
    message(10, 1, "lantern guide password")
    for n in range(2, 7):
        message(10 + n, 1, "lantern guide", session=n)
    message(17, 2, "Should we apply footnotes?")
    message(18, 1, "yes", cwd=99)
    message(19, 1, "no")
    message(20, 1, '<cross-session-message from="agent">lantern guide</cross-session-message>')
    for session in (7, 8, 9, 10, 11):
        db.execute("INSERT INTO sessions VALUES (?,?,?,?,NULL,NULL,NULL)",
                   (session, UUID(int=session).bytes, str(host), str(project)))
    message(21, 1, "You are a benchmark judge.", session=7)
    message(22, 2, "Lantern guide?", session=7)
    message(23, 1, "Lantern guide in red.", session=7)
    message(24, 1, "Lantern guide in brown.", session=8)
    message(25, 1, "Let's use the lantern guide in an evaluation.", session=9)
    message(26, 1, "Lantern guide in yellow.", session=9)
    message(27, 1, "# AGENTS.md instructions for the project", session=10)
    message(28, 1, "Lantern guide in white.", session=10)
    message(29, 1, "[T3 Code: the agent writing] Machine brief", session=11)
    message(30, 1, "Let's discuss the compass.", session=11)
    message(31, 1, "Keep the compass on the walk.", session=11)
    db.commit()

    def run(*args, ok=True):
        result = subprocess.run([sys.executable, "-I", program, *args], cwd=project,
                                env={"HOME": work}, capture_output=True, timeout=5)
        if ok:
            result.check_returncode()
            return json.loads(result.stdout)["results"]
        assert result.returncode and not result.stdout

    results = run("lantern", "guide")
    assert [r["ref"] for r in results] == ["00000001:1", "00000001:0"]
    assert results[0]["text"].startswith("Use green")
    assert run("lanterns", "guides") == results
    around = run("--context", "green")[0]
    assert around["before"]["ref"] == "00000001:0"
    assert around["after"]["role"] == "assistant"
    assert run("--thread", "00000001", "--at", "1", "--context") == [around]
    assert run("--thread", "00000001", "--at", "1") == [results[0]]
    assert run("--thread", "00000002", "--at", "0") == []
    assert run("--thread", "00000007", "--at", "2") == []
    assert run("--thread", "00000008", "--at", "0")[0]["text"].endswith("brown.")
    assert run("--thread", "00000009", "--replies", "lantern") == []
    assert len(run("compass")) == 2
    assert run("--thread", "00000001", "--at", "7") == []
    assert run("--thread", "00000001", "--at", "3") == []
    assert run("manual")[0]["following_message"]["ref"] == "00000001:4"
    assert run("--replies", "footnotes") == []
    assert run("lantern OR nonsense") == []
    assert run("nothing") == []
    run("--at", "1", ok=False)
    run("--thread", "", "guide", ok=False)
    run("--cwd", work, "guide", ok=False)
    db.execute("UPDATE projection_state SET generation=11")
    db.commit()
    run("guide", ok=False)
    db.close()
