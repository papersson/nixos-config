"""One private working bookmark per T3 conversation. No transcript access or automatic injection."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile


def location():
    thread = os.environ.get("T3CODE_THREAD_ID")
    if not thread:
        raise ValueError("No current T3 conversation. Keep the bookmark in the conversation.")
    key = hashlib.sha256((os.environ.get("T3CODE_HOME", "") + "\0" + thread).encode()).hexdigest()
    root = Path.home() / ".local/state/goal-bookmarks"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("A private bookmark directory is required.")
    return root / (key + ".json")


def validate(data):
    if not isinstance(data, dict) or set(data) - {"words", "reading", "reference"}:
        raise ValueError("Expected words, reading and optional reference.")
    for key in ("words", "reading", "reference"):
        value = data.get(key, "")
        if not isinstance(value, str) or len(value) > 800 or not value.isprintable():
            raise ValueError("Use one short line per field, at most 800 characters.")
    if not data.get("reading", "").strip():
        raise ValueError("Include your reading of the goal.")
    return data


def write(path, data):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(validate(data), out, ensure_ascii=False)
            out.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["set", "show", "now", "clear"])
    args = parser.parse_args()
    path = location()
    if args.action == "clear":
        path.unlink(missing_ok=True)
        return
    if args.action == "set":
        write(path, json.loads(sys.stdin.read(10000)))
    if not path.exists():
        if args.action == "show":
            print("No saved bookmark in this conversation.")
            return
        raise ValueError("Set the bookmark first.")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe bookmark file.")
    data = validate(json.loads(path.read_text(encoding="utf-8")))
    if args.action == "now":
        data["reading"] = sys.stdin.read(802).rstrip("\n")
        write(path, data)
    print("Working bookmark. Later requests and corrections take precedence. Verify against the original.")
    print(json.dumps(data, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
