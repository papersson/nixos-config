# Labjob on carbon, z840 and t14

Run `labjob capacity` or `labjob route` on carbon or z840. For portable CPU checks in trusted clean repositories run `labjob submit -- bash -c 'your command'`. Use `submit --primary --` for jobs that require the Z840. The ID works with `labjob status ID`, `labjob log ID` and `labjob patch ID`. Review patches and run git apply --check in the original repo. Logs, arguments, source archives and workspaces are retained under ~/.local/state/labjob/ID. Treat them as private. Check disk use periodically.

Each job uses git archive HEAD (256 MiB limit) and a synthetic baseline commit. No Git history, submodule contents, untracked data or dependency directories are copied unless included in that archive. Use only trusted commands and repositories. Jobs have the normal user's access to files, programs and network. Keep secrets out of arguments and source. No patches are applied automatically.

The Z840 user timer checks every 15 seconds. The Z840 takes four concurrent jobs. Overflow goes to one plugged-in T14 worker with a 16 GiB memory cap and eight CPUs of CPU time. The dispatcher checks 10-second CPU and memory pressure, free disk and available memory. T3 environment selection by agents uses the recommendation at launch and requires pairing and an appropriate project. Native T3 tasks do not reserve queue slots. No running work migrates. Z840 must be reachable.

## Deployment

- Install labjob.py as ~/.local/bin/labjob on carbon. On both Linux hosts copy labjob.py and worker.py to ~/.local/share/labjob. Use Python 3.13 and git.
- On z840 symlink ~/.local/bin/labjob to the executable labjob.py. Copy both systemd units to ~/.config/systemd/user, run systemctl --user daemon-reload and systemctl --user enable --now labjob-dispatch.timer.
- Pin the verified T14 public host key for t14 in ~/.local/share/labjob/hosts on z840. T14 authorizes the z840 user key only from the Z840 Tailscale IP for this service with restrict and a forced command running labjob.py endpoint. The endpoint accepts jobs as the account owner. Its Python interpreter is pinned at ~/.local/share/homelab/python/bin/python3 on T14.
- Check journalctl --user -u labjob-dispatch on z840 and journalctl --user -u labjob-ID on the worker. If a worker becomes unreachable, inspect it before rerunning a job. SSH disconnects leave running jobs intact. Worker reboots can interrupt them.
- To pause dispatch stop the timer and avoid new submissions, which trigger dispatch directly. To revoke access remove the matching forced-command entry in the T14 authorized_keys. Test policy changes with python3 -m unittest test_labjob.
