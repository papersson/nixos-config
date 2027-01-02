#!/usr/bin/env python3
"""labjob capacity | route | context | t3 | prepare [--adopt]
labjob submit [--history] [--rev COMMIT] [--primary] [--repeat] [--allow-build] -- COMMAND ...
labjob queue | status ID | log ID | patch ID
Run labjob help for details."""

import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source

os.umask(0o077)
HOME = Path.home()
BASE = HOME / ".local/share/labjob"
JOBS = HOME / ".local/state/labjob"
NODE = socket.gethostname().split(".")[0]
T14 = [
    "ssh",
    "-T",
    "-oBatchMode=yes",
    "-oConnectTimeout=5",
    "-oServerAliveInterval=10",
    "-oServerAliveCountMax=2",
    "-oStrictHostKeyChecking=yes",
    "-oIdentitiesOnly=yes",
    "-i",
    str(HOME / ".ssh/id_ed25519"),
    "-oUserKnownHostsFile=" + str(BASE / "hosts"),
    "t14",
]
HERE = Path(__file__).resolve().parent
SERVER = [
    "ssh",
    "-T",
    "-oBatchMode=yes",
    "-oStrictHostKeyChecking=yes",
    "-oForwardAgent=no",
    "-oConnectTimeout=6",
    "-oServerAliveInterval=10",
    "-oServerAliveCountMax=2",
    "server" if NODE == "t14" else "z840",
    "exec ~/.local/bin/labjob serve",
]


def write(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value) + "\n")
    tmp.replace(path)


def read(path):
    return json.loads(path.read_text())


def probe():
    primary = NODE == "z840"

    def psi(path):
        return float(Path(path).read_text().split()[1].split("=")[1])

    cpu = psi("/proc/pressure/cpu")
    if primary:
        group = Path(
            "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/app-t3code.slice/app-t3code-agents.slice/cpu.pressure"
        )
        if group.exists():
            cpu = max(cpu, psi(group))
    mem = (
        int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0])
        // 1048576
    )
    ac = primary or Path("/sys/class/power_supply/AC/online").read_text().strip() == "1"
    return {
        "cpu_wait_pct": cpu,
        "memory_wait_pct": psi("/proc/pressure/memory"),
        "free_gib": mem,
        "ac": ac,
        "disk_gib": shutil.disk_usage(HOME).free // 2**30,
    }


def unavailable(p, node, count):
    if not p:
        return "worker unreachable"
    if not p["ac"]:
        return "on battery"
    if count >= (4 if node == "z840" else 1):
        return "all worker slots occupied"
    if p["cpu_wait_pct"] >= 15:
        return "CPU pressure"
    if p["memory_wait_pct"] >= 1 or p["free_gib"] < (16 if node == "z840" else 8):
        return "memory pressure"
    if p["disk_gib"] < 10:
        return "low disk space"
    return None


def available(p, node, count):
    return unavailable(p, node, count) is None


def choose(stats, counts, primary):
    # Reserve the laptop's single slot for portable work. A burst can still
    # fill the server's four slots. An explicit host constraint always wins.
    for n in ["z840"] if primary else ["t14", "z840"]:
        if available(stats[n], n, counts[n]):
            return n


def send_data(cmd, meta, source=None):
    with sp.Popen(cmd, stdin=sp.PIPE, stdout=sp.PIPE) as proc:
        with proc.stdin:
            proc.stdin.write(json.dumps(meta).encode() + b"\n")
            if source:
                with source.open("rb") as f:
                    shutil.copyfileobj(f, proc.stdin)
        out = proc.stdout.read()
        if proc.wait():
            raise RuntimeError("remote job operation failed")
        return out


def receive(j, spec):
    j.mkdir(mode=0o700)
    source.receive(sys.stdin.buffer, j / "source.tar", spec)
    write(j / "job.json", spec)


def start(j):
    opts = (
        ["--slice=app-t3code-agents.slice"]
        if NODE == "z840"
        else ["-p", "MemoryMax=16G", "-p", "CPUQuota=800%"]
    )
    sp.run(
        [
            "systemd-run",
            "--user",
            "--quiet",
            "--collect",
            "--unit=labjob-" + j.name,
            "--setenv=PATH=" + os.environ["PATH"],
            "-p",
            "UMask=0077",
            *opts,
            sys.executable,
            "-IB",
            str(HERE / "worker.py"),
            str(j),
        ],
        check=True,
    )


def result(j):
    if (j / "result.json").exists():
        return read(j / "result.json")
    if time.time() - j.stat().st_mtime > 60:
        r = sp.run(
            [
                "systemctl",
                "--user",
                "show",
                "labjob-" + j.name,
                "-p",
                "ActiveState",
                "--value",
            ],
            capture_output=True,
            check=True,
        )
        if (
            r.stdout.strip() in (b"inactive", b"failed")
            and not (j / "result.json").exists()
        ):
            return {
                "exit_code": 125,
                "errors": [
                    "worker stopped or failed to start; inspect journal before resubmitting"
                ],
            }
    return None


def endpoint():
    req = json.loads(sys.stdin.buffer.readline(1048576))
    op = req["op"]
    if op == "probe":
        return probe()
    if op == "project":
        return source.inspect(source.project(req["name"]))
    if op == "prepare":
        return source.prepare(
            source.project(req["name"]), sys.stdin.buffer, req["spec"]
        )
    if not re.fullmatch("[a-f0-9]{16}", req["id"]):
        raise ValueError("invalid id")
    j = JOBS / req["id"]
    if op == "start":
        receive(j, req["spec"])
        start(j)
        return True
    if op == "progress":
        return progress(j)
    if op == "result":
        return (
            (result(j) or {})
            if j.is_dir()
            else {"exit_code": 125, "errors": ["job missing on T14"]}
        )
    if op in ("log", "patch"):
        stream(j, op)
        return None
    raise ValueError("unsupported request")


def stream(j, op):
    p = j / ("output.log" if op == "log" else "changes.patch")
    with p.open("rb") as src:
        shutil.copyfileobj(src, sys.stdout.buffer)


def stats():
    try:
        other = json.loads(send_data(T14, {"op": "probe"}))
    except (OSError, ValueError, RuntimeError, sp.CalledProcessError) as e:
        print("T14 unavailable:", e, file=sys.stderr)
        other = None
    return {"z840": probe(), "t14": other}


def tick():
    with (JOBS / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        dispatch()


def dispatch():
    counts = {"z840": 0, "t14": 0}
    queue = []
    for p in JOBS.glob("*/state.json"):
        state = read(p)
        if state["phase"] == "queued":
            queue.append(p)
            continue
        if state["phase"] != "running":
            continue
        j = p.parent
        node = state["node"]
        try:
            done = (
                result(j)
                if node == "z840"
                else json.loads(send_data(T14, {"op": "result", "id": j.name}))
            )
        except (OSError, ValueError, RuntimeError, sp.CalledProcessError) as e:
            print(e, file=sys.stderr)
            done = None
        if not done:
            counts[node] += 1
        elif (
            node == "t14"
            and done.get("preflight_failed")
            and not done.get("command_started")
            and done.get("revision") == state["revision"]
        ):
            # Worker positively confirmed no command ran. An ambiguous disconnect
            # never takes this branch. Retain the laptop log and original queue age.
            state.update(phase="queued", primary_only=True, preflight=done)
            state.pop("node")
            state.pop("dispatched_at", None)
            write(p, state)
            queue.append(p)
        else:
            if node == "t14" and done.get("finished_at"):
                try:
                    for op, name in [("log", "output.log"), ("patch", "changes.patch")]:
                        if op == "patch" and done.get("exit_code") == 125:
                            continue
                        temp = j / (name + ".part")
                        with temp.open("wb") as f:
                            sp.run(
                                T14,
                                input=json.dumps({"op": op, "id": j.name}).encode()
                                + b"\n",
                                stdout=f,
                                check=True,
                            )
                        temp.replace(j / name)
                except (OSError, sp.CalledProcessError) as exc:
                    logging.getLogger(__name__).warning(
                        "Retrying artifact collection for %s on next tick: %s",
                        j.name,
                        exc,
                    )
                    counts[node] += 1
                    continue
            state.update(phase="finished", result=done)
            write(p, state)
    if not queue:
        return
    info = stats()
    for p in sorted(queue, key=order):
        j = p.parent
        spec = read(j / "job.json")
        state = read(p)
        node = choose(info, counts, spec["primary"] or state.get("primary_only"))
        if not node:
            eligible = (
                ["z840"]
                if spec["primary"] or state.get("primary_only")
                else ["t14", "z840"]
            )
            why = {n: unavailable(info[n], n, counts[n]) for n in eligible}
            if why != state.get("waiting_for"):
                state["waiting_for"] = why
                write(p, state)
            continue
        state.pop("waiting_for", None)
        counts[node] += 1
        state.update(
            phase="running",
            node=node,
            revision=spec["revision"],
            dispatched_at=time.time(),
        )
        write(p, state)
        # Never blindly retry after an ambiguous disconnect.
        if node == "z840":
            start(j)
        else:
            send_data(
                T14, {"op": "start", "id": j.name, "spec": spec}, j / "source.tar"
            )


def order(p):
    return read(p).get("submitted_at", p.stat().st_mtime), p.parent.name


def progress(j):
    log = j / "output.log"
    return {
        "stage": "command" if (j / "running").is_file() else "setup",
        "log_bytes": log.stat().st_size if log.exists() else 0,
    }


def active():
    items = []
    for p in JOBS.glob("*/state.json"):
        state = read(p)
        if state["phase"] in ("queued", "running"):
            state["id"] = p.parent.name
            state.setdefault("submitted_at", (p.parent / "job.json").stat().st_mtime)
            items.append(state)
    return sorted(items, key=lambda i: (i["submitted_at"], i["id"]))


def report(items):
    pos = 0
    now = time.time()
    for item in items:
        item["age_seconds"] = round(now - item["submitted_at"], 1)
        if item["phase"] == "queued":
            pos += 1
            item["queue_position"] = pos
            item["eligible"] = (
                "z840"
                if item.get("primary_only")
                or read(JOBS / item["id"] / "job.json")["primary"]
                else "either"
            )
        else:
            try:
                item.update(
                    progress(JOBS / item["id"])
                    if item["node"] == "z840"
                    else json.loads(
                        send_data(T14, {"op": "progress", "id": item["id"]})
                    )
                )
            except (OSError, ValueError, RuntimeError, sp.CalledProcessError) as e:
                item["progress_error"] = str(e)
    return items


def enqueue(req):
    # Read and authenticate the complete input before publishing a job. Dispatch
    # and concurrent submitters share this lock. Completed jobs are never reused.
    with tempfile.TemporaryDirectory(dir=JOBS, prefix=".incoming-") as d:
        j = Path(d) / uuid.uuid4().hex[:16]
        receive(j, req)
        with (JOBS / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not req.get("repeat"):
                for item in active():
                    prev = read(JOBS / item["id"] / "job.json")
                    if same_request(prev, req):
                        return item["id"]
            write(
                j / "state.json",
                {
                    "phase": "queued",
                    "revision": req["revision"],
                    "submitted_at": time.time(),
                },
            )
            j.rename(JOBS / j.name)
            return j.name


def same_request(a, b):
    # Git packs can have different encodings for the same object set.
    keys = ["revision", "format", "argv", "primary", "allow_build"]
    if a.get("format", "tar") == "tar":
        keys.append("digest")
    return not a.get("repeat") and all(a.get(k) == b.get(k) for k in keys)


def context(req):
    info = stats()
    items = active()
    for node, p in info.items():
        if p:
            p["active_jobs"] = sum(i.get("node") == node for i in items)
            p["reason"] = unavailable(p, node, p["active_jobs"])
            p["available"] = p["reason"] is None
    name = req.get("name")
    if name in source.PROJECTS:
        info["z840"]["checkout"] = source.inspect(source.project(name))
        if info["t14"]:
            try:
                info["t14"]["checkout"] = json.loads(
                    send_data(T14, {"op": "project", "name": name})
                )
            except (RuntimeError, ValueError, OSError, sp.CalledProcessError) as exc:
                info["t14"]["checkout_error"] = str(exc)
    return info


def serve():
    req = json.loads(sys.stdin.buffer.readline(1048576))
    op = req["op"]
    if op == "context":
        print(json.dumps(context(req)))
        return
    if op == "queue":
        print(json.dumps(report(active())))
        return
    if op in ("capacity", "route"):
        info = context({})
        counts = {n: (p["active_jobs"] if p else 0) for n, p in info.items()}
        print(
            json.dumps(info)
            if op == "capacity"
            else choose(info, counts, False) or "queue"
        )
        return
    if op == "submit":
        print(enqueue(req), flush=True)
        sp.run(
            ["systemctl", "--user", "start", "--no-block", "labjob-dispatch.service"],
            check=True,
        )
        return
    if not re.fullmatch("[a-f0-9]{16}", req["id"]):
        raise ValueError("invalid job id")
    j = JOBS / req["id"]
    state = read(j / "state.json")
    if op == "status":
        if state["phase"] in ("running", "queued"):
            state = next(
                (x for x in report(active()) if x["id"] == j.name),
                read(j / "state.json"),
            )
        print(json.dumps(state))
        return
    if op not in ("log", "patch") or "node" not in state:
        raise ValueError("job has not started")
    if (
        state["node"] == "z840"
        or (j / ("output.log" if op == "log" else "changes.patch")).is_file()
    ):
        stream(j, op)
    else:
        sp.run(T14, input=json.dumps(req).encode() + b"\n", check=True)


def server(req, src=None):
    cmd = (
        [sys.executable, "-IB", str(HERE / "labjob.py"), "serve"]
        if NODE == "z840"
        else SERVER
    )
    if src is not None:
        return send_data(cmd, req, src)
    return sp.check_output(cmd, input=json.dumps(req).encode() + b"\n")


def repository():
    return Path(
        sp.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip()
    ).resolve()


def prepare(adopt=False):
    root = repository()
    if (
        NODE != "z840"
        or root != source.project(root.name)
        or source.git(root, "branch", "--show-current").strip() != b"main"
    ):
        raise ValueError("Prepare from a supported main checkout on z840")
    if source.inspect(root)["dirty"]:
        raise ValueError("Uncommitted edits stay on their host")
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "source.pack"
        spec = source.pack(root, src, history=True)
        spec["adopt"] = adopt
        result = json.loads(
            send_data(T14, {"op": "prepare", "name": root.name, "spec": spec}, src)
        )
        if result.get("revision") != spec["revision"] or result.get("dirty"):
            raise ValueError("Prepared revision could not be verified")
        print(json.dumps(result))


def server_paths(argv):
    """Treat explicit service and pool paths as local without evaluating shell code."""
    # The worker translates these two portable temp assignments.
    from worker import portable_argv

    return any(
        re.search(r"""(?:^|[\s='":])/(?:tank|srv)(?:/|$|[\s'"])""", word)
        for word in portable_argv(argv, "/tmp/worker")
    )


def submission(args):
    opts = argparse.ArgumentParser(usage=__doc__)
    for name in ("primary", "history", "repeat", "allow-build"):
        opts.add_argument("--" + name, action="store_true")
    opts.add_argument("--rev")
    if "--" not in args or args.index("--") + 1 == len(args):
        opts.error("Expected -- COMMAND ...")
    sep = args.index("--")
    options = opts.parse_args(args[:sep])
    root = repository()
    info = source.inspect(root)
    if info["dirty"] and not options.rev:
        raise ValueError(
            "Dirty tree. Commit intended work or select only a committed revision with --rev."
        )
    revision = options.rev or info["revision"]
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "source.pack"
        req = source.pack(root, src, options.history, revision)
        if not options.rev and source.inspect(root) != info:
            raise ValueError("Checkout changed while preparing source")
        command = args[sep + 1 :]
        req.update(
            op="submit",
            primary=options.primary or server_paths(command),
            repeat=options.repeat,
            allow_build=options.allow_build,
            argv=command,
        )
        sys.stdout.buffer.write(server(req, src))


def client(args):
    if args in (["--help"], ["-h"]):
        print(__doc__)
        return
    if args == ["help"]:
        print((HERE / "LABJOB.md").read_text())
        return
    if args == ["t3"]:
        print((HERE / "route.js").read_text())
        return
    if args == ["context"]:
        root = Path.cwd().resolve()
        if (
            sp.run(
                ["git", "rev-parse", "--show-toplevel"],
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
                check=False,
            ).returncode
            == 0
        ):
            root = repository()
        name = (
            root.name
            if root.name in source.PROJECTS and root == source.project(root.name)
            else None
        )
        info = json.loads(server({"op": "context", "name": name}))
        print(
            json.dumps(
                {
                    "local": NODE,
                    "workspace": source.inspect(root),
                    "managed": name,
                    "hosts": info,
                }
            )
        )
        return
    if args in (["prepare"], ["prepare", "--adopt"]):
        return prepare(len(args) > 1)
    if args in (["capacity"], ["route"], ["queue"]):
        req = {"op": args[0]}
    elif len(args) == 2 and args[0] in ("status", "log", "patch"):
        req = {"op": args[0], "id": args[1]}
    elif args and args[0] == "submit":
        return submission(args[1:])
    else:
        raise SystemExit(__doc__)
    cmd = (
        [sys.executable, "-IB", str(HERE / "labjob.py"), "serve"]
        if NODE == "z840"
        else SERVER
    )
    sp.run(cmd, input=json.dumps(req).encode() + b"\n", check=True)


if __name__ == "__main__":
    args = sys.argv[1:]
    if args in (["serve"], ["tick"], ["endpoint"]):
        JOBS.mkdir(parents=True, exist_ok=True)
    if NODE == "t14" and args == ["endpoint"]:
        answer = endpoint()
        if answer is not None:
            print(json.dumps(answer))
    elif NODE == "z840" and args == ["tick"]:
        tick()
    elif NODE == "z840" and args == ["serve"]:
        serve()
    else:
        client(args)
