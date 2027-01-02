# CLAUDE.md — NixOS config repo

Flake configuring two hosts for a single user (`patrikpersson`): the `t14` ThinkPad laptop and the `z840` headless homelab server. NixOS 25.11 on both.

## Layout

- `flake.nix` — inputs (nixpkgs 25.11, nixpkgs-unstable, home-manager release-25.11, nixos-hardware, sops-nix, lanzaboote, nixvim, papershop, nix-claude-code, nixarr, nixbot, rex) and the `nixosConfigurations.{t14,z840}` outputs
- `flake.lock` — pinned input revisions; commit alongside `flake.nix`
- `hosts/t14/` — laptop host config + auto-generated `hardware-configuration.nix`
- `hosts/z840/` — server host config + auto-generated `hardware-configuration.nix`; `resources.nix` (top-level `interactive.slice`/`ci.slice` CPU weights, 36-thread batch `AllowedCPUs` reserving physical cores 0–1, `user@1000` cpuset delegation, and `z840-cpu-audit`); `cache.nix` (harmonia binary cache, tailnet only) and `ci.nix` (nixbot CI for papersson/apps, GitHub App ids in `nixbot-app.json`) — see `docs/ci.md`; `android.nix` (a headless Android emulator agents drive through agent-check's port 2222, see `docs/ci.md`); `t3code.nix` (T3 Code Tailscale HTTPS route on `:8444` and `t3-health`); `cutroom.nix` (always-on `visually-explain` Studio/Cutroom server on tailnet `:8768`, published at `https://studio.papersson.com` and Tailscale HTTPS `:8445`); `home-assistant.nix` (Home Assistant on tailnet `:8123`, published at `https://home.papersson.com`); `craftwell.nix` (private speech relay for the Craftwell trial, local Whisper and an ElevenLabs credential, with a pre-existing allowance under `/var/lib/craftwell/state`. The separate design guide uses a Caddy-only socket, Tailscale device ownership and an isolated ChatGPT session for each question. Its release lives at `/var/lib/craftwell-guide/app`); `tailnet-proxy.nix` (tailnet-only Caddy HTTPS reverse proxy on `:443`/`:80` serving `z840.tail7bf5b7.ts.net` for nixbot via Tailscale certs and `*.papersson.com` via `security.acme` Cloudflare DNS-01); `1password.nix` (scoped headless `op-agent` CLI wrapper backed by sops-encrypted `Agent-z840` Service Account token — see `docs/runbooks/1password-setup.md`)
- `pkgs/` — local package derivations applied via the overlay in `flake.nix` (currently `codex.nix`: the Codex CLI from OpenAI's official release binary, overriding `pkgs.codex`, bumped with the `codex-bump` shell function; `antigravity-cli.nix`: Google's Antigravity CLI `agy`, updated by `nightly-bump` on z840; and `atuin.nix`: Atuin's official static release binary, overriding `pkgs.atuin` on z840 only, bumped with `atuin-bump`).
- `modules/nixos/` — reusable system modules (T14 hardware tunables, Hyprland desktop + greetd, declarative Wi-Fi via sops). Currently t14-only; z840 imports its bits directly from `hosts/z840/default.nix`.
- `home/patrikpersson/` — home-manager user config and bundled assets. Two entry points:
  - `default.nix` — t14 (desktop: imports Hyprland, theming, desktop-shell, Google Chrome, ghostty, sops)
  - `server.nix` — z840 (headless: nvim + CLI tooling + claude-code only)
- `home/patrikpersson/claude/` — Claude Code global `~/.claude/CLAUDE.md` source. Split into `CLAUDE.common.md` (universal rules, shared across hosts) and per-host `CLAUDE.<host>.md` (Environment section). Each host config concatenates the two via `pkgs.writeText`. Personal skills live in `skills/`. Wire z840-only skills like `movie-server` in `server.nix`. Both hosts get `browser`, `grok-x` and `3d-guide` from `claude.nix`. Mirror those directories by hand to carbon's `~/.agents/skills` with links from `~/.claude/skills`. General-purpose skills come from papershop. The `grok-x` command lives in `pkgs/grok-x/` on z840. Standalone Grok Build searches X and unified Build checks the weekly Plus or Premium meter. Both use private local logins. Other hosts call the command via `ssh server`.
- `home/patrikpersson/labjob.nix` installs the shared job client, worker and T3 routing helper. The z840 user timer owns dispatch. The active t14 runs its independent `t14/compute-node` branch in `/etc/nixos`. Update the same module and `scripts/labjob` there and deploy the worker first. See [the operating guide](home/patrikpersson/scripts/labjob/LABJOB.md).
- Nano Banana runs subscription image requests from carbon and t14 over SSH. Their personal `nano-banana agy` command sends only the prompt, aspect and reference bytes to `~/.local/bin/nano-banana-host` on z840. The worker in `home/patrikpersson/scripts/nano-banana-host.py` uses the installed Papershop skill. Check with `nano-banana --check` from a laptop or run `home/patrikpersson/test-nano-banana-host.py` here for offline tests.
- `.sops.yaml` — age recipient list (user + host) and creation rules
- `secrets/` — sops-encrypted files (`t14.yaml`: Wi-Fi PSK + user SSH key; `z840-wireguard.conf`: Mullvad; `z840-nixbot.yaml`: nixbot's GitHub App credentials; `z840-craftwell.yaml`: Craftwell voice key; `z840-acme.yaml`: Cloudflare DNS API token for `*.papersson.com` ACME)
- `scripts/` — one-off helpers run by hand (`nixbot-app-from-manifest.sh` turns a GitHub App manifest code into `nixbot-app.json` + the sops file without printing a secret; `seal-1password-token.sh` seals a read-only `Agent-z840` 1Password Service Account token into `secrets/z840-1password.yaml` via `/dev/shm` + `sops`)
- `docs/` — longform notes; not loaded by the flake. `docs/drafts/` holds open architectural questions; `docs/runbooks/` holds host-agnostic procedures for rare, high-stakes operations (bare-metal reinstall, recovery) plus a `concepts.md` primer.
- `reference.md` — full hardware/OS setup guide and 10-item gotcha catalogue for the T14

## Workflow

- Run `sudo homelab-health` for Z840 storage, UPS and backup status. See `hosts/z840/homelab.nix` and `docs/runbooks/homelab-recovery.md`. Test changes with `bash scripts/test-offsite.sh`.

1. Edit `.nix` files (or assets under `home/patrikpersson/`)
2. **Stage new files first**: `git add path/to/new.nix`. The flake evaluator only sees git-tracked files; untracked paths fail with `path does not exist`.
3. Validate: `nix flake check`
4. Apply: `nh os switch` on the host being rebuilt (preferred — closure diff + nice output), or `sudo nixos-rebuild switch --flake <flake-path>#<host>`.
   - On t14: flake lives at `/etc/nixos`, so `nh os switch` Just Works and the long-form is `sudo nixos-rebuild switch --flake /etc/nixos#t14`. Claude must hand off here — no sudo from tools.
   - On z840: flake lives at `~/nixos-config`. **Claude has full passwordless root on z840** (`security.sudo.extraRules` in `hosts/z840/default.nix`, NOPASSWD ALL — the owner's choice: the box exists to be run by AI). Rebuild with `sudo -n nixos-rebuild switch --flake ~/nixos-config#z840` or `nh os switch`. Still confirm with the user before irreversible operations (`zfs destroy`, `zpool` writes, wiping disks, reboot, rotating sops keys) — having the permission doesn't make them reversible.
   - z840 health: run `media-health` (Nix-managed script, on PATH) for an on-demand check of the whole media stack — services, a *real* VPN test (completed handshake + Mullvad exit + relay still live), storage, app endpoints. Exit 0 = all green. A "dead" tunnel looks identical to a healthy one from the outside; this is the check that tells the truth.
   - z840 downloads: the `movie-server` skill is the playbook (add/remove media, fix stalls). `media-watch` blocks until a download event (run it in the background). `media-queue` shows Radarr/Sonarr queues + qBittorrent torrents (exit 1 = something stuck). `sudo -n arr-apikey radarr|sonarr|prowlarr` yields an API key for driving the *arr HTTP APIs (add media, blocklist + re-search stuck grabs). `sudo -n jellyfin-reset-pin` reads a pending Jellyfin forgot-password PIN.
   - z840 gotcha: the interactive shell aliases `cp`/`mv`/`rm` to `-i`, so scripted overwrites silently skip on the prompt. For file replacement from tools use the plain binary (`/run/current-system/sw/bin/cp -f … < /dev/null`) and **verify the target changed before shredding any source**.
5. Rollback: pick an older generation at the bootloader, or `sudo nixos-rebuild switch --rollback`.

## Repo conventions

- `home.file.*.source` paths must be **relative** to the flake (`./claude/CLAUDE.common.md`), not absolute (`/home/...`). Pure evaluation mode rejects absolute paths.
- **Truly mutable state** — caches and files an app *rewrites at runtime* (e.g. `~/.claude.json`: OAuth tokens, onboarding flags) — is not nix-managed; the read-only store can't hold a file the app needs to overwrite. **Config an app merely exposes a UI for** is a separate case: `~/.claude/settings.json` is nix-managed declaratively via `programs.claude-code` (`home/patrikpersson/claude.nix`), accepting that in-app `/config` edits won't survive a rebuild.
- **Fast-moving packages** come from the `pkgs.unstable.*` overlay (defined in `flake.nix`). Bump with `nix flake update nixpkgs-unstable`. When even unstable lags too far (Claude Code, Codex), package the vendor's prebuilt binary instead: `nix-claude-code` input for Claude, `pkgs/codex.nix` for Codex.
- **Secrets**: edit via `sops secrets/<host>.yaml` (decrypts in `$EDITOR`, re-encrypts on save). Reference decrypted paths via `config.sops.secrets.X.path`; **never** `builtins.readFile` a sops path — that lands plaintext in the world-readable Nix store. If a host SSH key is ever rotated, run `sops updatekeys secrets/<host>.yaml` or activation fails to decrypt.
- **One commit per logical change.** Imperative subject line ("Add X", "Fix Y"). Push directly to `main` — no PRs. On z840, Home Manager runs `nixos-config-push.timer` every two minutes, including after a missed run. It pushes committed `main` changes to `papersson/nixos-config` only. Keep private work on a separate branch. Run `systemctl --user start nixos-config-push` for immediate delivery and inspect `journalctl --user -u nixos-config-push` for failures. Resolve divergence manually. Test offline with `bash home/patrikpersson/test-nixos-config-push.sh`.
- **Per-host vs shared code**: keep host-specific config inside `hosts/<host>/default.nix`; only promote to `modules/nixos/` once a second host needs the same thing. Same for home-manager — t14 desktop bits stay in `home/patrikpersson/default.nix` and `hyprland.nix`/`theming.nix`/`desktop-shell.nix`; z840 imports only the CLI-relevant pieces via `server.nix`.
- **Papershop skills** reach Claude Code two ways. (a) The flake: skill-only plugins listed in `papershopSkills` in `home/patrikpersson/claude.nix`, each symlinked whole from the `papershop` input (a name upstream dropped fails evaluation). To add one: append its name, then `papershop-bump` (shell function: updates the lock, rebuilds, commits only on success; also how you keep them current). Only plugins that are pure skills and never write into their own dir qualify — the store copy is read-only. Plugin agents need their own `home.file` line under `.claude/agents/` (polish-ui does this). (b) The claude.ai account-synced papershop marketplace, landing in `~/.claude/plugins/synced/` — not nix-managed. studio (writes `.cache/`/`kit/.venv` beside itself, needs its hook) and elicit come this way; don't also wire them in the flake.

## Maintenance

**Keep this file current as part of the same commit when structure changes.** Triggers: new flake input, new host added, new top-level dir, new module in `modules/nixos/`, new convention worth codifying, workflow change (e.g. a new rebuild path). Leave non-structural details (specific package additions, version bumps) out — those live in commit messages and `handover.md`. If `handover.md` records "step N done", check whether this file's Layout/Workflow/Conventions sections still reflect reality.

## Where to look

- `handover.md` — current session-to-session state and roadmap
- `reference.md` — full setup rationale, BIOS settings, install procedure, 10 known T14-on-NixOS gotchas
- `docs/drafts/` — open architectural questions (dotfiles-vs-Nix integration)
- `docs/runbooks/` — rare high-stakes procedures (bare-metal reinstall) + `concepts.md` primer on disko/facter/nixos-anywhere
- `docs/ci.md` — z840 as build farm: nixbot, harmonia, the GitHub App, how to add a repo
- `docs/homelab.md` — z840 homelab principles, hardware inventory, un-deployed gear, and future VLAN/identity architecture
- `docs/visual-taste.md` — full Emil Kowalski & Patrik visual/motion craft standards
- `docs/media-server.md` — z840 media-server spec (per-phase status, decisions, runbook pointers)
- `docs/storage.md` — z840 pool layout, dataset conventions, gotchas for adding non-media workloads to `tank`. Use `/tank/work` for z840 worktrees, temporary files and large job outputs. The shared agent rules live in `home/patrikpersson/claude/CLAUDE.z840.md`.
- Auto-memory: `~/.claude/projects/<cwd-encoded>/memory/` — rolling project state across sessions, keyed by the cwd Claude Code was invoked from
