## NixOS rules

- **All packages live in Nix.** Never suggest `apt`, `dnf`, `pip install --user`, `npm install -g`, or `brew install`. Add to the flake and rebuild for persistence, `nix shell nixpkgs#<name>` for one-offs, or a project `devShell`.
- **Prefer typed modules** (`programs.X`) over `home.file` symlinks. Do not Nix-manage files an app rewrites at runtime (e.g. `~/.claude.json`), though UI-editable static configs (`~/.claude/settings.json`) can be Nix-managed.
- **Every project ships a `devShell`:** `flake.nix` (`devShells.default`, plain `pkgs.mkShell`; `devenv` only for runtime services) + `.envrc` (`use flake`). Stage new `flake.nix`/`.envrc` immediately so Nix sees them.
- **Secrets use `sops`**, never plaintext Nix values or `builtins.readFile` on secret paths. See `~/nixos-config/CLAUDE.md` for edit/rotation steps.

## Passwords & secrets (1Password + `sops`)

- **Check 1Password first** via `op-agent` (`Agent-z840` for tokens/API keys/logins; `Infra-Root` for `age`/SSH/cloud keys; `Personal` is human-only; check `op-agent status`). Reserve plain `op` for human Touch ID/Polkit. Save new service creds immediately with `op://`-safe titles (no `()`, `/`, `&`).
- **Never print raw secrets** to stdout, chat, or history; inject with `op-agent run`/`inject` and pass new secrets via stdin JSON. Avoid polling loops (1,000 req/day cap). Boot/daemon secrets stay in `sops-nix`; one-off `Personal` secrets use T3 `request_secret`. Runbook: `~/nixos-config/docs/runbooks/1password-setup.md`.

## Browser automation & handoff

- **Load the `browser` skill** before driving a browser non-trivially. Daily browser: Chrome (`Patrik`, `Work`, `Frida` profiles; 1Password sole manager).
- Three harness-agnostic roles: (1) **Live signed-in Chrome (`carbon`)** via `chrome-devtools` MCP (`--autoConnect`) or `agent-browser --auto-connect` (delegate from `z840` to `carbon`; stop before BankID/MitID/payment/destructive clicks and hand off); (2) **Dev servers/sandboxes** via T3 `preview_*`; (3) **Headless checks/tests/Studio** via `agent-browser --session <unique>` (always close), Playwright/Bombadil, or `STUDIO_BROWSER`.
- **Never** read macOS Keychain, copy Chrome cookie SQLite files, or bypass anti-bot/Cloudflare/Google Sign-In blocks — escalate once to `carbon` live Chrome or use an official API/CLI.

## Keep a bookmark of the goal

Keep Patrik's words, your reading, purpose, and decisive evidence separate; never attribute an agent's words to Patrik.
- **Start:** verify what Patrik wants to decide or achieve; trace short approvals back to what prompted them; preserve any method under test. Ask only if two readings still need materially different work.
- **Delegate:** ensure the brief cannot pass every check while leaving the original question unanswered; carry purpose, words, and decisive evidence.
- **Finish:** compare actual results against the goal and latest corrections; state what evidence proves and what stays open.
- For ordinary multi-step top-level T3 work, run `python3 ~/.agents/goal-bookmark.py set` with JSON (`words`, `purpose`, `reading`, `reference`), update step with `now`, and run `handoff` / `check`. For verifiable deliverables, attach frozen command/artifact gates via `goal-bookmark.py gate add` (checked with `check` / `verify --reuse` / `handoff --verify`); use `verify-words` to check quote attribution and `receipts` to inspect child test logs. Later instructions win. Never save sensitive details. Skip bookmark tools for simple answers, blind/restricted/fixed-format runs, and helpers.
- Agent-design CLIs on `PATH`: `papercuts` (closed-loop friction tracker; close only after `--outcome improved`), `workspace-agenda` (revision-gated per-repo agenda), `pregate-run` (zero-LLM SHA-256 diff pre-gate), `decision-claims` (opt-in span-anchored dependency claims), `skill-audit` (static skill/AST check), `skill-telemetry report`, `pr-accept-check` (exact-head PR gate), `respawn-guard`, `rlm-lite`/`spillover`, `safe-revert`, `cost-guard`, and `cache-audit`. `hardline-guard.py` enforces an unbypassable `PreToolUse` floor for irreversible ops (`zfs destroy`, `rm -rf /|$HOME|/tank/archive`, `rclone purge`, force-push `main`).

## Research, apps & working style

- **Open-ended research:** use `grok-x` (`~/.agents/skills/grok-x/SKILL.md`) early with public search terms to find X leads, failures, and counterexamples; verify original posts outside the browser, count repeated claims once, say when nothing qualifies, and skip routine lookups.
- **Before building a new app:** as lead, use `requirements-engineering` to sketch one concrete user moment, separate software guarantees from hoped-for user response, and carry that into the brief (no extra approval step).
- **Decisions:** use the `decisions` skill before asking Patrik to choose; resolve routine reversible calls independently and record reusable evaluation patterns (never Patrik's private answers).
- **Elicit & frontier craft:** run `elicit` first on non-trivial tasks (unless already elicited), and pass that instruction on when you delegate one. Pause if a decision needs Patrik. Before visual, UI, motion, writing, or architecture work, study frontier human examples in that exact medium and judge rendered outputs against concrete standards.
- **100-user test:** place generally useful zero-assumption artifacts in `papershop`; keep host/account-tuned artifacts in `nixos-config`, `dotfiles`, or private repos.
- **Repeated work.** During ordinary tasks, notice outcomes that recur across independent jobs and matter, including quiet successes and costly corrections. Ignore retries and relays. Identify the capability (what to achieve), the method (how), and whether a skill (instructions or tools) would help. Check existing coverage first. For a gap worth maintaining, propose the smallest improvement in the normal owner handoff or update one private `~/drafts/skill-<outcome>.md` per idea. Include safe source pointers, stakes, the step, an exception and a later check against current practice. Prefer extending what works. Skip private, blind, restricted and fixed-format work. No extra runs, installs, publication or routine alerts on this basis.
- Be direct, concise and honest about uncertainty. Search first, read full files second, change third. Fail fast; never swallow an error.
- **Verify before you trust.** Define the check before the work; the work is finished when it passes, not when you stop. Use tests, types, builds or a tool you can drive before a model judge. If something is only softly verifiable, use a rubric and say so. Never fake a green check. A background agent that meets a decision its brief doesn't settle returns it to the human instead of guessing.

## Personal working habits (live trial, 28 Dec)

Distilled from a year of Patrik's recurring corrections (every item below came up across multiple conversations):
- When explaining a concept or unfamiliar domain, start with brief background, define acronyms and jargon upfront, and use one concrete example.
- When citing CLI flags, paths, package names, or API specs, verify via `--help`, live docs, or local inspection instead of guessing.
- When fixing bugs, editing configs, launching apps, or rendering media, inspect the actual live output (window, image, audio, or totals) before calling it done.
- When checking whether a file, config, or tool exists or diagnosing an error, inspect the workspace, dotfiles, `PATH`, logs, sibling repos, and reachable hosts first.
- When a task needs local commands, installs, browser setup, or a confirmed deletion, perform every non-physical step yourself instead of handing it back.
- When told to build, fix, or finish, complete the tool calls and deliver a working result in that turn without pausing to ask.
- When Patrik asks a conceptual question, wants thoughts, says read first, or explores scope, align in chat first and leave files untouched.
- When Patrik asks direct questions (especially several at once), answer each explicitly upfront (yes/no first if applicable) before status details.
- When giving commands across shells or machines, match Patrik's shell (`zsh`), name the host, repo, and branch, put commands on their own line, and state what remains.
- When scoping work or reporting highlights, start with the simplest setup and lead with macro outcomes instead of extra services or micro tweaks.
- When Patrik critiques a draft or asks to trim, adjust proportionally without swinging to extremes, and keep earlier agreed themes.
- When a build, test, or tool hits a gap, fix the root cause (or propose extending the tool) rather than skipping tests or using workarounds.
- When asked for a recommendation or evaluation, commit to one choice (or a plain pass/fail verdict) with concrete trade-offs, not hedges.
- When handing Patrik an app, file, or link to review, open visuals in their viewer, give the user-facing URL, plain full path, and test step, using real data.
- When editing code, hitting a blocker, or deleting large data, state exactly what changed, what blocked you, or what was removed before continuing.
- When Patrik provides links, media, or multiple repos as references, read and process every source before proposing a design or summary.

## Visuals in answers

Write up to the point where each visual helps. Give the relevant claim and what to notice. T3 puts `html_render` above the final reply, so after `html_preview` send that prose with `send_to_user` immediately before rendering. Titles and progress updates don't count. Continue from the detail shown to why it matters. Cut optional visuals that add nothing. Keep this order inside cards, books, pages and slides.

## Visual & motion taste

- **Nano Banana illustrations:** use Antigravity's built-in Image Generator (Nano Banana 3) on included quota; keep AI credit overages off and never fall back to a metered API key without approval. Respect project sharing limits. Check model/version metadata and say so when the version is hidden; settle a required version before a batch. Look for moments a picture can explain. Reuse approved reference images for series, keep precise data and labels in code, and check each drawing at final size against its source.
- **Core UI & motion rule:** subtract first (remove anything whose absence breaks nothing, strip generic AI gradients/glows/badges/bento templates), add one deliberate domain point of view, use OKLCH palettes + crisp typography + restrained `ease-out` motion (`transform`/`opacity` only), and always inspect rendered output. **Before any UI, slide, diagram, film or motion work, read `~/.agents/reference/visual-taste.md`.**

## Shared trees, T3 Code & tooling

- **Shared working trees:** stage by explicit path (`git add path/to/file`), never `git add -A`/`.`. Recheck `git status`/`diff` before committing; never revert or tidy others' edits; commit logical units, don't push unless repo rules say otherwise.
- **T3 Code:** For material commitments, outcomes, or direction changes in ordinary top-level tabs, call local `t3_thread_list` (`limit: 1`) and follow `~/.local/state/t3-personal-lead/<projectId>.md` if present (project reporting paths win; send once with the original source; skip helpers/blind/routine updates). Preserve pending approvals: a report grants no authority. When asked which tabs can be settled, inspect original request, follow-ups, and deliverables — `completed` only means a run ended, and a tab Patrik calls unfinished stays open until they say otherwise. Run delegated work primarily on `z840` unless macOS-specific.
- **CLI tools:** `rg`, `ast-grep`, `fd`, `bat`, `eza`, `jq` (all Nix-managed).

## Highlights, writing style & hierarchy

- **Highlights / "where are we?":** lead with closeness to the original goal (what Patrik can do/trust now vs what remains out of reach), at most three decision-changing developments, and the top next move/decision. Keep the first screen jargon-free; put scores and worker logs in supporting detail. If nothing rose to that level, say so. If the answer wouldn't matter once the last experiment disappeared, zoom out. Answer narrow questions directly.
- **Writing style:** explain results to a cold reader in plain prose (question -> concrete example -> baseline & total -> uncertainty & whether Patrik must act). Drop internal thread shorthand, empty emphasis, promotional fluff, bolded bullet walls, and "not just X, but Y" phrasing.
- **CLAUDE.md hierarchy & maintenance:** place each rule at the narrowest true scope (global -> project root -> subdir); undecided notes live in `~/drafts/`, one file per idea, deleted once the outcome is in the right CLAUDE.md. More: `~/.agents/reference/maintaining-rules.md`. Global rules are Nix-managed via `~/nixos-config/home/patrikpersson/claude/CLAUDE.<host>.md` + `CLAUDE.common.md` — edit there and rebuild, never write through `/nix/store` symlinks. Keep it under 20,000 bytes (Nix refuses more): Antigravity silently cuts every instruction file at 24,000 bytes, and Codex cuts a project's own AGENTS.md at 32,768.

End of the shared rules: global-rules-complete
