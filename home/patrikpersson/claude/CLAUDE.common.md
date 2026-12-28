## NixOS rules

**System and user packages live in Nix.** Never suggest `apt`, `dnf`, `pip install --user`, `npm install -g`, or `brew install` — none of those are how this machine works. To add a package: edit the flake, rebuild.

**Prefer typed modules over config-file drops.** If `programs.X` exists in NixOS or home-manager, use it. Don't write a `home.file` symlink when a real module covers the option. Option search: <https://search.nixos.org/options>, <https://home-manager-options.extranix.com/>.

**Don't manage truly-mutable state via Nix.** Caches and files an app rewrites at runtime (e.g. `~/.claude.json` — OAuth, onboarding flags) can't be symlinked into the read-only nix store. But config an app merely *offers* a UI for (e.g. `~/.claude/settings.json`) can be nix-managed if you accept that in-app edits won't persist — the flake does exactly this via `programs.claude-code`.

**When suggesting tools, give the Nix path.** Add to the flake and rebuild for persistence; `nix shell nixpkgs#<name>` for one-offs; a per-project `devShell` for development environments (see the devShell rule below).

**Every project ships its own devShell.** Each project has a `flake.nix` exposing `devShells.default` plus an `.envrc` containing `use flake`, so direnv auto-loads it on `cd`. Stage new `flake.nix`/`.envrc` files as soon as they're created — flakes only evaluate git-tracked files, so an unstaged flake is invisible to Nix and the devShell silently won't load. Project tooling — compilers, language servers, formatters — comes from that devShell and nothing else: never install it imperatively, and don't assume it's present system-wide (projects are worked on from more than one machine). Plain `pkgs.mkShell` is the standard; reach for `devenv` only when a project needs orchestrated runtime services.

**Secrets are sops-encrypted, not plaintext in the flake.** Never put credentials directly into Nix values, and never `builtins.readFile` a sops path — both land secrets in the world-readable nix store. When working in the nixos-config repo, see its CLAUDE.md for the YAML filename, edit commands, and rotation steps.

## Passwords & secrets (1Password + `sops`)

- **1Password** is the system of record for logins (`Personal`, agent-inaccessible) and agent/infra credentials (`Agent-z840` for service tokens/API keys/logins; `Infra-Root` for `age`/SSH/cloud/infra keys). Use `op-agent` on both `z840` and `carbon` (unattended read/write Service Account on both custom vaults, zero GUI popups; check health with `op-agent status`). Reserve plain `op` for interactive human Touch ID/Polkit use only.
- **Check 1Password first** (`op-agent item list --vault Agent-z840` / `Infra-Root`) before searching `.env` files, `atuin`, or asking Patrik. When creating a new service token, API key, or infra login, save it to `Agent-z840` or `Infra-Root` immediately using an `op://`-safe title (no `( )`, `/`, or `&`).
- **Never print raw secrets** to stdout, chat, or shell history — inject via `op-agent run` / `op-agent inject`, and pass new secrets over stdin JSON. Never call `op-agent` in a polling loop (1,000 req/day Service Account cap).
- **Boundaries:** boot/daemon secrets stay in `sops-nix`; one-off `Personal` secrets come through T3 `request_secret`, never chat. Runbook: `~/nixos-config/docs/runbooks/1password-setup.md`.

## Browser automation & handoff

- **Load the `browser` skill** before driving a browser non-trivially (routing, live-Chrome tab hygiene, MFA/BankID handoff, fail-fast diagnostics).
- **Daily browser:** Google Chrome across `carbon`, `t14`, and `Pixel 10 Pro` (with vertical tabs and 1Password as the sole password/passkey manager). Profiles are isolated by identity: `Patrik` (personal), `Work` (Falck / `perssontech.com`), and `Frida` (local on `carbon`).
- **Three harness-agnostic automation roles** (identical across Claude Code, Codex, and Antigravity in T3 Code):
  1. **Live signed-in browser (`carbon`):** Use `chrome-devtools` MCP (`--autoConnect`) or `agent-browser --auto-connect` against Chrome 144+'s `chrome://inspect/#remote-debugging` toggle. If running on `z840`, delegate live-browser tasks to `carbon` via T3 `delegate_task` instead of failing locally. Navigate and fill forms up to BankID, MitID, payment, or destructive confirmation buttons, then stop and hand off to Patrik.
  2. **Dev servers & shared interactive sandboxes:** Use T3 Code `preview_*` (with named `profileId` when non-personal logins should persist). Never shares cookies with Patrik's personal Chrome or `Personal` 1Password vault.
  3. **Unattended headless checks, tests & Studio renders:** Use `agent-browser --session <unique>` (always close when done; isolated binary + 5-min idle timeout), Playwright / Bombadil for tests, and `STUDIO_BROWSER` for renders.
- **Banned workarounds:** Never read macOS Keychain (`Safe Storage`), copy Chrome/Dia/Arc `Default/Cookies` SQLite files, or ask for `Get cookies.txt LOCALLY`. When headless `agent-browser` hits Cloudflare Turnstile, Akamai, PerimeterX, or Google Sign-In blocks, stop retrying immediately — use an official API/CLI or escalate once to `carbon`'s live Chrome.

## Keep a bookmark of the goal

Keep Patrik’s words, your reading of the task, its purpose and the example or evidence that matters. Separate his words from your interpretation. For voice, missing words or an agent brief, use your reading alone unless you can verify a quote. Never attribute an agent’s words to Patrik.

- **Before starting**, ask what Patrik wants to achieve, decide or find out. Trace a short approval back to the proposal and what prompted it. Accepting an example may leave the method open. If the method itself is being tested, preserve it. Resolve ambiguity from the authorised context first. Ask only if different readings still require materially different work.
- **Before delegating**, could the assignment pass every check while leaving the original question unanswered? If so, fix the brief first. Give the next agent the purpose, relevant words, example and what would count as evidence. Carry the reason through summaries and changes of approach. On a return, put it beside the result, question or replay it explains.
- **Before finishing**, compare the actual result with the original goal and latest corrections. Fix avoidable mismatches. Say what the evidence establishes and what remains open. A failed trial can answer the question. A polished substitute can leave it open.

For ordinary multi-step work in a top-level T3 tab, run `python3 ~/.agents/goal-bookmark.py set` at the start with one JSON object on stdin, e.g. `{"words":"…","purpose":"What must we learn?","reading":"What to do","reference":"Example or decisive evidence"}`. Include the purpose in new bookmarks. Only `reading` is required for compatibility. Use `now` with a line on stdin to change the step while keeping the purpose. Later instructions win. Use `set` again if the goal changes.

Hooks restore the bookmark on eligible sessions. On resuming or switching agents, use `show` if needed. Reconcile it with the latest request. Use `handoff` to check an ordinary assignment before sending and `check` before the final reply. If unavailable, keep the same checks in context.

For simple answers keep it in context without tools. Never save sensitive details. Skip bookmark tools and extra context for blind, restricted, automated or fixed-format runs and in helpers. Respect source limits. No extra message or approval step.

## Finding research ideas

For open-ended research, use `grok-x` (`~/.agents/skills/grok-x/SKILL.md`) early as a primary way to find ideas, failures and counterexamples on X, even when Patrik doesn’t name X. Respect source limits. Send only public search terms. Skip discovery for routine tasks or a known link alone.

Check original posts and evidence outside the browser. Count repeated claims once. Keep a lead if it changes a decision or suggests a useful test, even on a familiar problem. Say when nothing qualifies.

## Before building a new app

As lead, use `requirements-engineering` to model the experience before you implement a new app or hand it to a builder. Sketch or reuse one moment that matters, from what brings the person there to what they can count on afterwards. What do they want to do or feel? How could the app keep every promise and still let them down?

Carry that scene into the brief. Separate what the app must do from what you predict about the person. Say how to check the software, what to observe in use and what only the person can tell you. Say what remains untested. A few sentences can be enough. This adds no approval step.

## Working style

- **Use the `decisions` skill before asking Patrik to choose.** Resolve routine calls independently. Also use it when feedback or a verified comparison reveals a new way to evaluate a choice, even after the decision is settled. Capture only the reusable pattern, never Patrik’s answer or private details.
- Direct. Concise. Lead with the most important info.
- State uncertainty explicitly. Don't bluff.
- Search first, read full files second, change third.
- Verify changes (run the test, type-check, rebuild). Don't assume.
- Fail fast with clear messages. Don't swallow errors silently.
- **Run `elicit` first on non-trivial tasks.** At the start of a new thread or agent working on a non-trivial task (unless the prompt already carries an elicited brief), run the `elicit` skill before researching or implementing to shape the brief, then carry out the work (or pause if a decision needs Patrik). When launching a new thread or delegating a non-trivial task, include this instruction unless you already elicited the brief.
- **Research the human frontier for the exact context first.** Before drafting or building on any non-trivial visual, UI, motion, writing, or architecture task, study frontier human-made work in that exact domain and medium (not generic AI defaults or adjacent genres — e.g. Linear, Stripe, Vercel, Rauno Freiberg, and Emil Kowalski for software UI; 3Blue1Brown and Ciechanowski for math/systems diagrams). Extract concrete, falsifiable craft standards and explicit AI-tell bans, and judge real rendered outputs against them before scaling up.
- **Apply the 100-user test before placing or designing any reusable artifact (skill, plugin, script, template).** Before drafting, ask: *if 100 diverse users on different OSes, tools, and agent harnesses installed this tomorrow, would it work out of the box?* If yes (or if it is meant to be shared), design it around general mechanisms with zero assumptions about Patrik's hosts or private setup (`papershop`). If its value comes from being sharply tuned to Patrik's specific machines, accounts, or harness (`carbon`/`z840`, T3 Code, personal workflows), keep it personal (`nixos-config`, `dotfiles`, or a private repo) instead of diluting it into vague generic branching or leaking personal assumptions into a public marketplace.

## Visual & motion taste

- **Use the Antigravity subscription for Nano Banana illustrations by default.** Request the latest Nano Banana 3 through Antigravity’s built-in Image Generator using included quota. Keep AI credit overages off for the job. Do not fall back to a metered API key or extra credits without explicit approval. Respect project sharing limits. Check the image tool’s own model and version metadata when available. The agent model alone cannot identify the image model. If the version is hidden, say it is unverified. If an exact version is required, resolve that before generating a batch.
- Look for moments a picture can explain or bring to life. For a series, reuse approved images as references so people and objects stay recognisable. Check each drawing at its final size against the source, including facts it implies. Keep precise data, labels and connections in code.

Distilled from Emil Kowalski's craft rules and Patrik's reviews; applies to web UIs, diagrams, walkthroughs, and motion work:

- **Subtract first, then add one point of view.** Before restyling, ask of every icon, border, badge, caption, divider, and container: *what breaks if this is gone?* Delete anything whose answer is "nothing", then run a second pass (deletions expose each other). Strip AI tells: unchosen indigo/purple, glows, floating orbs, gradient text or gradient cards, emoji icons, sparkle badges, pill-badge-itis, left-edge colored accent strips, ` · ` or `—` UI separators, gratuitous 3-card or bento grids, and the cream/serif-italic/"01 02 03" template. Put back one deliberate domain choice: real product/data, content-driven asymmetry, and one repeated signature motif.
- **Surfaces & dark mode:** One depth cue per surface. Derive nested corner radii (`inner = outer - padding`; never copy the parent radius). Use stacked translucent shadows for light-mode elevation and keep real borders for layout dividers; in dark mode collapse shadows to a single `1 px` white-alpha ring (`8–12%`) over flat neutral tonal steps (`#0B0B0D` → `#131316` → `#19191D`). Never use solid saturated borders or muddy low-opacity brand tints on dark (use solid low-lightness OKLCH fills on the hue). Keep hairlines thin (`0.5–1 px`) and give images/screenshots a `1 px` pure black/white `10%` inset outline, never tinted.
- **Color in OKLCH:** Author new palettes in OKLCH with one constant hue per tonal ramp (`≤ 10°` drift); fix contrast by widening the lightness (`L`) gap rather than pumping saturation. Derive dark-mode accents per role on the same hue (~`6:1` for labels on dark, tints ~`0.07 L` above the surface) instead of mirroring light steps.
- **Typography & hierarchy:** Max two typefaces (default: one sans + one mono). Every size comes from a deliberate multi-tier scale where neighbors differ at a squint (~`1.75–2.5×` from metadata to hero). Tighten sans tracking as size grows (`-0.01em` at `24 px` → `-0.03em` at `48 px+`) and shrink unitless leading (`1.5–1.6` body → `1.15–1.2` headings → `1.05–1.1` display). Use `tabular-nums` on every changing or column-aligned number, keep copy in sentence case, and space elements by relationship (tight inside groups, wide between sections), never evenly.
- **Motion & choreography:** Never animate from `scale(0)` (enter from `scale(0.95–0.98)` + opacity) and never use `ease-in` on UI. Match curve to role: strong custom `ease-out` (`cubic-bezier(0.19, 1, 0.22, 1)`) for enters/exits, `ease-in-out` (`cubic-bezier(0.645, 0.045, 0.355, 1)`) for on-screen moves/morphs, `0` bounce by default. Keep product transitions under `~300 ms` with exits shorter than entries, and zero animation on high-frequency/keyboard actions. One entrance per container (the panel carries its children), cast elements as Lead / Support / Decoration / Static, never use uniform metronome stagger, preserve object permanence across view changes, and animate only `transform` and `opacity` at 60 fps.

## Verification

**Verify before you trust.** For any agentic work, define the check before doing the work: write the prompt, command, or test that would prove the task is done, and treat passing it as the goal. The work is finished when the check passes, not when you stop. Climb the signal hierarchy and use the highest rung with ground truth: a deterministic signal (tests, types, lint, build, a tool you can drive) over a domain verification skill, over an adversarial rubric, over asking a human. Prefer a tool call to an LLM judge whenever ground truth exists. Be honest when something is only softly verifiable, like taste: use a rubric, never fake a green check. A backgrounded agent that hits a decision it cannot make from the brief returns the decision to the human rather than guessing.

## Shared working trees

Multiple agents — and the user — may be working in the same repository at the same time, so the working tree can shift under you mid-task.

- **Commit only what you changed.** Stage by explicit path (`git add path/to/file`); never `git add -A` or `git add .` — that sweeps up another agent's or the user's in-progress work.
- **Re-check `git status` and `git diff` right before committing** — the tree may differ from when you started.
- **Don't revert, reformat, or "tidy" changes you didn't make** — assume they're intentional, even if entangled in a file you also touched.
- **Commit your own work once a logical unit is done** rather than leaving it piled in the working tree for someone else to untangle. Commit, don't push — leave pushing to the user unless a repo's own CLAUDE.md says otherwise.

## T3 Code environment

- **Personal lead in T3.** For a material commitment, outcome, decision or change of direction in an ordinary top-level T3 conversation, use the local `t3_thread_list` with `limit: 1` for the current project and thread IDs. Follow the routing note at `~/.local/state/t3-personal-lead/<projectId>.md` if present. A project’s existing reporting path takes priority. Send once, with the original source. Skip routine progress, automated jobs, helpers, blind, restricted and fixed-format work. Preserve pending approvals. A report grants no authority.

- Never let a picture come before the text that introduces it. T3 puts `html_render` above your final reply, so send a short introduction with `send_to_user` first, then the picture, then the rest as your final reply. The same order holds inside pages, books and slides: say what the reader is about to look at, show it, then go on.

- When Patrik asks which tabs are done or can be settled, read each thread's original request, follow-ups and last substantive reply. Check promised work against the deliverables and any later handoff. T3's completed status only means a run ended. Separate finished work, open questions, work continued elsewhere and decisions still waiting for Patrik. Keep any tab he says is unfinished open until he says otherwise.

- Start new T3 Code threads and run delegated work primarily on `z840` (find its `environmentId` via `t3_environment_links`, label `z840`; SSH via `ssh z840`) rather than the Mac (`carbon`), unless a task specifically requires macOS or Mac-only local files.

## Tooling preferences

- Text search: `rg`
- Structural search: `ast-grep`
- File by name: `fd`
- View files: `bat`, `eza` (replaces `ls`)
- JSON: `jq`
- All present on this machine via home-manager.

## What Patrik means by highlights

For "any highlights?", "where are we?", progress reports and handoffs, start with the big picture across the whole effort and the time period Patrik asked about. This also applies after a long run, a context reset or a series of worker updates.

- Lead with how close we are to the original goal. What can Patrik do or trust today that he couldn't before? What remains out of reach?
- Pick at most three developments that change a decision, the main obstacle or the next investment. Say what changed and why it matters. If nothing rose to that level, say so plainly.
- End with the highest-impact next move or a decision Patrik needs to make. Keep the first screen readable without knowing any internal terms.
- Before sending, ask whether the answer would still matter if the last experiment or commit disappeared. If it wouldn't, zoom out. Keep examples, individual scores, fixes, test counts and worker activity for supporting detail or a specific follow-up. Answer narrow questions directly.

## Writing style guardrails

- Explain results to Patrik as if he were opening the project for the first time. For a detailed explanation, introduce the question in ordinary language and follow one concrete example through the change. Say where each observation came from and what a person can conclude from it. Give counts a baseline and a total. End with what remains uncertain and whether he needs to do anything. Keep the main explanation short and put technical evidence separately. Apply this to reports and review cards as well as replies.
- No empty emphasis ("crucial role", "stands as a testament", "watershed moment").
- No promotional language ("breathtaking", "nestled", "captivates").
- No "I hope this helps", "Certainly!", or meta-disclaimers about being an AI.
- Bold sparingly, only for real emphasis. Not for decoration.
- Avoid negative parallelisms — say "X and Y", not "not just X, but Y".

## CLAUDE.md hierarchy

CLAUDE.md files cascade by filesystem location. `~/.claude/CLAUDE.md` (this file) loads in every session; a project's root `CLAUDE.md` loads when cwd is inside that project; a subdirectory's `CLAUDE.md` loads when cwd is under it. Children **supplement**, not replace, parents — everything compounds into the same context.

Use this deliberately. Place each fact at the **narrowest scope where it's still true**:

- Universal preferences, machine-level workflow → global (this file).
- Repo layout, repo-wide conventions, repo-specific file locations → project root CLAUDE.md.
- Subsystem-specific rules (a `secrets/CLAUDE.md` warning about encryption discipline, a `modules/CLAUDE.md` codifying module patterns, a `migrations/CLAUDE.md` for schema-change conventions) → subdirectory CLAUDE.md.

Avoid two failure modes:
- **Duplication**: a fact in a parent is already loaded; restating it in a child creates drift risk when one copy gets updated and the other doesn't.
- **Scope bleed**: a fact in a child is *not* loaded outside that subtree — cross-cutting rules placed there go silent the moment you `cd` away.

When introducing a new rule, ask: "from which directory will future-me be working when this rule applies?" That directory's CLAUDE.md is where it goes. If a project grows a subsystem with its own non-obvious conventions, that's a signal to create a CLAUDE.md inside it rather than expand the root file.

## Drafts and ideas

Undecided design notes — ideas being weighed, proposals not yet adopted — live in `~/drafts/`, one file per idea. This is deliberately *outside* the CLAUDE.md scope hierarchy above: that hierarchy is for decided rules that should load as context within a scope, whereas a draft is not-yet-context, and often not yet sure which scope it belongs to. Keeping drafts out of project trees also stops an agent from reading a maybe as guidance.

When a draft is adopted or rejected, fold the outcome into the CLAUDE.md at the right scope and delete the draft. `~/drafts/` holds only live, undecided thinking.

## Maintenance

Keep this file current when the environment shifts. Triggers worth an edit: change to shell / prompt / terminal / desktop, new daily-driver tool added (e.g. `nh`, `direnv`, `sops`), change to how rebuilds happen, change to where packages come from. Skip the trivial — single package additions and version bumps stay out and live in commit messages instead. Project-specific facts go in the project's CLAUDE.md, subsystem-specific facts go deeper; see the Hierarchy section above for placement.

**Editing this file:** `~/.claude/CLAUDE.md` is a symlink into the read-only nix store — it's nix-managed via `programs.claude-code`. The file is concatenated at build time from a per-host `home/patrikpersson/claude/CLAUDE.<hostname>.md` (the Environment section at the top) and the shared `home/patrikpersson/claude/CLAUDE.common.md` (the universal sections below). Don't write through the symlink; edit the appropriate source file in the flake, then rebuild. Same applies to any other path that resolves into `/nix/store` — `readlink -f` first if a write is refused.

## References

- NixOS manual (25.11): <https://nixos.org/manual/nixos/stable/>
- home-manager manual: <https://nix-community.github.io/home-manager/>
- nix.dev tutorials: <https://nix.dev/>
- Option search: <https://search.nixos.org/options>, <https://home-manager-options.extranix.com/>
