{ config, pkgs, lib, ... }:

# Minimal home-manager entry point for headless/server hosts.
# Imports only CLI tooling — no Hyprland, theming, desktop-shell, or browser.
let
  # Antigravity silently cuts an instruction file at 24,000 bytes, so a longer one fails the build here.
  rulesText = builtins.readFile ./claude/CLAUDE.z840.md
    + "\n"
    + builtins.readFile ./claude/CLAUDE.common.md;
  globalRules =
    assert lib.assertMsg (builtins.stringLength rulesText <= 20000)
      "the shared AGENTS.md is ${toString (builtins.stringLength rulesText)} bytes; keep it under 20,000 and move detail to claude/reference/";
    assert lib.assertMsg (lib.hasSuffix "End of the shared rules: global-rules-complete\n" rulesText) "the shared AGENTS.md must end with its end marker";
    pkgs.writeText "AGENTS.md" rulesText;

  # The second Atuin (systemd.user.services.atuin-t3 below). auto_sync is off
  # so it never downloads the whole archive; its timer pushes instead.
  atuinT3Env = [
    "HOME=/home/patrikpersson/.local/share/atuin-t3"
    "ATUIN_CONFIG_DIR=${pkgs.writeTextDir "config.toml" ''
      auto_sync = false
      update_check = false
      sync_address = "http://127.0.0.1:8888"
      [daemon]
      enabled = true
      autostart = false
      socket_path = "/run/user/1000/atuin-t3.sock"
      [threads]
      enabled = true
    ''}"
  ];
in
{
  imports = [ ./nvim.nix ./claude.nix ./codex.nix ./labjob.nix ];

  home.username = "patrikpersson";
  home.homeDirectory = "/home/patrikpersson";
  home.stateVersion = "25.11";

  # Rex personal server, reached from the Mac as `rex -S z840`
  # (ssh://server). Runs as a systemd user service; lingering in
  # hosts/z840 keeps it, and its sessions, alive while logged out.
  services.rex.enable = true;

  # Claude Code Remote Control server, launched from ~/Code (sessions can
  # work in any folder; ~ itself cannot hold a saved trust): registers z840 as an
  # environment on the claude.ai account, so project threads and
  # claude.ai/code sessions run here without the Mac. Lingering keeps it up
  # while logged out; Restart=always brings it back after the ~10 min
  # network-loss exit. claude comes from the system profile, so a
  # claude-bump does not restart it (running sessions survive); it picks up
  # the new version on the next restart or reboot.
  # One-time: the trust prompt for ~/Code was answered interactively.
  systemd.user.services.claude-remote-control = {
    Unit = {
      Description = "Claude Code Remote Control (~/Code)";
      After = [ "network-online.target" ];
      StartLimitIntervalSec = 0;
    };
    Service = {
      WorkingDirectory = "%h/Code";
      ExecStart = "/run/current-system/sw/bin/claude remote-control --name z840";
      Environment = [
        "PATH=/run/wrappers/bin:/etc/profiles/per-user/patrikpersson/bin:/run/current-system/sw/bin"
      ];
      Restart = "always";
      RestartSec = "15s";
      TimeoutStopSec = "30s";
      # The TUI redraws its status line every second; keep it out of the journal.
      StandardOutput = "null";
    };
    Install.WantedBy = [ "default.target" ];
  };

  # Continuously archive T3 speaker identity (`createdBy`), thread lineage, and
  # interactive decision requests from a read-only SQLite backup so deleting or
  # trimming a T3 tab never erases who spoke.
  systemd.user.services.transcripts-speaker-capture = {
    Unit.Description = "Archive T3 speaker identity and decision-request metadata read-only";
    Service = {
      Type = "oneshot";
      WorkingDirectory = "%h/Code/transcripts/retrieval/find";
      ExecStart = "/etc/profiles/per-user/patrikpersson/bin/t3-speaker-capture sync";
      Environment = [
        "PATH=/etc/profiles/per-user/patrikpersson/bin:/run/current-system/sw/bin"
        "TMPDIR=/tank/work/tmp"
        "PYTHONUNBUFFERED=1"
      ];
      UMask = "0077";
      Nice = 10;
      CPUWeight = 20;
      IOWeight = 20;
      AllowedCPUs = "2-19,22-39";
      TimeoutStartSec = "15m";
    };
  };
  systemd.user.timers.transcripts-speaker-capture = {
    Unit.Description = "Refresh durable T3 speaker archive every five minutes";
    Timer = {
      OnStartupSec = "90s";
      OnUnitInactiveSec = "5min";
      AccuracySec = "10s";
    };
    Install.WantedBy = [ "timers.target" ];
  };

  # Keep the rebuildable cross-project transcript search index fresh on /tank.
  systemd.user.services.transcripts-find-sync = {
    Unit = {
      Description = "Incrementally sync the tfind transcript search store";
      After = [ "atuin-t3-push.service" "transcripts-speaker-capture.service" ];
    };
    Service = {
      Type = "oneshot";
      WorkingDirectory = "%h/Code/transcripts/retrieval/find";
      ExecStart = "/etc/profiles/per-user/patrikpersson/bin/tfind sync";
      Environment = [
        "PATH=/etc/profiles/per-user/patrikpersson/bin:/run/current-system/sw/bin"
        "TMPDIR=/tank/work/tmp"
        "OPENBLAS_NUM_THREADS=1"
        "MKL_NUM_THREADS=1"
        "OMP_NUM_THREADS=4"
        "PYTHONUNBUFFERED=1"
      ];
      UMask = "0077";
      Nice = 10;
      CPUWeight = 20;
      IOWeight = 20;
      AllowedCPUs = "2-19,22-39";
      TimeoutStartSec = "30m";
    };
  };
  systemd.user.timers.transcripts-find-sync = {
    Unit.Description = "Sync the tfind search index five minutes after each pass";
    Timer = {
      OnStartupSec = "3min";
      OnUnitInactiveSec = "5min";
      AccuracySec = "10s";
    };
    Install.WantedBy = [ "timers.target" ];
  };

  # One reader on z840 covers all three T3 hosts. Give recognition time to finish
  # before starting the next check, including when carbon has been offline.
  systemd.user.services.transcripts-voice = {
    Unit.Description = "Index sent T3 voice messages locally";
    Service = {
      Type = "oneshot";
      WorkingDirectory = "%h/Code/transcripts";
      ExecStart = "%h/Code/transcripts/voice sync";
      Environment = [
        "PATH=/etc/profiles/per-user/patrikpersson/bin:/run/current-system/sw/bin"
        "PYTHONUNBUFFERED=1"
      ];
      UMask = "0077";
      Nice = 10;
      CPUWeight = 20;
      IOWeight = 20;
      AllowedCPUs = "2-19,22-39";
      TimeoutStartSec = "2h";
    };
  };
  systemd.user.timers.transcripts-voice = {
    Unit.Description = "Check for T3 voice recordings five minutes after each pass";
    Timer = {
      OnStartupSec = "2min";
      OnUnitInactiveSec = "5min";
      AccuracySec = "10s";
    };
    Install.WantedBy = [ "timers.target" ];
  };

  # Poll from the server so a Mac or network outage only delays delivery.
  systemd.user.services.recording-archive = {
    Unit.Description = "Archive closed Shallow work recordings and expire 30-day footage";
    Service = {
      Type = "oneshot";
      WorkingDirectory = "%h/Code/directing-intelligence/skills/recording/scripts";
      ExecStart = "${pkgs.python3}/bin/python3 -Bu archive.py sync";
      Environment = [
        "PATH=${lib.makeBinPath [ pkgs.openssh pkgs.util-linux pkgs.ffmpeg ]}:/run/current-system/sw/bin"
        "TMPDIR=/tank/work/tmp"
        "CLAUDE_CODE_TMPDIR=/tank/work/tmp"
      ];
      UMask = "0077";
      Nice = 10;
      CPUWeight = 20;
      IOWeight = 20;
      AllowedCPUs = "2-19,22-39";
      TimeoutStartSec = "6h";
    };
  };
  systemd.user.timers.recording-archive = {
    Unit.Description = "Check for finished OBS recordings three minutes after each pass";
    Timer = {
      OnStartupSec = "2min";
      OnUnitInactiveSec = "3min";
      AccuracySec = "10s";
    };
    Install.WantedBy = [ "timers.target" ];
  };

  # Pick up commits from every writer, including agents and the bump helpers.
  # An idle tick only reads local Git refs. A failed push retries on the next tick.
  systemd.user.services.nixos-config-push = {
    Unit.Description = "Push committed z840 nixos-config main updates to GitHub";
    Service = {
      Type = "oneshot";
      WorkingDirectory = "%h/nixos-config";
      TimeoutStartSec = "90s";
      Environment = [
        "GIT_TERMINAL_PROMPT=0"
        "\"GIT_SSH_COMMAND=ssh -o BatchMode=yes -o ConnectTimeout=15\""
      ];
      ExecStart = let
        push = pkgs.writeShellApplication {
          name = "nixos-config-push";
          runtimeInputs = [ pkgs.git pkgs.openssh ];
          text = builtins.readFile ./nixos-config-push.sh;
        };
      in "${lib.getExe push} git@github.com:papersson/nixos-config.git";
    };
  };
  systemd.user.timers.nixos-config-push = {
    Unit.Description = "Check for unpushed nixos-config commits every two minutes";
    Timer = {
      OnCalendar = "*:0/2";
      AccuracySec = "5s";
      Persistent = true;
    };
    Install.WantedBy = [ "timers.target" ];
  };

  # T3 Code runs Gemini (Antigravity) in a folder of its own that Atuin doesn't
  # look in, so those conversations never reached the archive. This second,
  # push-only Atuin captures that folder and uploads it to the same sync server,
  # from where the main one receives it like any other machine's. It has its own
  # home, store and host id: two daemons must never write one store. It reads
  # T3's files and changes none. Log: `journalctl --user -u atuin-t3`.
  systemd.user.services.atuin-t3 = {
    Unit.Description = "Atuin capture of T3 Code's Gemini conversations";
    Service = {
      Environment = atuinT3Env;
      ExecStartPre = "${lib.getExe (pkgs.writeShellApplication {
        name = "atuin-t3-prepare";
        runtimeInputs = [ pkgs.coreutils pkgs.sqlite ];
        text = builtins.readFile ./atuin-t3.sh;
      })} /home/patrikpersson/.local/share/atuin /home/patrikpersson/.t3/userdata/providers/antigravity";
      ExecStart = "${lib.getExe pkgs.atuin} daemon start";
      Restart = "on-failure";
      RestartSec = "30s";
    };
    Install.WantedBy = [ "default.target" ];
  };
  systemd.user.services.atuin-t3-push = {
    Unit = {
      Description = "Upload T3 Code's Gemini conversations to the Atuin sync server";
      After = [ "atuin-t3.service" ];
    };
    Service = {
      Type = "oneshot";
      Environment = atuinT3Env;
      ExecStart = "${lib.getExe pkgs.atuin} store push";
    };
  };
  systemd.user.timers.atuin-t3-push = {
    Unit.Description = "Upload T3 Code's Gemini conversations every five minutes";
    Timer = {
      OnCalendar = "*:0/5";
      Persistent = true;
    };
    Install.WantedBy = [ "timers.target" ];
  };

  # Nightly bump of Claude Code, papershop skills, Codex, Atuin and Antigravity: one
  # rebuild, one local commit, reverted on failure. See nightly-bump.sh for
  # what it leaves out (Rex) and why. Run now: `systemctl --user start
  # nightly-bump`; log: `journalctl --user -u nightly-bump`.
  systemd.user.services.nightly-bump = {
    Unit = {
      Description = "Bump Claude Code, papershop, Codex, Atuin and Antigravity, then rebuild";
      After = [ "network-online.target" ];
    };
    Service = {
      Type = "oneshot";
      ExecStart = lib.getExe (pkgs.writeShellApplication {
        name = "nightly-bump";
        runtimeInputs = with pkgs; [ git jq curl gnused gnugrep coreutils ];
        text = builtins.readFile ./nightly-bump.sh;
      });
      # nix, sudo and nixos-rebuild come from the system, as in the
      # interactive *-bump functions.
      Environment = [
        "PATH=/run/wrappers/bin:/run/current-system/sw/bin"
      ];
    };
  };
  systemd.user.timers.nightly-bump = {
    Unit.Description = "Nightly agent-tool bump";
    Timer = {
      OnCalendar = "*-*-* 04:30";
      RandomizedDelaySec = "20m";
      Persistent = true;
    };
    Install.WantedBy = [ "timers.target" ];
  };

  # Flush any non-urgent ha-notify alerts queued during 22:30-07:30 quiet hours.
  systemd.user.services.ha-notify-flush = {
    Unit.Description = "Deliver morning digest of quiet-hours ha-notify alerts";
    Service = {
      Type = "oneshot";
      ExecStart = "/run/current-system/sw/bin/ha-notify --flush";
    };
  };
  systemd.user.timers.ha-notify-flush = {
    Unit.Description = "Flush ha-notify quiet-hours queue at 07:30";
    Timer = {
      OnCalendar = "*-*-* 07:30";
      AccuracySec = "30s";
      Persistent = true;
    };
    Install.WantedBy = [ "timers.target" ];
  };

  # Lets the Rex module add its ssh guard to ~/.ssh/config, so ssh from a
  # Rex pane sends TERM=xterm-256color to hosts that lack xterm-rex.
  programs.ssh = {
    enable = true;
    enableDefaultConfig = false;
  };

  # Share the concatenated z840 + common rules across Claude Code, Codex, and Antigravity.
  programs.claude-code.memory.source = globalRules;
  home.file.".agents/AGENTS.md".source = globalRules;
  home.file.".codex/AGENTS.md".source = globalRules;
  home.file.".gemini/GEMINI.md".source = globalRules;

  # z840 sessions start in bypass-permissions mode (no tool prompts).
  # Overrides the shared "acceptEdits" default in claude.nix; t14 keeps that.
  # hosts/z840/default.nix grants blanket NOPASSWD: ALL per owner choice;
  # catastrophic one-command accidents are blocked by hardline-guard.py (PreToolUse).
  programs.claude-code.settings.permissions.defaultMode = lib.mkForce "bypassPermissions";

  # Keep the native 1M window. Allow for the reply reserve when targeting 600k.
  programs.claude-code.settings.env = {
    CLAUDE_CODE_AUTO_COMPACT_WINDOW = "1000000";
    CLAUDE_AUTOCOMPACT_PCT_OVERRIDE = "61";
  };

  # Long autonomous agent runs (e.g. the click-save film polish passes) are
  # launched by Claude as agy inside a rex session with approvals off. Sessions
  # that run in auto mode instead of bypass need these explicit rules, or the
  # auto-mode classifier refuses the launch. Merged with the shared allow list.
  programs.claude-code.settings.permissions.allow = [
    "Bash(rex new:*)"
    "Bash(agy --model:*)"
  ];

  # One Nano Banana request on stdin per SSH connection from a laptop.
  home.file.".local/bin/nano-banana-host" = {
    source = ./scripts/nano-banana-host.py;
    executable = true;
  };

  # movie-server — z840-only skill: add movies/shows and babysit downloads via
  # the *arr APIs (uses media-queue / media-watch / arr-apikey from
  # hosts/z840). Lives here rather than papershop because it's host-specific.
  home.file.".claude/skills/movie-server".source = ./claude/skills/movie-server;
  home.file.".agents/skills/movie-server".source = ./claude/skills/movie-server;

  # visually-explain — needs its sibling bin/film, writable .venv, and
  # papershop/.cache/tools (film-raster, ffmpeg) from the bootstrapped checkout.
  # Neither a read-only Nix store copy (papershopSkills) nor skill-only
  # materialization (sync-plugin-skills) preserves SKILL_ROOT/../../bin.
  home.file.".claude/skills/visually-explain".source =
    config.lib.file.mkOutOfStoreSymlink "/home/patrikpersson/Code/papershop/visually-explain/skills/visually-explain";
  home.file.".agents/skills/visually-explain".source =
    config.lib.file.mkOutOfStoreSymlink "/home/patrikpersson/Code/papershop/visually-explain/skills/visually-explain";

  programs.git = {
    enable = true;
    settings = {
      user.name = "Patrik Persson";
      user.email = "patrikcpersson@gmail.com";
      init.defaultBranch = "main";
      pull.rebase = true;
    };
  };

  # Put ~/.local/bin (where self-managed CLIs like `t3` install their launcher)
  # onto PATH for every login and non-interactive zsh invocation.
  home.sessionPath = [ "$HOME/.local/bin" ];

  programs.zsh = {
    enable = true;
    # Tailscale SSH and Rex panes bypass pam_systemd, leaving XDG_RUNTIME_DIR
    # and DBUS_SESSION_BUS_ADDRESS unset so `systemctl --user`, `journalctl --user`,
    # and `t3` service commands fail without a manual prefix. Populate them
    # whenever the lingering user manager (/run/user/$UID) is live.
    envExtra = ''
      # Nix chooses its shell scratch before a flake's shell hook runs.
      # Leave explicit per-job and sandbox temporary directories in place.
      if [ -d /tank/work/tmp ] && [ -w /tank/work/tmp ]; then
        case "''${TMPDIR:-}" in
          ""|/tmp|/tmp/) export TMPDIR=/tank/work/tmp ;;
        esac
        if [ -z "''${CLAUDE_CODE_TMPDIR:-}" ]; then
          export CLAUDE_CODE_TMPDIR=/tank/work/tmp
        fi
      fi
      if [ -z "''${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$UID" ]; then
        export XDG_RUNTIME_DIR="/run/user/$UID"
      fi
      if [ -z "''${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "''${XDG_RUNTIME_DIR:-}/bus" ]; then
        export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
      fi
      # Dual-socket Xeon guard: uncapped OpenBLAS/OpenMP active spinlocks on
      # small matrices cause 20-50x slowdowns and load-90+ convoys across sockets.
      # Leave explicit per-job overrides untouched.
      : "''${OPENBLAS_NUM_THREADS:=1}"; export OPENBLAS_NUM_THREADS
      : "''${MKL_NUM_THREADS:=1}"; export MKL_NUM_THREADS
      : "''${VECLIB_MAXIMUM_THREADS:=1}"; export VECLIB_MAXIMUM_THREADS
      : "''${NUMEXPR_NUM_THREADS:=4}"; export NUMEXPR_NUM_THREADS
      : "''${OMP_NUM_THREADS:=4}"; export OMP_NUM_THREADS
      : "''${OMP_WAIT_POLICY:=PASSIVE}"; export OMP_WAIT_POLICY
      : "''${LOKY_MAX_CPU_COUNT:=4}"; export LOKY_MAX_CPU_COUNT
      # Optional Gemini Decision 2 pre-filter for `worklog triage` (z840-only;
      # decrypts personal-tier key on demand, never written to Nix store).
      if [ -z "''${WORKLOG_GEMINI_KEY_CMD:-}" ] && [ -f /home/patrikpersson/Code/football-analytics/secrets/personal/env.enc.yaml ]; then
        export WORKLOG_GEMINI_KEY_CMD="worklog-gemini-key"
      fi
    '';
    autosuggestion.enable = true;
    syntaxHighlighting.enable = true;
    defaultKeymap = "viins";

    history = {
      size = 50000;
      save = 50000;
      ignoreDups = true;
      ignoreSpace = true;
      share = true;
      extended = false;
    };

    shellAliases = {
      ls = "eza";
      ll = "eza -lah";
      la = "eza -a";
      ".." = "cd ..";
      "..." = "cd ../..";
      md = "mkdir -p";
      rd = "rmdir";
      g = "git";
      reload = "source ~/.zshrc";
      nix = "noglob nix";
      "nixos-rebuild" = "noglob nixos-rebuild";
      "nix-shell" = "noglob nix-shell";
      sudo = "sudo ";
    };

    initContent = ''
      # rm/cp/mv ask before overwriting or deleting, but only when somebody
      # can answer. Agents' shells have no terminal, so the question would
      # hang the command. Not in shellAliases, which can't be conditional.
      if [[ -t 0 ]]; then
        alias rm='rm -i' cp='cp -i' mv='mv -i'
      fi

      setopt AUTO_CD AUTO_PUSHD PUSHD_IGNORE_DUPS CORRECT EXTENDED_GLOB NO_BEEP
      setopt HIST_REDUCE_BLANKS INC_APPEND_HISTORY

      KEYTIMEOUT=1

      bindkey -M vicmd 'k' history-beginning-search-backward
      bindkey -M vicmd 'j' history-beginning-search-forward
      bindkey '^[[A' history-beginning-search-backward
      bindkey '^[[B' history-beginning-search-forward
      bindkey '^P'   history-beginning-search-backward
      bindkey '^N'   history-beginning-search-forward
      bindkey '^U' backward-kill-line
      bindkey '^K' kill-line

      zstyle ':completion:*' use-cache on
      zstyle ':completion:*' cache-path ~/.zsh/cache

      # ── claude-bump: pull the newest Claude Code ────────────────────
      # Re-locks the nix-claude-code input (auto-bumps hourly upstream to
      # Anthropic's latest release), rebuilds, then commits the lock only
      # if the build succeeded — so a broken bump never lands in git.
      # Subshell keeps the flake `cd` from leaking into the interactive cwd.
      claude-bump() {
        ( cd "$HOME/nixos-config" && nix flake update nix-claude-code ) || return 1
        nh os switch || return 1
        git -C "$HOME/nixos-config" commit -m "claude: bump nix-claude-code to latest" flake.lock
      }

      # ── papershop-bump: pull the newest papershop skills ────────────
      # Same shape as claude-bump. Wired skills (papershopSkills in
      # claude.nix) follow this one lock entry; a skill upstream dropped
      # fails the build, so nothing is committed.
      papershop-bump() {
        ( cd "$HOME/nixos-config" && nix flake update papershop ) || return 1
        sudo -n /run/current-system/sw/bin/nixos-rebuild switch --flake "$HOME/nixos-config#z840" || return 1
        git -C "$HOME/nixos-config" commit -m "claude: bump papershop to latest" flake.lock
      }

      # ── codex-bump: pull the newest Codex CLI ───────────────────────
      # Looks up the latest GitHub release, prefetches the x86_64 musl
      # bundle, rewrites version + hash in pkgs/codex.nix, rebuilds, and
      # commits only if the build succeeded.
      codex-bump() {
        local repo="$HOME/nixos-config" f="$HOME/nixos-config/pkgs/codex.nix" tag ver hash
        tag=$(curl -fsSL https://api.github.com/repos/openai/codex/releases/latest | jq -r .tag_name) || return 1
        ver=''${tag#rust-v}
        if grep -q "version = \"$ver\"" "$f"; then echo "codex already at $ver"; return 0; fi
        hash=$(nix store prefetch-file --json \
          "https://github.com/openai/codex/releases/download/$tag/codex-package-x86_64-unknown-linux-musl.tar.zst" \
          | jq -r .hash) || return 1
        sed -i -e "s|version = \".*\";|version = \"$ver\";|" \
               -e "s|hash = \"sha256-.*\";|hash = \"$hash\";|" "$f"
        nh os switch || return 1
        git -C "$repo" commit -m "codex: bump to $ver" pkgs/codex.nix
      }

      # ── atuin-bump: pull the newest Atuin ───────────────────────────
      # Same shape as codex-bump, for pkgs/atuin.nix's static musl build.
      atuin-bump() {
        local repo="$HOME/nixos-config" f="$HOME/nixos-config/pkgs/atuin.nix" tag ver hash
        tag=$(curl -fsSL https://api.github.com/repos/atuinsh/atuin/releases/latest | jq -r .tag_name) || return 1
        ver=''${tag#v}
        if grep -q "version = \"$ver\"" "$f"; then echo "atuin already at $ver"; return 0; fi
        hash=$(nix store prefetch-file --json \
          "https://github.com/atuinsh/atuin/releases/download/$tag/atuin-x86_64-unknown-linux-musl.tar.gz" \
          | jq -r .hash) || return 1
        sed -i -e "s|version = \".*\";|version = \"$ver\";|" \
               -e "s|hash = \"sha256-.*\";|hash = \"$hash\";|" "$f"
        # The sync server follows the client's version; only its hash moves.
        hash=$(nix store prefetch-file --json \
          "https://github.com/atuinsh/atuin/releases/download/$tag/atuin-server-x86_64-unknown-linux-musl.tar.gz" \
          | jq -r .hash) || return 1
        sed -i "s|hash = \"sha256-.*\";|hash = \"$hash\";|" "$repo/pkgs/atuin-server.nix"
        nh os switch || return 1
        git -C "$repo" commit -m "atuin: bump to $ver" pkgs/atuin.nix pkgs/atuin-server.nix
      }
    '';
  };

  programs.starship = {
    enable = true;
    enableZshIntegration = true;
    settings = builtins.fromTOML (builtins.readFile ./starship.toml);
  };

  programs.zoxide = {
    enable = true;
    enableZshIntegration = true;
  };

  # Shell history plus every agent's threads (Claude Code, Codex), searchable
  # with `atuin resume` and over MCP. The daemon captures threads by reading
  # the agents' transcript files; home-manager runs it as a socket-activated
  # user service that is also wanted by default.target, so with lingering it
  # is up from boot. The MCP entry lives in the mutable ~/.claude.json
  # (`claude mcp add -s user atuin -- atuin mcp`): programs.claude-code can
  # only add MCP servers by wrapping its package, which is null here.
  programs.atuin = {
    enable = true;
    enableZshIntegration = true;
    flags = [ "--disable-up-arrow" ];
    daemon.enable = true;
    settings = {
      # The daemon's in-memory index; `atuin setup --daemon` sets the same.
      search_mode = "daemon-fuzzy";
      threads.enabled = true;
      # The systemd socket is %t/atuin.sock, and atuin finds it through
      # $XDG_RUNTIME_DIR, which Tailscale SSH and Rex panes leave unset; without
      # this, `atuin resume` and `atuin mcp` there report "Daemon is not
      # running". 1000 is the auto-assigned uid of patrikpersson.
      daemon.socket_path = "/run/user/1000/atuin.sock";
      # The sync server on this same box (services.atuin in hosts/z840), shared
      # with the Mac. The login is a one-time `atuin login` with the Mac's key.
      sync_address = "http://127.0.0.1:8888";
      filter_mode = "directory";
      filter_mode_shell_up_key_binding = "global";
      keymap_mode = "vim-insert";
      keymap_cursor = {
        vim_insert = "blink-bar";
        vim_normal = "steady-block";
      };
      style = "compact";
      inline_height = 40;
      enter_accept = true;
      secrets_filter = true;
      history_filter = [
        "^export .*="
        "^source "
      ];
    };
  };

  programs.carapace = {
    enable = true;
    enableZshIntegration = true;
  };

  programs.direnv = {
    enable = true;
    nix-direnv.enable = true;
    config.global.hide_env_diff = true;
  };

  programs.yazi = {
    enable = true;
    enableZshIntegration = true;
  };

  programs.btop.enable = true;

  programs.tmux.enable = true;

  # User-side cgroup memory/OOM/CPU bulkheads + hermetic NixOS environment for
  # `t3code.service` and `rex.service` (paired with hosts/z840/resources.nix and
  # hosts/z840/t3code.nix). `t3` itself owns ~/.config/systemd/user/t3code.service
  # so `t3 update` can rewrite ExecStart cleanly; Home Manager owns the drop-ins
  # alongside it so NixOS paths, nix-ld, cpuset pinning, BLAS/OMP defaults, and
  # OOM protection survive every `t3 update` and `nixos-rebuild switch`.
  xdg.configFile = {
    "systemd/user.conf.d/90-t3code-protect.conf".text = ''
      [Manager]
      DefaultOOMScoreAdjust=200
      DefaultEnvironment="OPENBLAS_NUM_THREADS=1" "MKL_NUM_THREADS=1" "VECLIB_MAXIMUM_THREADS=1" "NUMEXPR_NUM_THREADS=4" "OMP_NUM_THREADS=4" "OMP_WAIT_POLICY=PASSIVE" "LOKY_MAX_CPU_COUNT=4"
    '';
    "systemd/user/app.slice.d/90-t3code-protect.conf".text = ''
      [Slice]
      MemoryLow=1536M
    '';
    "systemd/user/app-t3code.slice.d/90-cpu-isolation.conf".text = ''
      [Slice]
      # Keep physical cores 0-1 (logical CPUs 0-1,20-21) free for interactive.slice
      # and t3code.service (which lives directly in app.slice, not app-t3code.slice).
      AllowedCPUs=2-19,22-39
    '';
    "systemd/user/init.scope.d/90-t3code-protect.conf".text = ''
      [Scope]
      MemoryLow=256M
    '';
    "systemd/user/rex.service.d/90-oom-protect.conf".text = ''
      [Service]
      OOMScoreAdjust=-500
      CPUWeight=20
      IOWeight=20
      AllowedCPUs=2-19,22-39
      Environment="OPENBLAS_NUM_THREADS=1"
      Environment="MKL_NUM_THREADS=1"
      Environment="VECLIB_MAXIMUM_THREADS=1"
      Environment="NUMEXPR_NUM_THREADS=4"
      Environment="OMP_NUM_THREADS=4"
      Environment="OMP_WAIT_POLICY=PASSIVE"
      Environment="LOKY_MAX_CPU_COUNT=4"
      Environment="WORKLOG_GEMINI_KEY_CMD=worklog-gemini-key"
    '';
    "systemd/user/t3code.service.d/90-t3code-protect.conf".text = ''
      [Service]
      Nice=-5
      OOMScoreAdjust=-900
      Environment="TMPDIR=/tank/work/tmp"
      Environment="CLAUDE_CODE_TMPDIR=/tank/work/tmp"
      Environment="SHELL=/run/current-system/sw/bin/zsh"
      Environment="PATH=/home/patrikpersson/.local/bin:/run/wrappers/bin:/home/patrikpersson/.nix-profile/bin:/etc/profiles/per-user/patrikpersson/bin:/run/current-system/sw/bin"
      Environment="NIX_LD=/run/current-system/sw/share/nix-ld/lib/ld.so"
      Environment="NIX_LD_LIBRARY_PATH=/run/current-system/sw/share/nix-ld/lib"
      Environment="CHROME_PATH=${pkgs.chromium}/bin/chromium"
      Environment="AGENT_BROWSER_EXECUTABLE_PATH=${pkgs.chromium}/bin/chromium"
      Environment="AGENT_BROWSER_IDLE_TIMEOUT_MS=300000"
      Environment="STUDIO_BROWSER=${pkgs.unstable.playwright-driver.passthru.components.chromium-headless-shell}/chrome-headless-shell-linux64/chrome-headless-shell"
      Environment="OPENBLAS_NUM_THREADS=1"
      Environment="MKL_NUM_THREADS=1"
      Environment="VECLIB_MAXIMUM_THREADS=1"
      Environment="NUMEXPR_NUM_THREADS=4"
      Environment="OMP_NUM_THREADS=4"
      Environment="OMP_WAIT_POLICY=PASSIVE"
      Environment="LOKY_MAX_CPU_COUNT=4"
      Environment="WORKLOG_GEMINI_KEY_CMD=worklog-gemini-key"
    '';
  };

  home.sessionVariables = {
    # rex.service owns the Rex socket. Without this, a client that connects
    # while the unit is down (the Mac app reconnecting over ssh, mid-rebuild)
    # autostarts its own server outside systemd, which takes the socket and
    # leaves rex.service failing "endpoint is already in use" every 5 s.
    # On 2026-11-21 that went on for three days. .zshenv loads this, so
    # it also reaches the non-interactive shell Tailscale SSH runs.
    REX_AUTOSTART = "0";
    CARAPACE_BRIDGES = "zsh,fish,bash,inshellisense";
    # agent-browser's `install` downloads a Chrome-for-Testing binary that
    # won't run on NixOS (no FHS dynamic linker); point it at nix chromium.
    AGENT_BROWSER_EXECUTABLE_PATH = "${pkgs.chromium}/bin/chromium";
    AGENT_BROWSER_IDLE_TIMEOUT_MS = "300000";
    # Studio renders with Chrome's headless shell when it finds one: the same
    # frames as full Chromium, about a fifth faster and lighter per worker.
    # Its own download won't run on NixOS, so hand it the Nix build.
    STUDIO_BROWSER = "${pkgs.unstable.playwright-driver.passthru.components.chromium-headless-shell}/chrome-headless-shell-linux64/chrome-headless-shell";
    WORKLOG_GEMINI_KEY_CMD = "worklog-gemini-key";
  };

  home.packages = with pkgs; [
    (pkgs.callPackage ../../pkgs/grok-x { })
    (writeTextFile {
      name = "atuin-recall";
      destination = "/bin/atuin-recall";
      executable = true;
      text = "#!${python314}/bin/python3.14 -I\n" + builtins.readFile ./atuin-recall/recall.py;
      checkPhase = ''
        ${python314}/bin/python3.14 -I ${./atuin-recall/test.py} "$target"
      '';
    })
    (pkgs.writeShellApplication {
      name = "tfind";
      runtimeInputs = [
        (pkgs.unstable.python314.withPackages (ps: [ ps.numpy ps.snowballstemmer ]))
        pkgs.ripgrep
      ];
      text = ''
        export TMPDIR="''${TMPDIR:-/tank/work/tmp}"
        export FIND_STORE="''${FIND_STORE:-/tank/work/scratch/transcripts/find-store}"
        export FIND_SPEAKERS="''${FIND_SPEAKERS:-$HOME/.local/share/transcripts/t3-speakers.sqlite}"
        export FIND_USAGE_LOG="''${FIND_USAGE_LOG:-$HOME/.local/share/transcripts/tfind-usage.jsonl}"
        exec python3.14 -IB /home/patrikpersson/Code/transcripts/retrieval/find/cli.py "$@"
      '';
    })
    (pkgs.writeShellApplication {
      name = "t3-speaker-capture";
      runtimeInputs = [ pkgs.python314 ];
      text = ''
        export TMPDIR="''${TMPDIR:-/tank/work/tmp}"
        exec python3.14 -IB /home/patrikpersson/Code/transcripts/retrieval/find/speaker_capture.py "$@"
      '';
    })
    ripgrep
    fd
    bat
    eza
    jq
    nerd-fonts.jetbrains-mono
    sops
    ssh-to-age
    (pkgs.writeShellApplication {
      name = "worklog-gemini-key";
      runtimeInputs = [ pkgs.sops ];
      text = ''
        exec sops -d --extract '["GEMINI_API_KEY"]' /home/patrikpersson/Code/football-analytics/secrets/personal/env.enc.yaml
      '';
    })
    unstable.agent-browser
    chromium
    xvfb-run
    antigravity-cli
    # Media tooling for Studio film work run by agents outside Studio's own env
    # (tools/*.py, make-clips.sh): python with numpy + Pillow, ffmpeg, sox.
    (python3.withPackages (ps: [ ps.numpy ps.pillow ]))
    ffmpeg
    sox
    # Google Colab CLI via uv + gcloud ADC (headless host has no unlocked OS
    # keyring for oauth2 token storage). One-time login:
    # gcloud auth application-default login --no-launch-browser --scopes=...
    uv
    google-cloud-sdk
    (pkgs.writeShellApplication {
      name = "colab";
      runtimeInputs = [ pkgs.uv ];
      text = ''
        export SSL_CERT_FILE="''${SSL_CERT_FILE:-${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt}"
        if [ "$#" -eq 0 ]; then
          exec uv tool run --from google-colab-cli colab
        fi
        for arg in "$@"; do
          case "$arg" in
            --) break ;;
            --auth|--auth=*)
              exec uv tool run --from google-colab-cli colab "$@"
              ;;
          esac
        done
        exec uv tool run --from google-colab-cli colab --auth=adc "$@"
      '';
    })
  ];
}
