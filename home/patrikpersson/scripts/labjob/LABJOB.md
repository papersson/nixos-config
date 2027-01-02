# Working from z840 or t14

Keep each live checkout and its edits on the machine that owns it. Both hosts have
the same job client. The z840 dispatcher prefers t14 on AC for one portable job
and has four server slots. It checks memory, free space and pressure. A queued
job can move before it starts. A running command never migrates.

## Choosing a T3 destination

For an authorised T3 delegation use this in functions.exec from the project.
The helper reads the live T3 links, projects and provider catalogues. It returns
a target and reasons without starting a thread. Pass the requested provider
instance and exact model. Omit both to inherit them.

```js
const route = eval((await tools.exec_command({cmd:"labjob t3"})).output)
text(await route({provider:"claudeAgent", model:"claude-opus-5-6"}))
```

Pass `standalone:true` only for self-contained, read-only work needing no
project files. It can use the existing Homelab compute project on t14.
Pass `paths` for required absolute files, `host` for services or host-specific
work, `write:true` for edits and `history:true` for Git ancestry. A path under
`/tank` or `/srv` requires z840. Keep source-only paths and local edits at home.
Use the returned `target` and `runtimeMode` with the T3 delegation tool.
The default mode requires approval. Respect stricter limits, the user's model
choice and all existing delegation rules. Stop on `blocked`, defer on `queue`.
A placement is advice for this launch, with no reservation. Recheck on changes.
`labjob context` shows checkout and capacity information from either shell.
`labjob route` by itself only checks CPU worker capacity.

On z840, `labjob prepare` in a clean main checkout of Evergreen or Papershop
sends the committed history directly to the private t14 copy. Confirm first
that the committed history is shareable. Register the directory once in T3
on t14. Adoption of an existing clean main needs the explicit `--adopt` flag.
The T3 helper can fast-forward a previously prepared copy if there are no open
threads, edits, independent commits or ignored files there. Use `prepare:false`
for inspection. It never resets a checkout, copies uncommitted changes, pushes
or touches either NixOS branch. Other projects stay local for T3. Portable tests
can run on either worker without a T3 project.

## CPU checks

Submit a trusted, clean Git project with no secrets or submodules. Commands run
under the owner's account with ordinary access to files and the network.
The disposable checkout provides isolation from source edits, not a sandbox.

```sh
labjob submit -- nix develop --no-write-lock-file -c COMMAND
labjob queue
labjob status ID
labjob log ID
labjob patch ID
```

Review the exit code, log and binary patch. Check the patch against the original
source before applying anything. No patch is applied automatically.

- The default is the real HEAD commit with a shallow boundary. Use `--history`
  only for a trusted history. This includes ancestors of the chosen commit,
  never other refs or uncommitted files. `--rev COMMIT` explicitly selects a
  committed version, even if the caller has edits. Transfer limit is 256 MiB.
- Use `--primary` for z840 data or services. Explicit /tank and /srv arguments also select z840. Keep worker-provided TMPDIR and
  CLAUDE_CODE_TMPDIR. Set umask 077 inside the Nix shell when needed.
- Identical overlapping submissions share a job ID. Placement constraints,
  command arguments, revision and history mode must match. A fresh request
  after completion runs again. Use `--repeat` for intentional independent runs.
- With fetch permission, prefer the normal locked development shell. A direct
  `nix develop --offline` checks the shell without building or fetching.
  If that fails on t14 before the command starts, z840 checks its own store.
  If neither is ready, the log explains why. Use `--allow-build` only for an
  intentional offline build. Shell scripts are opaque to this check.
- Queue positions are global arrival order. A constrained job can be passed
  by one eligible for a free slot. Status includes age, stage, log bytes and the last reason for waiting.
  After a lost connection inspect the existing job. Never retry an uncertain
  execution. Running jobs survive an SSH disconnect, but can stop on reboot.

## Access and operation

Use `ssh server` from t14 for z840. The t14 `tfind` command sends its arguments
to the existing z840 index over SSH. Search the originating T3 environment for
written messages outside that index. Do not copy raw sessions, login material
or the transcript database. Keep protected projects and restricted work local.
The reverse z840-to-t14 worker connection has a pinned host key and forced
command. It exposes job operations and the two managed project paths. Use
supervised T3 for other work. The voice reader has a separate identity.

Both active NixOS branches install labjob.nix. Keep scripts/labjob and the module
identical when updating either host. Deploy t14 first if the worker protocol
changes. The z840 user timer collects results and dispatches waiting jobs every
five seconds. Submissions also request an immediate tick. Job metadata, logs
and workspaces are private under ~/.local/state/labjob. Monitor disk use there.
Inspect labjob-dispatch.service on z840 and labjob-ID.service on the worker
with journalctl --user. The server requires its existing pinned hosts file
and the worker requires its restricted SSH entry. The separate carbon archive
client remains supported. Run the tests from this directory.

```sh
python3 -B -m unittest discover
node --test test_route.cjs
```
