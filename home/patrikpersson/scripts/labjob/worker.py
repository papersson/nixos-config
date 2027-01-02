"""Run one trusted job in a private checkout. This is not a security sandbox."""

import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
from datetime import UTC, datetime

import source


def now():
    return datetime.now(UTC).isoformat()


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
            if (
                path.is_absolute()
                or ".." in path.parts
                or any(p.lower() == ".git" for p in path.parts)
            ):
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


def offline_check(argv):
    """Recognize the direct offline CLI, never guess inside scripts."""
    args = list(argv)
    if Path(args[0]).name == "env":
        args.pop(0)
        while args and "=" in args[0]:
            args.pop(0)
    if not args or Path(args[0]).name != "nix" or "develop" not in args:
        return None
    stop = next(
        (i for i, w in enumerate(args) if w in ("-c", "--command", "--")), len(args)
    )
    opts = args[1:stop]
    if "--offline" not in opts or "develop" not in opts:
        return None
    return [
        args[0],
        "print-dev-env",
        *(w for w in opts if w != "develop"),
        "--no-write-lock-file",
        "--option",
        "builders",
        "",
        "--max-jobs",
        "0",
        "--no-substitute",
    ]


def execute(job, result, log):
    spec = json.loads((job / "job.json").read_text(encoding="utf-8"))
    revision = spec["revision"]
    if not isinstance(revision, str) or not revision:
        raise ValueError("expected nonempty revision")
    result["revision"] = revision
    argv = spec["argv"]
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(a, str) for a in argv)
    ):
        raise ValueError("expected argv as a nonempty string list")

    work = job / "work"
    work.mkdir(mode=0o700)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["PWD"] = str(work)
    # Ignore machine-specific commit hooks, signing, aliases, and filters
    # while building the baseline and patch. The job still has its user config.
    git_env = dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def git(*args, output=log):
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=work,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=log,
            env=git_env,
            check=True,
        )

    if spec.get("format", "tar") == "tar":
        # Old clients and in-flight jobs keep their archive protocol.
        unpack(job / "source.tar", work)
        git("init", "--quiet", "--template=")
        git("add", "--force", "--all")
        git(
            "-c",
            "user.name=Job worker",
            "-c",
            "user.email=worker@localhost",
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            "Source snapshot",
        )
    else:
        source.checkout(work, job / "source.tar", spec)
    baseline = git("rev-parse", "HEAD", output=subprocess.PIPE).stdout.decode().strip()
    result["checkout"] = baseline
    result["source_format"] = spec.get("format", "tar")
    result["tree"] = (
        git("rev-parse", "HEAD^{tree}", output=subprocess.PIPE).stdout.decode().strip()
    )

    # Keep temporary files outside the checkout and its returned patch.
    host = result["hostname"].split(".")[0]
    base = Path("/tank/work/tmp") if host == "z840" else job
    with tempfile.TemporaryDirectory(prefix="labjob-", dir=base) as tmp:
        env.update(TMPDIR=tmp, CLAUDE_CODE_TMPDIR=tmp)
        if host == "t14":
            argv = portable_argv(argv, tmp)
        check = offline_check(argv)
        if check and not spec.get("allow_build"):
            log.write(
                b"Checking the offline development shell without starting builds.\n"
            )
            log.flush()
            probe = subprocess.run(
                check,
                cwd=work,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log,
                timeout=60,
                check=False,
            )
            if probe.returncode:
                result["preflight_failed"] = True
                result["errors"].append(
                    "Offline shell unavailable. Warm the locked shell with fetching allowed or explicitly request --allow-build."
                )
                result["exit_code"] = 125
                return
        result["command_started"] = now()
        (job / "running").touch()
        proc = subprocess.run(
            argv,
            cwd=work,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
            env=env,
        )
    code = proc.returncode
    result["exit_code"] = code if code >= 0 else 128 - code
    if code:
        result["errors"].append(f"command exited with status {code}")
    # Compare against the original baseline even if the agent made commits.
    git("add", "--all")
    with (job / "changes.patch").open("xb") as patch:
        git(
            "diff",
            "--cached",
            "--binary",
            "--no-ext-diff",
            "--no-textconv",
            baseline,
            "--",
            output=patch,
        )


def main(job):
    os.umask(0o077)
    if not job.is_absolute() or job.is_symlink() or job.stat().st_uid != os.getuid():
        raise ValueError("expected an absolute job directory owned by this user")
    result = {
        "exit_code": 125,
        "revision": None,
        "hostname": socket.gethostname(),
        "started_at": now(),
        "errors": [],
    }
    # An exclusive output file prevents two launches of the same job.
    with (job / "output.log").open("xb") as log:
        try:
            execute(job, result, log)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
            subprocess.SubprocessError,
            tarfile.TarError,
        ) as exc:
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
