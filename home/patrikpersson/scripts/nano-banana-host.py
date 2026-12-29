#!/usr/bin/env -S uv run --quiet --no-config --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pillow==12.3.0"]
# ///
"""One SSH request to the signed-in Nano Banana skill on z840. No listener."""
import base64
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path.home() / ".agents/skills/nano-banana/scripts"))
import banana
import agy_client
import artwork


def unpack(stream):
    data = stream.read(28_000_001)
    if len(data) > 28_000_000:
        raise ValueError("Request too large")
    job = json.loads(data)
    if set(job) != {"protocol", "prompt", "aspect", "refs"} or job["protocol"] != 1:
        raise ValueError("Unknown format")
    prompt, aspect, parts = job["prompt"], job["aspect"], job["refs"]
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 65536:
        raise ValueError("Invalid prompt")
    if aspect not in banana.ASPECTS or not isinstance(parts, list) or len(parts) > 14:
        raise ValueError("Invalid aspect or references")
    refs = []
    total = 0
    for part in parts:
        raw = base64.b64decode(part, validate=True)
        total += len(raw)
        if total > 20_000_000:
            raise ValueError("Reference budget exceeded")
        # No client paths, extensions, project metadata or commands cross the boundary.
        refs.append((artwork.RASTER[artwork.raster(raw).format], raw))
    return prompt, refs, aspect


def handle(args, stream):
    report = {"issues": []}
    images = []
    reply = {"protocol": 1, "host": "z840", "report": report, "images": images}
    if args == ["--check"]:
        exe = shutil.which("agy")
        env = {k: v for k, v in os.environ.items() if k not in agy_client.DROP}
        with tempfile.TemporaryDirectory(prefix="banana-check-") as work:
            ready = bool(exe and agy_client.eligible(exe, Path(work), env))
        return {**reply, "ready": ready, "sent": False}

    if args != ["--send"]:
        return {**reply, "error": "Unsupported operation"}
    try:
        prompt, refs, aspect = unpack(stream)
    except (ValueError, KeyError, TypeError, OSError, RecursionError, OverflowError):
        return {**reply, "error": "Invalid request. Nothing sent"}

    total = 0

    def save(name, raw, mime, source):
        nonlocal total
        total += len(raw)
        if total > 2 * artwork.MAX_BYTES or len(images) >= 32:
            raise ValueError("Check large outputs directly on z840")
        # The client assigns the destination and checks each original independently.
        suffix = Path(name).suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg", ".webp"):
            suffix = ".bin"
        images.append([suffix, artwork.digest(raw), base64.b64encode(raw).decode("ascii")])

    try:
        agy_client.generate(prompt, refs, aspect, report, save)
    except (ValueError, OSError, RuntimeError, TypeError, KeyError) as exc:
        # Keep any returned originals, but never relay arbitrary CLI text or paths.
        if not report.get("clientAttempts"):
            reply["error"] = "Could not start Antigravity on z840. Check subscription access"
        else:
            reply["error"] = f"Antigravity stopped on z840 ({type(exc).__name__}). Check its history before retrying"
    return reply


def main():
    os.umask(0o077)
    if socket.gethostname().split(".")[0] != "z840":
        raise SystemExit("Expected z840")
    scratch = "/tank/work/tmp"
    pool = subprocess.check_output(["findmnt", "-T", scratch, "-no", "SOURCE"], text=True, timeout=5)
    if pool.strip() != "tank/work":
        raise SystemExit("No work storage")
    os.environ["TMPDIR"] = tempfile.tempdir = scratch
    json.dump(handle(sys.argv[1:], sys.stdin.buffer), sys.stdout, separators=(",", ":"))


if __name__ == "__main__":
    main()
