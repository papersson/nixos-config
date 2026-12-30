"""Run one trusted job in a private checkout. This is not a security sandbox."""
import json
import os
from pathlib import Path, PurePosixPath
import socket
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc).isoformat()


def portable_argv(argv, tmp):
    """Translate only leading env assignments copied from the server."""
    if Path(argv[0]).name != "env":
        return argv
    words = argv.copy()
    for i, word in enumerate(words[1:], 1):
        name, sep, value = word.partition("=")
        if not sep or name.startswith("-"):
            break
        if name in ("TMPDIR", "CLAUDE_CODE_TMPDIR") and value == "/tank/work/tmp":
            words[i] = f"{name}={tmp}"
    return words


def unpack(archive, work):
    """Only materialize Git tree entries. Create links last to avoid traversal."""
    links = []
    with tarfile.open(archive, "r:") as source:
        for entry in source:
            path = PurePosixPath(entry.name)
            if (path.is_absolute() or ".." in path.parts
                    or any(p.lower() == ".git" for p in path.parts)):
                raise ValueError(f"unsafe archive path: {entry.name!r}")
            if entry.issym():
                links.append(entry)
            elif entry.isdir() or entry.isreg():
                source.extract(entry, work, filter="data")
            else:
                raise ValueError(f"unsupported archive entry: {entry.name!r}")
        for entry in links:
            # tarfile.extract can replace a file with a symlink. Git trees
            # never need that, so reject duplicates and create directly.
            tarfile.data_filter(entry, work)
            (work / entry.name).symlink_to(entry.linkname)


def execute(job, result, log):
    spec = json.loads((job / "job.json").read_text(encoding="utf-8"))
    revision = spec["revision"]
    if not isinstance(revision, str) or not revision:
        raise ValueError("expected nonempty revision")
    result["revision"] = revision
    argv = spec["argv"]
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError("expected argv as a nonempty string list")

    work = job / "work"
    work.mkdir(mode=0o700)
    unpack(job / "source.tar", work)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["PWD"] = str(work)
    # Ignore machine-specific commit hooks, signing, aliases, and filters
    # while building the baseline and patch. The job still has its user config.
    git_env = dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def git(*args, output=log):
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args], cwd=work,
            stdin=subprocess.DEVNULL, stdout=output, stderr=log, env=git_env, check=True,
        )

    git("init", "--quiet", "--template=")
    git("add", "--force", "--all")
    git("-c", "user.name=Job worker", "-c", "user.email=worker@localhost",
        "commit", "--quiet", "--allow-empty", "-m", "Source snapshot")
    baseline = git("rev-parse", "HEAD", output=subprocess.PIPE).stdout.decode().strip()

    # Keep temporary files outside the checkout and its returned patch.
    host = result["hostname"].split(".")[0]
    base = Path("/tank/work/tmp") if host == "z840" else job
    with tempfile.TemporaryDirectory(prefix="labjob-", dir=base) as tmp:
        env.update(TMPDIR=tmp, CLAUDE_CODE_TMPDIR=tmp)
        if host == "t14":
            argv = portable_argv(argv, tmp)
        proc = subprocess.run(argv, cwd=work, stdin=subprocess.DEVNULL,
                              stdout=log, stderr=subprocess.STDOUT, env=env)
    code = proc.returncode
    result["exit_code"] = code if code >= 0 else 128 - code
    if code:
        result["errors"].append(f"command exited with status {code}")
    # Compare against the original baseline even if the agent made commits.
    git("add", "--all")
    with (job / "changes.patch").open("xb") as patch:
        git("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv",
            baseline, "--", output=patch)


def main(job):
    os.umask(0o077)
    if not job.is_absolute() or job.is_symlink() or job.stat().st_uid != os.getuid():
        raise ValueError("expected an absolute job directory owned by this user")
    result = dict(exit_code=125, revision=None, hostname=socket.gethostname(),
                  started_at=now(), errors=[])
    # An exclusive output file prevents two launches of the same job.
    with (job / "output.log").open("xb") as log:
        try:
            execute(job, result, log)
        except Exception as exc:
            result["exit_code"] = 125
            message = f"{type(exc).__name__}: {exc}"
            result["errors"].append(message)
            log.write((message + "\n").encode("utf-8", "replace"))

    result["finished_at"] = now()
    temp = job / "result.json.tmp"
    with temp.open("x", encoding="utf-8") as out:
        json.dump(result, out)
        out.write("\n")
    temp.replace(job / "result.json")
    return result["exit_code"]


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
