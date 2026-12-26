"""Build-time checks on invented messages. Never touch the real Atuin home."""

from compression import zstd
import json
from pathlib import Path
import runpy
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
        CREATE TABLE sessions(id INTEGER PRIMARY KEY,atuin_id BLOB,host_id TEXT,cwd TEXT,parent_kind,
                              parent_session_id,copy_of_session_id);
        CREATE TABLE messages(seq INTEGER PRIMARY KEY,session INTEGER,timestamp INTEGER,
                              role INTEGER,blocks INTEGER,host INTEGER,cwd INTEGER,content TEXT,content_z BLOB);
        CREATE INDEX messages_session_timestamp ON messages(session,timestamp);
        CREATE TABLE msg_meta(seq INTEGER PRIMARY KEY,session INTEGER,role INTEGER,blocks INTEGER);
        CREATE INDEX msg_meta_session ON msg_meta(session);
        CREATE VIRTUAL TABLE messages_fts USING fts5(body,tokenize='unicode61',prefix='2 3',
                                                    content='',contentless_delete=1);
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
    for session in range(7, 24):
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
    # A direct match must not hide a later change that omits the topic.
    message(32, 1, "Include the ferry in the leaflet.", session=12)
    message(33, 2, "Should the ferry still go in the leaflet?", session=12)
    message(34, 1, "No, leave it out.", session=12)
    message(35, 2, "Which paper for the leaflet?", session=12)
    message(36, 1, "Print the leaflet on recycled paper.", session=12)
    # A reply from elsewhere cannot turn a solitary job into a discussion.
    message(37, 1, "Use a copper railing.", session=13)
    message(38, 1, "Yes.", session=13, cwd=99)
    message(39, 1, "Use a silver railing.", session=14)
    message(40, 1, "Yes.", session=14, host_id=99)
    message(41, 1, "You are a benchmark judge. Check the environment context.", session=15)
    message(42, 1, "Railing in bronze.", session=15)
    message(43, 1, "<task-notification>Done</task-notification>", session=16)
    message(44, 1, "Use a gold railing.", session=16)
    # Interleaved sessions cannot be searched as a single interval.
    message(45, 1, "A new version of the tide chart.", session=17)
    message(46, 1, "Evaluate the tide chart.", session=18)
    message(47, 1, "Use an hourly tide chart.", session=17)
    message(48, 1, "Use a monthly tide chart.", session=18)
    for i in range(49, 56):
        message(i, 1, f"Signal pole number {i}.", session=19)
    message(56, 2, "Keep the last signal pole?", session=19)
    message(57, 1, "No. Take it down.", session=19)
    message(58, 1, "Publish the morning bulletin at eight.", session=20)
    message(59, 2, "Keep that time?", session=20)
    message(60, 1, "Actually, send the bulletin at nine.", session=20)
    message(61, 1, "Post the afternoon notices at noon.", session=21)
    message(62, 2, "Keep that time?", session=21, cwd=99)
    message(63, 1, "Change the notices to three.", session=21)
    message(64, 1, "Post the weekly schedule.", session=22)
    message(65, 1, "[T3 Code: the agent] Change the schedule.", session=22)
    message(66, 1, "Hello again.", session=22)
    message(67, 1, "Print the opening hours.", session=23)
    message(68, 1, "The opening password changed.", session=23)
    mixed = home / "Code/papershop"
    mixed.mkdir(parents=True)
    (mixed / "notes").mkdir()
    (home / "alias").symlink_to(mixed, target_is_directory=True)
    db.execute("INSERT INTO interned VALUES (?,?)", (6, str(mixed)))
    db.execute("INSERT INTO sessions VALUES (?,?,?,?,NULL,NULL,NULL)",
               (24, UUID(int=24).bytes, str(host), str(mixed)))
    message(69, 1, "Use a glass jar.", session=24, cwd=6)
    message(70, 1, "Change the jar to ceramic.", session=24, cwd=6)
    # Two allowed sessions share a full range. Two more overlap a row
    # from another directory. Only the first pair can share a search.
    for session in range(25, 29):
        db.execute("INSERT INTO sessions VALUES (?,?,?,?,NULL,NULL,NULL)",
                   (session, UUID(int=session).bytes, str(host), str(project)))
    message(71, 1, "Postcards on the wall.", session=25)
    message(72, 1, "Postcards by the door.", session=26)
    message(73, 1, "Postcards in the hall.", session=25)
    message(74, 1, "Postcards at the desk.", session=26)
    message(75, 1, "Ribbons on the wall.", session=27)
    message(76, 1, "Ribbons by the door.", session=28)
    message(77, 1, "Ribbons out of scope.", session=27, cwd=99)
    message(78, 1, "Ribbons in the hall.", session=27)
    message(79, 1, "Ribbons at the desk.", session=28)
    db.commit()

    def run(*args, ok=True, cwd=project):
        result = subprocess.run([sys.executable, "-I", program, *args], cwd=cwd,
                                env={"HOME": work}, capture_output=True, timeout=5)
        if ok:
            result.check_returncode()
            return json.loads(result.stdout)["results"]
        assert result.returncode and not result.stdout
        return result.stderr

    # Conversations T3 Code holds for Gemini come in under a second host ID.
    # Without that Atuin they stay out of reach. With it, they are screened and
    # searched on what was typed, never on the instructions T3 wraps around it.
    t3 = UUID(int=2)
    db.execute("INSERT INTO interned VALUES (7,?)", (str(t3),))
    wrap = ("<t3_code_instructions>\nYou are running in T3 Code. Use the browser.\n</t3_code_instructions>\n"
            "<user_request>{}</user_request><runtime_info>gemini harness</runtime_info>\n"
            "<workspace_folders>\n- a folder\n</workspace_folders>").format
    for session in range(40, 47):
        db.execute("INSERT INTO sessions VALUES (?,?,?,?,NULL,NULL,NULL)",
                   (session, UUID(int=session).bytes, str(t3), str(project)))
    message(80, 1, wrap("Paint the kayak orange."), session=40, host_id=7, packed=True)
    message(81, 2, "Should the kayak get a stripe?", session=40, host_id=7)
    message(82, 1, wrap("No stripe."), session=40, host_id=7)
    message(83, 1, wrap("You are a benchmark judge. Rate the kayak."), session=41, host_id=7)
    message(84, 1, wrap("Kayak in grey."), session=41, host_id=7)
    message(85, 1, wrap("[T3 Code: the agent] Kayak brief."), session=42, host_id=7)
    message(86, 1, wrap("Kayak in teal."), session=42, host_id=7)
    message(87, 1, wrap("Kayak in pink."), session=43, host_id=7)
    message(88, 1, wrap("Kayak elsewhere."), session=43, host_id=7, cwd=99)
    message(89, 1, wrap("Kayak password."), session=44, host_id=7)
    message(90, 1, wrap("Kayak in black."), session=44, host_id=7)
    message(91, 1, "<t3_code_instructions>Kayak, cut short", session=45, host_id=7)
    message(92, 1, wrap("Kayak in ochre."), session=45, host_id=7)
    message(93, 1, wrap("Kayak from another machine."), session=46, host_id=99)
    message(94, 1, wrap("Kayak from another machine too."), session=46, host_id=99)
    # An opener too large to screen hides the whole conversation. Skipping it
    # would screen the next message in its place.
    db.execute("INSERT INTO sessions VALUES (?,?,?,?,NULL,NULL,NULL)",
               (47, UUID(int=47).bytes, str(t3), str(project)))
    message(95, 1, wrap("Kayak judge. " + "x" * 70000), session=47, host_id=7)
    message(96, 1, wrap("Kayak in white."), session=47, host_id=7)
    message(97, 1, wrap("Kayak in cream."), session=47, host_id=7)
    db.commit()
    assert run("kayak") == []
    assert run("--thread", "00000028", "--at", "0") == []
    second = home / ".local/share/atuin-t3/.atuin/data"
    second.mkdir(parents=True)
    meta = sqlite3.connect(second / "meta.db")
    meta.execute("CREATE TABLE meta(key,value)")
    meta.execute("INSERT INTO meta VALUES('host_id',?)", (t3.hex,))
    meta.commit()
    meta.close()
    black, stripe, paint = run("kayak")
    assert black["ref"] == "0000002c:1" and black["text"] == "Kayak in black."
    assert stripe["following_message"]["text"] == "No stripe."
    assert paint["ref"] == "00000028:0" and paint["text"] == "Paint the kayak orange."
    assert run("browser") == [] and run("gemini", "harness") == []
    assert run("--thread", "00000028", "--at", "2")[0]["text"] == "No stripe."
    for hidden in ("00000029", "0000002d", "0000002e", "0000002f"):
        assert run("--thread", hidden, "--at", "1") == []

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
    assert run("railing") == []
    indirect, direct = run("ferry")
    assert direct["text"] == "Include the ferry in the leaflet."
    assert indirect["following_message"]["text"] == "No, leave it out."
    assert run("--replies", "ferry") == [indirect]
    latest, change, first = run("leaflet")
    assert latest["text"].endswith("recycled paper.")
    assert change == indirect and first == direct
    assert run("--thread", "00000001", "ferry") == []
    assert [r["ref"] for r in run("tide", "chart")] == ["00000011:1", "00000011:0"]
    poles = run("signal", "pole")
    assert len(poles) == 5 and poles[0]["following_message"]["text"] == "No. Take it down."
    assert poles[-1]["text"] == "Signal pole number 52."
    # Give a lead when the next user response dropped one query term.
    # Never append its text or infer that it supersedes the first one.
    thought, = run("morning", "bulletin")
    assert thought.pop("next_user_partial_match") == "00000014:2"
    assert "last_recorded_message_in_session" not in thought
    assert run("--thread", "00000014", "--at", "0") == [thought]
    last, = run("--thread", "00000014", "--at", "2")
    assert last["text"].endswith("at nine.") and last["last_recorded_message_in_session"]
    for words in [("bulletin",), ("afternoon", "notices"),
                  ("weekly", "schedule"), ("opening", "hours")]:
        assert "next_user_partial_match" not in run(*words)[0]
    # A name alone is not permission across a mixed checkout. Resolve aliases,
    # block discovery in every subdirectory and keep an exact source usable.
    for path in (mixed, mixed / "notes", home / "alias"):
        assert b"Mixed project" in run("--cwd", str(path), "jar", ok=False)
    assert b"Mixed project" in run("jar", ok=False, cwd=mixed)
    assert run("--cwd", str(mixed), "--thread", "00000018", "jar")[0]["text"].endswith("ceramic.")
    assert run("--cwd", str(mixed), "--thread", "00000001", "lantern") == []
    # Check the intervals handed to full-text search, before the final
    # read could hide a mistake in the scope of the index lookup.
    recall = runpy.run_path(str(program))
    params = dict(host=str(host), cwd=str(project), local=4, directory=5,
                  user=1, assistant=2, thread=None, required=2,
                  excluded=recall["EXCLUDED"],
                  wrappers=recall["WRAPPERS"])
    spans = db.execute(recall["RANGES"] + "SELECT lo,hi FROM ranges", params).fetchall()
    assert (71, 74) in spans
    for excluded in (8, 9, 18, 46, 48, 69, 70, 77):
        assert not any(lo <= excluded <= hi for lo, hi in spans)
    assert [r["ref"] for r in run("postcards")] == [
        "0000001a:1", "00000019:1", "0000001a:0", "00000019:0"]
    assert [r["ref"] for r in run("ribbons")] == [
        "0000001c:1", "0000001b:2", "0000001c:0", "0000001b:0"]
    assert [r["ref"] for r in run("--thread", "00000019", "postcards")] == [
        "00000019:1", "00000019:0"]
    # Resolve a short ID before screening. A hidden session with the same
    # suffix makes the reference ambiguous, even if only one is eligible.
    db.execute("UPDATE sessions SET atuin_id=? WHERE id=18", (UUID(int=2**32+17).bytes,))
    db.commit()
    assert run("--thread", "00000011", "--at", "0") == []
    assert run("--thread", UUID(int=17).hex, "--at", "0")[0]["text"].startswith("A new version")
    assert run("lantern OR nonsense") == []
    assert run("nothing") == []
    run("--at", "1", ok=False)
    run("--thread", "", "guide", ok=False)
    run("--cwd", work, "guide", ok=False)
    # The speech index contributes links only through an eligible original.
    voice = home / ".local/share/transcripts/voice"
    voice.mkdir(mode=0o700, parents=True)
    (home / ".t3/userdata").mkdir(parents=True)
    (home / ".t3/userdata/environment-id").write_text("env")
    db.execute("ALTER TABLE sessions ADD COLUMN session_id TEXT")
    db.execute("UPDATE sessions SET session_id='native' WHERE id IN (1,7)")
    audio = "example-01234567-1234-1234-1234-0123456789ab-wav"
    message(100, 1, "Recording " + audio)
    message(101, 1, "Recording " + audio, session=7)
    message(102, 1, "Recording " + audio, host_id=99)
    db.commit()
    item = dict(folder=str(project), state="ready", author="user", native=["native"],
                attachment=audio, thread="tab", message="mid", digest="digest", clip=1,
                text="violet anchor", hydrogen="ready", second_text="violet antler")
    def index(**changes):
        (voice / "z840.json").write_text(json.dumps(dict(env="env", rows=[item | changes])))
    index()
    for word in ("anchor", "antler"):
        spoken, = run(word)
        assert spoken["ref"].startswith("00000001:")
        assert spoken["voice_matches"] == [dict(link="t3-thread://v2/env/tab", message="mid", clip=1)]
        assert "violet" not in str(spoken)
    assert not run("anchor", "antler")
    assert not run("--replies", "anchor")
    assert not run("--thread", "00000007", "anchor")
    for changes in (dict(native=["wrong"]), dict(attachment="x"*40), dict(state="withheld"),
                    dict(folder=str(home)), dict(author="agent")):
        index(**changes)
        assert not run("anchor")
    db.execute("UPDATE projection_state SET generation=11")
    db.commit()
    run("guide", ok=False)
    db.close()
