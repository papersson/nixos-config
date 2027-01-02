{ config, pkgs, lib, ... }:

let
  # Antigravity silently cuts an instruction file at 24,000 bytes, so a longer one fails the build here.
  rulesText = builtins.readFile ./claude/CLAUDE.t14.md
    + "\n"
    + builtins.readFile ./claude/CLAUDE.common.md;
  globalRules =
    assert lib.assertMsg (builtins.stringLength rulesText <= 20000)
      "the shared AGENTS.md is ${toString (builtins.stringLength rulesText)} bytes; keep it under 20,000 and move detail to claude/reference/";
    assert lib.assertMsg (lib.hasSuffix "End of the shared rules: global-rules-complete\n" rulesText) "the shared AGENTS.md must end with its end marker";
    pkgs.writeText "AGENTS.md" rulesText;
in
{
  imports = [ ./palette.nix ./nvim.nix ./hyprland.nix ./theming.nix ./desktop-shell.nix ./claude.nix ./codex.nix ./labjob.nix ];

  home.username = "patrikpersson";
  home.homeDirectory = "/home/patrikpersson";
  home.stateVersion = "25.11";

  # Share the concatenated t14 + common rules across Claude Code, Codex, and Antigravity.
  programs.claude-code.memory.source = globalRules;
  home.file.".agents/AGENTS.md".source = globalRules;
  home.file.".codex/AGENTS.md".source = globalRules;
  home.file.".gemini/GEMINI.md".source = globalRules;

  # SSH private key materialised from sops-encrypted secrets/t14.yaml.
  # The user's age key (~/.config/sops/age/keys.txt, derived from this
  # same SSH key via ssh-to-age) is the decryption key. Bootstrap chicken-
  # and-egg: the first key is generated imperatively, then encoded into
  # the YAML — subsequent rotations go via `sops secrets/t14.yaml`.
  sops = {
    age.keyFile = "${config.home.homeDirectory}/.config/sops/age/keys.txt";
    defaultSopsFile = ../../secrets/t14.yaml;
    secrets."ssh/id_ed25519_persson" = {
      path = "${config.home.homeDirectory}/.ssh/id_ed25519";
      mode = "0600";
    };
  };

  programs.git = {
    enable = true;
    settings = {
      user.name = "Patrik Persson";
      user.email = "patrikcpersson@gmail.com";
      init.defaultBranch = "main";
      pull.rebase = true;
    };
  };

  programs.ssh = {
    enable = true;
    matchBlocks.server = {
      hostname = "192.168.1.10";
      user = "patrikpersson";
    };
  };

  # Google Chrome as the daily driver across carbon, t14, and Pixel 10 Pro:
  # native vertical tabs (Chrome 147+), first-class 1Password Polkit/passkey
  # integration, and Chrome 144+ opt-in live remote debugging for agents.
  programs.chromium = {
    enable = true;
    package = pkgs.google-chrome;
    commandLineArgs = [
      "--ozone-platform-hint=auto"
      "--enable-features=WaylandWindowDecorations"
    ];
    extensions = [
      { id = "aeblfdkhhhdcdjpifhhbdiojplfjncoa"; } # 1Password
      { id = "ddkjiahejlhfcafbddmgiahcphecmpfh"; } # uBlock Origin Lite
    ];
  };
  xdg.mimeApps.defaultApplications = {
    "text/html" = "google-chrome.desktop";
    "x-scheme-handler/http" = "google-chrome.desktop";
    "x-scheme-handler/https" = "google-chrome.desktop";
    "x-scheme-handler/about" = "google-chrome.desktop";
    "x-scheme-handler/unknown" = "google-chrome.desktop";
  };

  programs.ghostty = {
    enable = true;
    enableZshIntegration = true;
    installBatSyntax = true;
    settings = {
      # Translucent terminal: 85% opacity over Hyprland's existing
      # `decoration.blur.enabled` (hyprland.nix) produces a glassy effect
      # — the wallpaper smears through behind text without making it
      # unreadable. Drop lower (0.7) if you want it more transparent.
      background-opacity = 0.85;
      window-padding-balance = true;
      theme = "Catppuccin Mocha";
      window-padding-x = 10;
      window-padding-y = 10;
      keybind = [
        # Navigate between splits
        "ctrl+h=goto_split:left"
        "ctrl+j=goto_split:bottom"
        "ctrl+k=goto_split:top"
        "ctrl+l=goto_split:right"
        # Create splits: ctrl+- (horizontal divider), ctrl+| (vertical divider)
        "ctrl+shift+minus=new_split:down"
        "ctrl+shift+backslash=new_split:right"
        # Close the focused split. Linux has no default close_surface bind;
        # falls through to closing the tab/window when it's the last surface.
        "ctrl+shift+w=close_surface"
        "shift+enter=text:\\n"
        "global:ctrl+grave_accent=toggle_quick_terminal"
      ];
      cursor-style = "block";
      cursor-style-blink = false;
      mouse-hide-while-typing = true;
      # G502 wheel emits high-res sub-events per detent; default 3.0
      # multiplies into ~20 lines/notch. 1.0 brings it back to sane.
      mouse-scroll-multiplier = 1.0;
      shell-integration-features = "no-cursor";
      copy-on-select = true;
      window-inherit-working-directory = true;
      font-family = "JetBrainsMono Nerd Font Mono";
      font-thicken = true;
      adjust-cell-height = "25%";
    };
  };

  programs.zsh = {
    enable = true;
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
      # Nix flake refs contain `#`, which EXTENDED_GLOB treats as a glob
      # quantifier — zsh fails with "no matches found" before the tool
      # even runs. `noglob` disables globbing for the command's args.
      nix = "noglob nix";
      "nixos-rebuild" = "noglob nixos-rebuild";
      "nix-shell" = "noglob nix-shell";
      # Trailing space makes zsh expand the next word as an alias too,
      # so `sudo nixos-rebuild …` picks up the noglob alias above.
      sudo = "sudo ";
    };

    # zsh options + keybinds not covered by HM's typed options.
    initContent = ''
      # rm/cp/mv ask before overwriting or deleting, but only when somebody
      # can answer. Agents' shells have no terminal, so the question would
      # hang the command. Not in shellAliases, which can't be conditional.
      if [[ -t 0 ]]; then
        alias rm='rm -i' cp='cp -i' mv='mv -i'
      fi

      # ── Options ─────────────────────────────────────────────────────
      setopt AUTO_CD AUTO_PUSHD PUSHD_IGNORE_DUPS CORRECT EXTENDED_GLOB NO_BEEP
      setopt HIST_REDUCE_BLANKS INC_APPEND_HISTORY

      # ── Vi-mode timing ──────────────────────────────────────────────
      # 400ms default escape delay feels sluggish in vicmd mode.
      KEYTIMEOUT=1

      # ── Keybinds: prefix-search history with j/k in vicmd ───────────
      bindkey -M vicmd 'k' history-beginning-search-backward
      bindkey -M vicmd 'j' history-beginning-search-forward
      # Arrow keys / Ctrl-p/n: prefix-based history search
      bindkey '^[[A' history-beginning-search-backward
      bindkey '^[[B' history-beginning-search-forward
      bindkey '^P'   history-beginning-search-backward
      bindkey '^N'   history-beginning-search-forward
      # Readline-style line kills
      bindkey '^U' backward-kill-line
      bindkey '^K' kill-line

      # ── Completion cache ────────────────────────────────────────────
      zstyle ':completion:*' use-cache on
      zstyle ':completion:*' cache-path ~/.zsh/cache

      # ── claude-bump: pull the newest Claude Code ────────────────────
      # Re-locks the nix-claude-code input (auto-bumps hourly upstream to
      # Anthropic's latest release), rebuilds, then commits the lock only
      # if the build succeeded — so a broken bump never lands in git.
      # Subshell keeps the flake `cd` from leaking into the interactive cwd.
      claude-bump() {
        ( cd /etc/nixos && nix flake update nix-claude-code ) || return 1
        nh os switch || return 1
        git -C /etc/nixos commit -m "claude: bump nix-claude-code to latest" flake.lock
      }

      # ── papershop-bump: pull the newest papershop skills ────────────
      # Same shape as claude-bump. Wired skills (papershopSkills in
      # claude.nix) follow this one lock entry; a skill upstream dropped
      # fails the build, so nothing is committed.
      papershop-bump() {
        ( cd /etc/nixos && nix flake update papershop ) || return 1
        nh os switch || return 1
        git -C /etc/nixos commit -m "claude: bump papershop to latest" flake.lock
      }

      # ── codex-bump: pull the newest Codex CLI ───────────────────────
      # Looks up the latest GitHub release, prefetches the x86_64 musl
      # bundle, rewrites version + hash in pkgs/codex.nix, rebuilds, and
      # commits only if the build succeeded.
      codex-bump() {
        local repo=/etc/nixos f=/etc/nixos/pkgs/codex.nix tag ver hash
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

  programs.atuin = {
    enable = true;
    enableZshIntegration = true;
    # `--disable-up-arrow` keeps the existing prefix-search behaviour on
    # arrow keys (configured in programs.zsh.initContent). Ctrl-R still
    # opens the atuin fuzzy picker.
    flags = [ "--disable-up-arrow" ];
    settings = {
      search_mode = "fuzzy";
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

  # direnv + nix-direnv: per-project devShells activate transparently
  # on `cd`. nix-direnv caches the shell so re-entry is instant and
  # the cached derivation is held as a GC root (which nh clean knows
  # how to reap). hide_env_diff suppresses the noisy "export +FOO -BAR"
  # printout on each cd.
  programs.direnv = {
    enable = true;
    nix-direnv.enable = true;
    config.global.hide_env_diff = true;
  };

  # TUI file manager. enableZshIntegration installs the `y` shell wrapper
  # that exits yazi back into zsh at whatever directory you navigated to.
  programs.yazi = {
    enable = true;
    enableZshIntegration = true;
  };

  # TUI system monitor — top/htop replacement.
  programs.btop.enable = true;

  # PDF reader for textbooks/papers: keyboard-driven, per-file position
  # memory, marks, highlights, and "portals" that follow figure/theorem
  # references into a side view. Wayland-native (Qt).
  programs.sioyek.enable = true;
  xdg.mimeApps.defaultApplications."application/pdf" = "sioyek.desktop";

  # Fall back to other completers when carapace lacks a native one.
  home.sessionVariables = {
    BROWSER = "google-chrome-stable";
    CARAPACE_BRIDGES = "zsh,fish,bash,inshellisense";
    # agent-browser's `install` downloads a Chrome-for-Testing binary that
    # won't run on NixOS (no FHS dynamic linker); point it at nix chromium.
    AGENT_BROWSER_EXECUTABLE_PATH = "${pkgs.chromium}/bin/chromium";
    AGENT_BROWSER_IDLE_TIMEOUT_MS = "300000";
  };

  home.packages = with pkgs; [
    ripgrep
    fd
    bat
    eza
    jq
    nerd-fonts.jetbrains-mono
    sops
    tmux
    unstable.agent-browser
    chromium
  ];
}
