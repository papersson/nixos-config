---
name: 3d-guide
description: Make or change Patrik's 3D models, renders and short 3D guides to physical things (repairs, assembly, appliances, furniture, cables, rooms, woodworking), and render them quickly on rented Modal graphics cards. Use for "3D model of", "make a manual for", "show me how to build/fix/mount", a `.blend` or `.glb`, anything for manual.papersson.com, or any Blender render. Not for explaining software or ideas, 2D films, or CAD for 3D printing.
---

# 3d-guide

Guides live in the `manual` repo at `/tank/manual` on `z840`, published at
https://manual.papersson.com. **Read `/tank/manual/README.md` first**: it has the
steps for a guide, the rendering commands and the current prices. This page only
gets you there and lists what goes wrong.

## Work on z840, render on Modal

- **On any other machine** (`carbon`, `t14`): don't model or render there. Find
  `z840` with `t3_environment_links` and `delegate_task` to its `manual`
  project, passing on the photos, measurements and everything else the user
  gave. Without T3 tools, use `ssh z840`.
- **Never render on Patrik's Mac or on z840's processors**, not even as a
  benchmark. The Mac is what he works on, and z840 gets overloaded.
- **Render with Modal**, from the root of the repo or worktree:
  `python3 farm.py SCENE.py OUT FRAMES --modal` (`HOMELAB_WORK` and
  `HOMELAB_FONT` set as the guide's README says). It is signed in on z840, plans
  and renders remotely, and stops the cards itself.
  If `farm.py` isn't on `main` yet, it is on the branch `t3/speed-up-3d-rendering`.
- **Money:** Modal's included $30 a month needs no question. Ask before going
  past it or renting anywhere else. A one-minute film costs about $0.60.

## Order of work

1. Get a photo of the real thing or the exact product. Show only parts he owns.
   Find the maker's manual and check each step against it.
2. Start from the nearest guide in `guides/`. `cable-tidy` is the pattern: it
   imports the shared scene code from `homelab` and ends in `S.run(S.args)`,
   which is what lets `farm.py` render it. The Dyson guide can't use it yet.
3. Try a few frames, one per scene: `--pct 42` and a list such as `40,300,810`.
   Look at the pictures yourself before going on.
4. Render the whole film once, look at a contact sheet and the finished video.
5. Export the `.glb`, add the guide to `guides.json`, run `python3 build.py` and
   check the page at phone and desktop width.

## What goes wrong

- **Black patches:** two surfaces at exactly the same height. Move one by a
  millimetre. If they still differ from run to run, check that
  `use_persistent_data` is off when the card runs in CUDA mode (Modal does).
- **Nothing happens for a minute:** Modal is finding cards, which took 5 seconds to
  2 minutes when measured. Don't start a second run, because both share 10 cards.
- **"another version of the scene":** use a new `OUT` folder after any change.
- **It stopped halfway:** run the same command again and it continues.
- **Use Cycles.** Eevee was tried and loses the soft shadows.
- Put `OUT` under `/tank/work/scratch/manual/`, never in the repo.
