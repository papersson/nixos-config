# Command-line tools for agents on z840

Moved here word for word from the shared AGENTS.md on 28 December 2026. If the two differ, AGENTS.md wins.

## Other models: Codex and Gemini

Two other agent CLIs are installed (Nix-managed) and logged in. Use them for a second opinion from a different model family, an independent review, or delegating a long autonomous job.

- **Codex (OpenAI)**: `codex exec`. No default model is configured; pass `-m gpt-6-astra` (list with `codex debug models`; run `codex-bump` for newer ones).
  - One-shot: `echo "<prompt>" | codex exec --skip-git-repo-check --ephemeral -s read-only -c 'notify=[]' -m gpt-6-astra -o out.md -`
  - Agentic: `-s workspace-write -C <repo> [--add-dir <dir>]`. Don't use `--dangerously-bypass-approvals-and-sandbox`; Claude's classifier blocks it. `--json` emits events, and the first line has `thread_id` for `codex exec resume <id>`, which takes the sandbox as `-c sandbox_mode=...`, not `-s`.
  - Images: `-i a.png -i b.png`, with the prompt on stdin (`-i` swallows positionals).
- **Gemini (Google Antigravity)**: `agy -p "<prompt>" --model gemini-4-neon-high --print-timeout 0`. List models with `agy models`. `--output-format json` gives structured output, `--mode auto` lets it edit files, and `--disable-slash-commands` suits scripted calls. It can read image, audio and video files with its own tools.
- Long runs (more than a few minutes): launch in a Rex window (`rex -S z840 new …`) and poll, rather than blocking a Bash call.
- Both bill against subscriptions with usage windows; cache results when calling in a loop. Login is interactive only (`codex login --device-auth`; `agy` with no arguments). If auth fails, hand off to the user.

## Remote GPUs: Google Colab

`colab` (Nix-wrapped `google-colab-cli`, defaulting to `--auth=adc` via `gcloud` ADC) is installed and logged in under Google AI Ultra (1000 compute units/mo), providing on-demand NVIDIA GPUs (`T4`, `L4`, `A100`, `H100`, `G4` 96 GB). Suggest it when a task would clearly benefit from GPU compute (video/vision inference, transcription, embeddings, training, heavy CUDA workloads). **Always ask before provisioning a runtime**, run `colab skill` before using it for CLI conventions, prefer `colab run` (auto-stops) or `colab stop` immediately when done, and check balance with `colab usage`. If auth ever expires, hand off to the user to re-run `gcloud auth application-default login --no-launch-browser` with the `colaboratory` scope.

## Other Atuin tools

The `atuin-daemon` user service captures Claude Code, Codex and Antigravity. Coverage varies. Atuin also holds shell history and syncs with the Mac (`services.atuin`, port 8888, tailnet only). Check the host.

- For wider authorised searches, use `atuin_threads_search` and `atuin_threads_read`. Even with `cwd`, MCP checks for matches elsewhere. The shell’s `atuin threads search --limit 5 --style json -- <words>` also searches across projects. Hits have `.preview.text` and no speaker. Check roles in `atuin threads show <id> --style ndjson`, counting `kind == "message"` from zero.
- To hand a thread to another agent: `atuin resume <id> --in <agent> --print`, with `<agent>` `claude-code` or `codex`. It writes the thread out as a new session of that agent and prints the command that resumes it. `--fork` instead makes a new session of the thread's own agent with the same history.
- Use Atuin directly for a specific exchange. Reserve `worklog` for reports, runbooks or recurring corrections across sessions. Its optional `triage` can send turns to Gemini. Respect sharing limits.

## Automatic pushes for nixos-config

On z840 the `nixos-config-push` user timer pushes committed `~/nixos-config` changes on `main` to GitHub every two minutes, including manual and agent commits. Use a separate branch for work that should stay local. If pushes fail, inspect `journalctl --user -u nixos-config-push`. The timer retries without merging or force-pushing.

## Nightly tool bumps

The `nightly-bump` user timer (04:30) updates Claude Code, the papershop skills, Codex, Atuin and Antigravity, rebuilds once and commits to `~/nixos-config`. Rex is bumped by hand, because its update ends every session. If a tool misbehaves overnight, `journalctl --user -u nightly-bump` and `git -C ~/nixos-config log` show what changed. Tailscale SSH sessions and Rex panes don't set `XDG_RUNTIME_DIR`, so prefix `systemctl --user` and `journalctl --user` with `XDG_RUNTIME_DIR=/run/user/1000`.
