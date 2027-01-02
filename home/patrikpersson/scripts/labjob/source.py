"""Git transport for trusted jobs. Only the selected commit is a transfer root."""

import hashlib
import os
import re
import subprocess as sp
import tempfile
from pathlib import Path

LIMIT = 256 * 1024**2
PROJECTS = ("evergreen", "papershop")
GIT = [
    "git",
    "--no-optional-locks",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
]


def git(root, *args, **kwargs):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
    )
    return sp.run(
        [*GIT, *args], cwd=root, env=env, check=True, stdout=sp.PIPE, **kwargs
    ).stdout


def inspect(root):
    root = Path(root)
    info = {
        "root": str(root),
        "exists": root.is_dir(),
        "writable": os.access(root, os.W_OK),
    }
    if info["exists"] and (root / ".git").exists():
        info.update(
            revision=git(root, "rev-parse", "HEAD").decode().strip(),
            dirty=bool(git(root, "status", "--porcelain", "--untracked-files=normal")),
            shallow=git(root, "rev-parse", "--is-shallow-repository").strip()
            == b"true",
        )
    return info


def check_revision(rev):
    if not re.fullmatch(r"[a-f0-9]{40}", rev):
        raise ValueError("Expected a complete Git commit id")


def pack(root, dst, history=False, revision="HEAD"):
    rev = (
        git(root, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
        .decode()
        .strip()
    )
    check_revision(rev)
    entries = git(
        root, "ls-tree", "-rt", "--format=%(objectmode) %(objectname)", rev
    ).splitlines()
    if any(line.startswith(b"160000 ") for line in entries):
        raise ValueError("Submodules require a prepared checkout on the owning host")
    if history:
        if git(root, "rev-parse", "--is-shallow-repository").strip() != b"false":
            raise ValueError("Cannot export history from a shallow checkout")
        # No other refs, tags, working files, reflogs or repository configuration.
        objects = (rev + "\n").encode()
    else:
        # Keep the actual commit and tree, mark the boundary shallow on import.
        tree = git(root, "rev-parse", rev + "^{tree}").strip()
        objects = (
            b"\n".join(
                sorted({rev.encode(), tree, *(line.split()[1] for line in entries)})
            )
            + b"\n"
        )
    command = [*GIT, "pack-objects", "--stdout", "--threads=1", "--quiet"]
    if history:
        command.append("--revs")
    digest = hashlib.sha256()
    with tempfile.TemporaryFile() as ids, dst.open("xb") as out:
        ids.write(objects)
        ids.seek(0)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
        with sp.Popen(command, cwd=root, env=env, stdin=ids, stdout=sp.PIPE) as proc:
            while data := proc.stdout.read(1024**2):
                if out.tell() + len(data) > LIMIT:
                    proc.kill()
                    raise ValueError("Git transfer exceeds 256 MiB")
                digest.update(data)
                out.write(data)
            if proc.wait():
                raise RuntimeError("git pack-objects failed")
    return {
        "revision": rev,
        "format": "history" if history else "snapshot",
        "size": dst.stat().st_size,
        "digest": digest.hexdigest(),
    }


def receive(stream, path, spec):
    remaining = spec["size"]
    if not 0 < remaining <= LIMIT:
        raise ValueError("Invalid source size")
    digest = hashlib.sha256()
    with path.open("xb") as out:
        while remaining:
            chunk = stream.read(min(remaining, 1024**2))
            if not chunk:
                raise EOFError("Incomplete source")
            remaining -= len(chunk)
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != spec["digest"]:
        raise ValueError("Source digest mismatch")


def checkout(work, path, spec):
    rev = spec["revision"]
    check_revision(rev)
    git(work, "init", "--quiet", "--template=", "--initial-branch=main")
    if spec["format"] == "snapshot":
        (work / ".git/shallow").write_text(rev + "\n")
    elif spec["format"] != "history":
        raise ValueError("Unknown source format")
    with path.open("rb") as src:
        git(work, "index-pack", "--stdin", stdin=src)
    git(work, "fsck", "--connectivity-only", "--no-dangling", rev)
    git(work, "checkout", "--quiet", "--detach", rev)
    if inspect(work)["revision"] != rev:
        raise ValueError("Checkout does not match the requested commit")


def project(name):
    if name not in PROJECTS:
        raise ValueError("Unmanaged project")
    return Path.home() / "Code" / name


def prepare(root, stream, spec):
    """Only explicit installs may adopt a pre-existing clean main checkout."""
    import fcntl

    if spec["format"] != "history":
        raise ValueError("Project preparation needs history")
    root.parent.mkdir(parents=True, exist_ok=True)
    with (root.parent / ("." + root.name + ".labjob.lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(dir=root.parent, prefix=".labjob-") as tmp:
            src = Path(tmp) / "source.pack"
            receive(stream, src, spec)
            staged = Path(tmp) / "checkout"
            staged.mkdir(mode=0o700)
            checkout(staged, src, spec)
            rev = spec["revision"]
            git(staged, "switch", "-q", "-c", "main")
            if root.is_symlink():
                raise ValueError("Refusing to replace a symlink")
            if not root.exists():
                staged.rename(root)
            else:
                marker = root / ".git/labjob-head"
                info = inspect(root)
                if info.get("dirty", True) or not (root / ".git").is_dir():
                    raise ValueError(
                        "Destination is dirty or not an independent repository"
                    )
                if not spec.get("adopt") and (
                    not marker.exists()
                    or marker.read_text().strip() != info["revision"]
                ):
                    raise ValueError("Destination has independent work or is unmanaged")
                if git(root, "branch", "--show-current").strip() != b"main":
                    raise ValueError("Destination is not on main")
                if info["revision"] != rev:
                    # Nothing may overwrite local commits, ignored files or edits.
                    if git(
                        root, "ls-files", "--others", "--ignored", "--exclude-standard"
                    ):
                        raise ValueError("Destination contains ignored files")
                    git(
                        root,
                        "fetch",
                        "--quiet",
                        "--no-tags",
                        "--no-write-fetch-head",
                        str(staged),
                        rev,
                    )
                    git(root, "merge-base", "--is-ancestor", info["revision"], rev)
                    if inspect(root) != info:
                        raise ValueError("Destination changed during transfer")
                    git(root, "merge", "--quiet", "--ff-only", rev)
            ready = inspect(root)
            if ready.get("dirty") or ready.get("revision") != rev:
                raise ValueError("Prepared checkout changed during verification")
            (root / ".git/labjob-head").write_text(rev + "\n")
            return ready
