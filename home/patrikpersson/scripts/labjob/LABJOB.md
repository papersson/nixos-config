# Labjob on carbon, z840 and t14

Run `labjob capacity` or `labjob route` on carbon or z840. For portable CPU checks in trusted clean repositories run `labjob submit -- bash -c 'your command'`. Use `submit --primary --` for jobs that require the Z840. The ID works with `labjob status ID`, `labjob log ID` and `labjob patch ID`. Review patches and run git apply --check in the original repo. Logs, arguments, source archives and workspaces are retained under ~/.local/state/labjob/ID. Treat them as private. Check disk use periodically.

Each job uses git archive HEAD (256 MiB limit) and a synthetic baseline commit. No Git history, submodule contents, untracked data or dependency directories are copied unless included in that archive. Use only trusted commands and repositories. Jobs have the normal user's access to files, programs and network. Keep secrets out of arguments and source. No patches are applied automatically.

The Z840 user timer checks every 15 seconds. The first portable job goes to the T14 when it is on AC, available and below the pressure limits. Its single slot allows 16 GiB of memory and eight CPUs of CPU time. Z840 has four slots for other work. If the T14 is offline, busy or on battery, portable jobs can still start on Z840. When neither host has room, the job waits. A job pinned with `--primary` always waits for Z840. The dispatcher checks 10-second CPU and memory pressure, free disk and available memory. Z840 must be reachable.

## What goes where

Use the default for a portable test suite, linter or CPU replay. Reserve `--primary` for jobs that need something on Z840, such as a local service or a large dataset. Each worker supplies private `TMPDIR` and `CLAUDE_CODE_TMPDIR` directories outside the checkout. Use those variables in shell commands. For compatibility the T14 worker translates leading `env TMPDIR=/tank/work/tmp` and `env CLAUDE_CODE_TMPDIR=/tank/work/tmp` assignments. It leaves shell scripts and other command arguments untouched.

The two hosts have separate Nix stores. For a trusted project with a locked flake, start with `labjob submit -- nix develop --no-write-lock-file -c COMMAND` when fetching its dependencies is allowed. Check the worker and exit code with `labjob status ID`. Use `--offline` only with the required inputs already on that worker. The queue never makes an offline request fetch dependencies. If tests require files readable only by the owner, set `umask 077` **inside** the development shell.

For T3 delegations, `labjob route` is advice at launch. Check the linked environment and the project revision. Native T3 tasks do not reserve queue slots. No running work migrates.

## Deployment

- Install labjob.py as ~/.local/bin/labjob on carbon. On both Linux hosts copy labjob.py and worker.py to ~/.local/share/labjob. Use Python 3.13 and git.
- On z840 symlink ~/.local/bin/labjob to the executable labjob.py. Copy both systemd units to ~/.config/systemd/user, run systemctl --user daemon-reload and systemctl --user enable --now labjob-dispatch.timer.
- Pin the verified T14 public host key for t14 in ~/.local/share/labjob/hosts on z840. T14 authorizes the z840 user key only from the Z840 Tailscale IP for this service with restrict and a forced command running labjob.py endpoint. The endpoint accepts jobs as the account owner. Its Python interpreter is pinned at ~/.local/share/homelab/python/bin/python3 on T14.
- Check journalctl --user -u labjob-dispatch on z840 and journalctl --user -u labjob-ID on the worker. If a worker becomes unreachable, inspect it before rerunning a job. SSH disconnects leave running jobs intact. Worker reboots can interrupt them.
- To pause dispatch stop the timer and avoid new submissions, which trigger dispatch directly. To revoke access remove the matching forced-command entry in the T14 authorized_keys. Test policy changes with python3 -m unittest test_labjob.
