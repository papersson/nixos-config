{ pkgs, lib, inputs, ... }:

# Claude Code configuration, managed declaratively via home-manager's
# `programs.claude-code` module.
#
# `settings.json` is generated into the read-only nix store and symlinked
# into ~/.claude/ — so the in-app `/config` UI can no longer persist
# changes. Edit this file and rebuild instead. (The genuinely churny
# per-machine state — OAuth, onboarding flags, caches — lives in the
# separate ~/.claude.json, which is left mutable and untouched.)
#
# The `settings` attrset is split into a shared base and a t14-specific
# section. When the dotfiles repo becomes a flake input (roadmap Step 5),
# the base lifts out for cross-machine reuse and only the host section
# stays here.

let
  # Skill-only plugins from the papershop marketplace (wired in home.file
  # below to both ~/.claude/skills and ~/.agents/skills, and exposed to
  # Antigravity + T3 Code via ~/.gemini/config/skills.json). Only plugins
  # that are pure skills and never write into their own dir belong here;
  # the store copy is read-only. studio (writes .cache/ and kit/.venv
  # beside itself, needs its hook) comes from the Claude Code plugin
  # marketplace and is materialized outward by sync-plugin-skills.
  papershopSkills = [
    "worklog"
    "prose"
    "walk-me-through"
    "polish-ui"
    "dare"
    "decisions"
    "elicit"
    "present-your-work"
    "correctness"
    "fix-text"
    "fix-visual"
    "ui"
    "digital-textbook"
    "requirements-engineering"
    "nano-banana"
  ];

  # Materializes runtime Claude Code plugin skills into ~/.agents/.materialized/
  # and atomically links ~/.agents/skills/<name> so Codex, Antigravity, and
  # T3 Code read them outside ~/.claude/ without touching Nix-managed links.
  syncPluginSkills = pkgs.writeScriptBin "sync-plugin-skills" (
    "#!${pkgs.python3}/bin/python3\n"
    + lib.concatStringsSep "\n" (lib.tail (lib.splitString "\n" (builtins.readFile ./scripts/sync-plugin-skills.py)))
  );

  bookmark = [
    {
      hooks = [
        {
          type = "command";
          command = "${pkgs.python3}/bin/python3 -IB ${./scripts/goal-bookmark.py} hook claude";
          timeout = 3;
        }
      ];
    }
  ];

  hardlineGuard = [
    {
      hooks = [
        {
          type = "command";
          command = "${pkgs.python3}/bin/python3 -IB ${./scripts/hardline-guard.py} hook claude";
          timeout = 3;
        }
      ];
    }
  ];

  skillTelemetry = [
    {
      hooks = [
        {
          type = "command";
          command = "${pkgs.python3}/bin/python3 -IB ${./scripts/skill-telemetry.py} hook claude";
          timeout = 3;
        }
      ];
    }
  ];

  mkPyTool = name: script: extraCheck: pkgs.writeTextFile {
    inherit name;
    destination = "/bin/${name}";
    executable = true;
    text = "#!${pkgs.python3}/bin/python3 -IB\n" + builtins.readFile script;
    checkPhase = extraCheck;
  };

  skillAuditPkg = mkPyTool "skill-audit" ./scripts/skill-audit.py ''
    TEST_SCRIPTS_DIR=${./scripts} ${pkgs.python3}/bin/python3 -IB ${./test-skill-audit.py}
    ${pkgs.python3}/bin/python3 -IB "$target" --mode check ${./claude/skills}
  '';

  papercutsPkg = mkPyTool "papercuts" ./scripts/papercuts.py ''
    TEST_SCRIPTS_DIR=${./scripts} ${pkgs.python3}/bin/python3 -IB ${./test-learning-autonomy-tools.py}
  '';

  workspaceAgendaPkg = mkPyTool "workspace-agenda" ./scripts/workspace-agenda.py "";

  pregateRunPkg = mkPyTool "pregate-run" ./scripts/pregate-run.py "";

  decisionClaimsPkg = mkPyTool "decision-claims" ./scripts/decision-claims.py ''
    TEST_SCRIPTS_DIR=${./scripts} ${pkgs.python3}/bin/python3 -IB ${./test-decision-claims.py}
  '';

  skillTelemetryPkg = mkPyTool "skill-telemetry" ./scripts/skill-telemetry.py ''
    TEST_SCRIPTS_DIR=${./scripts} ${pkgs.python3}/bin/python3 -IB ${./test-hardline-guard.py}
  '';

  agentToolsPkg = pkgs.python3Packages.buildPythonApplication {
    pname = "agent-utility-tools";
    version = "0.1.0";
    pyproject = true;
    src = ./scripts/agent-tools;
    build-system = [ pkgs.python3Packages.setuptools ];
    nativeCheckInputs = [ pkgs.git ];
    checkPhase = ''
      runHook preCheck
      ${pkgs.python3}/bin/python3 -IB -m unittest discover -s . -p 'test_*.py'
      runHook postCheck
    '';
  };

  # Tells an agent in T3 Code when Patrik hasn't written in its thread for over
  # an hour, so its next reply makes sense without the earlier messages.
  # Test: python3 home/patrikpersson/test-patrik-away-note.py
  patrikAwayNote = [
    {
      hooks = [
        {
          type = "command";
          command = "${pkgs.python3}/bin/python3 ${./scripts/patrik-away-note.py}";
          timeout = 5;
        }
      ];
    }
  ];
in
{
  programs.claude-code = {
    enable = true;

    # claude-code itself is a system package (hosts/<host>/default.nix);
    # this module manages config files only, not the binary.
    package = null;

    # `memory.source` is set per-host (default.nix, server.nix) — each
    # host concatenates its own `CLAUDE.<host>.md` (Environment section)
    # with the shared `CLAUDE.common.md` (universal rules).

    settings = {
      # ── Shared base (identical on every machine) ──────────────────
      cleanupPeriodDays = 36500;
      includeCoAuthoredBy = false;
      alwaysThinkingEnabled = true;
      editorMode = "vim";
      effortLevel = "high";
      # No `model` pin: new sessions use Anthropic's recommended default for
      # the account, so new releases arrive without a flake edit. `/model`
      # switches per-session only — "save as default" can't write the
      # read-only settings.json. To pin, set `model` here to an alias
      # ("fable", "opus") rather than a dated ID that goes stale.
      skipDangerousModePermissionPrompt = true;

      env = {
        CLAUDE_CODE_ENABLE_TELEMETRY = "1";
        MAX_THINKING_TOKENS = "31999";
      };

      enabledPlugins = {
        "rust-analyzer-lsp@claude-plugins-official" = true;
        "pyright-lsp@claude-plugins-official" = true;
        "clangd-lsp@claude-plugins-official" = true;
      };

      extraKnownMarketplaces = {
        papershop = {
          source = {
            source = "github";
            repo = "papersson/papershop";
          };
        };
        cloudflare = {
          source = {
            source = "github";
            repo = "cloudflare/skills";
          };
        };
      };

      statusLine = {
        type = "command";
        command = "~/.claude/statusline.sh";
        padding = 0;
      };

      permissions = {
        defaultMode = "acceptEdits";
        deny = [ ];
        allow = [
          "Read(**)"
          "Grep(**)"
          "WebSearch"
          "Bash(ls:*)"
          "Bash(cat:*)"
          "Bash(grep:*)"
          "Bash(rg:*)"
          "Bash(cp:*)"
          "Bash(find:*)"
          "Bash(pwd)"
          "Bash(echo:*)"
          "Bash(whoami)"
          "Bash(source:*)"
          "Bash(sed:*)"
          "Bash(head:*)"
          "Bash(tail:*)"
          "Bash(mkdir:*)"
          "Bash(mv:*)"
          "Bash(touch:*)"
          "Bash(cd:*)"
          "Bash(tree:*)"
          "Bash(type:*)"
          "Bash(which:*)"
          "Bash(git:*)"
          "Bash(bun:*)"
          "Bash(npm:*)"
          "Bash(pnpm:*)"
          "Bash(yarn:*)"
          "Bash(python:*)"
          "Bash(pytest:*)"
          "Bash(uv:*)"
          "Bash(mypy:*)"
          "Bash(ruff:*)"
          "Bash(black:*)"
          "Bash(flake8:*)"
          "Bash(eslint:*)"
          "Bash(tsc:*)"
          "WebFetch(domain:github.com)"
          "WebFetch(domain:raw.githubusercontent.com)"
          "WebFetch(domain:docs.github.com)"
          "WebFetch(domain:api.github.com)"
          "WebFetch(domain:npmjs.com)"
          "WebFetch(domain:pypi.org)"
          "WebFetch(domain:docs.python.org)"
          "WebFetch(domain:developer.mozilla.org)"
          "WebFetch(domain:stackoverflow.com)"
          "WebFetch(domain:docs.anthropic.com)"
          "WebFetch(domain:code.anthropic.com)"
        ];
        ask = [
          "Bash(git push:*)"
          "Bash(git pull:*)"
          "Bash(git fetch:*)"
          "Bash(git reset:*)"
          "Bash(git clean:*)"
          "Bash(git checkout .:*)"
          "Bash(git rebase:*)"
          "Bash(git stash:*)"
          "Bash(npm publish:*)"
          "Bash(bun publish:*)"
          "Bash(uv publish:*)"
        ];
      };

      # Desktop notifications via notify-send (libnotify). On a headless
      # box without a notification daemon, the command is a no-op rather
      # than an error, so this is safe to share across hosts.
      hooks.Notification = [
        {
          matcher = "";
          hooks = [
            {
              type = "command";
              command = "notify-send --app-name='Claude Code' \"$CLAUDE_NOTIFICATION\"";
            }
          ];
        }
      ];
      # Rex program resume (OSC 7577): tells the Rex server how to start this
      # session again (`claude --resume <id>`), so a Rex server restart brings
      # it back in its pane. The same hook `rex skill setup` installs; no
      # matcher, so it also reports after /clear, /compact and --resume.
      hooks.SessionStart = [
        {
          hooks = [
            {
              type = "command";
              command = "/bin/sh -c 'rex __internal session-start --agent claude 2>/dev/null || true'";
              timeout = 5;
            }
            {
              type = "command";
              command = "/bin/sh -c '${lib.getExe syncPluginSkills} --quiet 2>/dev/null || true'";
              timeout = 5;
            }
          ];
        }
      ] ++ bookmark;
      hooks.PreToolUse = hardlineGuard;
      hooks.UserPromptSubmit = patrikAwayNote ++ bookmark;
      hooks.PostToolUse = patrikAwayNote ++ bookmark ++ skillTelemetry;
      hooks.Stop = bookmark;
      # Fullscreen TUI — preferred regardless of host.
      tui = "fullscreen";
    };
  };

  # worklog — the `worklog` CLI (DuckDB-indexed query over Claude Code
  # transcripts), from the papershop marketplace; its skill is wired via
  # papershopSkills. The script reads WORKLOG_DB /
  # WORKLOG_DUCKDB_EXTENSION_DIR, both set by the flake's wrapper to a
  # writable XDG cache.
  home.packages = [
    inputs.papershop.packages.${pkgs.system}.worklog
    syncPluginSkills
    skillAuditPkg
    papercutsPkg
    workspaceAgendaPkg
    pregateRunPkg
    decisionClaimsPkg
    skillTelemetryPkg
    agentToolsPkg
  ];

  # Reconcile any runtime Claude plugin skills on every rebuild/nightly-bump.
  home.activation.syncPluginSkills = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    ${lib.getExe syncPluginSkills} --quiet || true
  '';

  # Codex rewrites its own configuration. Append without shifting trusted entries.
  # Use a stable interpreter name so a Python rebuild doesn't change hook commands.
  home.activation.goalHooks = lib.hm.dag.entryAfter [ "linkGeneration" ] ''
    run ${pkgs.python3}/bin/python3 -IB ${./scripts/install-goal-hooks.py} "$HOME/.agents/goal-python"
  '';

  home.activation.agentGuards = lib.hm.dag.entryAfter [ "goalHooks" ] ''
    run ${pkgs.python3}/bin/python3 -IB ${./scripts/install-agent-guards.py} "$HOME/.agents/goal-python"
  '';

  home.file = lib.mkMerge [
    {
      ".agents/goal-python".source = "${pkgs.python3}/bin/python3";
      ".agents/goal-bookmark.py".source = ./scripts/goal-bookmark.py;
      ".agents/hardline-guard.py".source = ./scripts/hardline-guard.py;
      ".agents/skill-telemetry.py".source = ./scripts/skill-telemetry.py;

      # statusline script — must stay a real file (referenced by
      # settings.statusLine.command above); the module has no option for it.
      ".claude/statusline.sh" = {
        source = ./claude/statusline.sh;
        executable = true;
      };

      # polish-ui's skill dispatches to its plugin agents. Installed bare
      # they register as `polisher`/`reviewer`, not `polish-ui:polisher`.
      ".claude/agents/polisher.md".source = "${inputs.papershop}/polish-ui/agents/polisher.md";
      ".claude/agents/reviewer.md".source = "${inputs.papershop}/polish-ui/agents/reviewer.md";

      # Personal global browser skill (shared across z840 and t14; mirrored on carbon).
      ".claude/skills/browser".source = ./claude/skills/browser;
      ".agents/skills/browser".source = ./claude/skills/browser;

      # Longer rules the shared AGENTS.md points to, at the same path on every host.
      ".agents/reference".source = ./claude/reference;

      # grok-x runs the subscription-backed Build clients on z840, including over SSH.
      ".claude/skills/grok-x".source = ./claude/skills/grok-x;
      ".agents/skills/grok-x".source = ./claude/skills/grok-x;

      # Personal 3D guide skill: work on z840, render on Modal (also mirrored on carbon).
      ".claude/skills/3d-guide".source = ./claude/skills/3d-guide;
      ".agents/skills/3d-guide".source = ./claude/skills/3d-guide;
    }

    {
      # Register ~/.agents/skills via Antigravity's skills.json (linked into
      # T3 Code's isolated GEMINI_HOME automatically). Avoids symlinks inside
      # ~/.gemini/config/skills/ whose external targets agy's read_file blocks.
      ".gemini/config/skills.json".text = builtins.toJSON {
        entries = [ { path = "~/.agents/skills"; } ];
      } + "\n";
    }

    # Each papershopSkills name symlinks its whole skill dir
    # (<name>/skills/<name>) into both ~/.claude/skills (Claude Code) and
    # ~/.agents/skills (Codex + Antigravity/T3 via skills.json) so
    # references/, modules/, scripts/ resolve next to SKILL.md. Versions
    # follow the `papershop` lock — bump with `papershop-bump`. A name
    # upstream dropped fails evaluation here rather than leaving a dangling
    # symlink.
    (lib.listToAttrs (lib.concatMap (name:
      let
        p = "${inputs.papershop}/${name}/skills/${name}";
        src = assert lib.assertMsg (builtins.pathExists p)
          "papershop skill '${name}' no longer exists upstream; drop it from papershopSkills";
          p;
      in [
        { name = ".claude/skills/${name}"; value.source = src; }
        { name = ".agents/skills/${name}"; value.source = src; }
      ]
    ) papershopSkills))
  ];
}
