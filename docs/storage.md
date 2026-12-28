# z840 storage conventions

`tank` (4× HC550 raidz2, ~28 TiB usable) is the bulk-storage pool for *any*
workload that needs durable space on the z840. Media is the first tenant
(see `media-server.md`); it is not the only one.

The `fast` pool mirrors two 2 TB Kingston NVMe drives. NixOS imports it and
mounts it at `/fast` with `nofail` so the headless host can boot without it.
On reinstall, preserve both pools. Never recreate them to fix a missing mount.
Before moving databases, VM disks or service metadata, create a dataset with
its own snapshot policy and require the mount in the consuming service.
Check `findmnt -M /fast` before writing to avoid filling the system disk.

## Pool-level properties are general-purpose

Set at `zpool create` time:

| Property | Why |
|---|---|
| `ashift=12` | drive geometry, not workload |
| `compression=lz4` | universal small wins, free CPU |
| `atime=off` | universal IOPS save |
| `xattr=sa` + `acltype=posixacl` | modern Linux defaults |
| `normalization=formD` | universal Unicode hygiene |
| `dnodesize=auto` | required for xattr=sa to actually help |

None of these are media-specific. The only media-specific tuning is
`recordsize=1M` on `tank/media` and its children — a *dataset* property.
Everything else inherits the 128 KiB pool default, which is the right
value for almost anything that isn't bulk sequential reads.

## Adding a new workload

1. Create the dataset with a workload-appropriate `recordsize`:
   - **Bulk blobs (object storage, backups, archives)**: leave default (128 KiB).
   - **Databases**: match the page size (Postgres 8K, MySQL 16K, SQLite 4K).
     Better still: put databases on `fast` in a dedicated dataset.
   - **VM disk images**: 16 KiB–64 KiB depending on guest filesystem.
2. Set `mountpoint=legacy` so NixOS owns the mount, not ZFS:
   ```
   sudo zfs create -o recordsize=128K tank/<name>
   sudo zfs set mountpoint=legacy tank/<name>
   ```
3. Add a `fileSystems` entry in `modules/nixos/zfs-tank.nix` (same pattern
   as the existing seven). Rebuild — the mount comes up under NixOS.
4. **Set quotas** before the second workload accumulates real data.
   Once `tank` has more than just media, cap big consumers so no one
   starves the rest:
   ```
   sudo zfs set quota=22T tank/media         # cap media
   sudo zfs set reservation=4T tank/objects  # guarantee object storage
   ```

## Gotchas worth knowing before adding a workload

- **Single vdev = single-disk random IOPS.** raidz2 stripes sequential
  reads but not random reads. Heavy random-read workloads (hot
  Prometheus tsdb, busy Postgres) feel this. Consider `fast` for these workloads.
- **ZFS performance falls off above ~80% full.** All datasets slow
  together — not just the one that filled. Quotas keep one dataset from
  pushing the whole pool past the cliff.
- **Snapshot policy is per-dataset.** `modules/nixos/zfs-tank.nix`
  declares sanoid templates for the media + jellyfin paths. New
  workloads need their own template + dataset entry, or they don't
  get snapshotted.
- **`dedup=on` is still the wrong answer** at homelab scale, even with
  256 GB RAM. Compress, don't dedup.
- **Pool is never declarative.** Pool creation is the one-shot runbook
  at `docs/runbooks/zfs-pool-creation.md`. New *datasets* are imperative
  via `zfs create` (cheap and reversible — `zfs destroy <ds>` is fine).
  Only the *fileSystems* entries and snapshot policy go in nix.

## Currently on the pool

Datasets (`zfs list -r tank`):

- `tank/media` — **single** dataset (recordsize=1M; weekly snapshots).
  Holds both the qBittorrent download dir (`/tank/media/qbittorrent`) and
  the organized library (`/tank/media/library/{movies,shows}`) that
  Jellyfin reads. Deliberately *not* split into child datasets: nixarr's
  *arr import hardlinks the download into the library, and **hardlinks
  cannot cross ZFS datasets** — one dataset = one filesystem = instant
  hardlink + atomic move with zero extra space. The cost is uniform
  recordsize and weekly snapshots that also cover in-progress torrents;
  both are cheap. (The earlier `tank/media/{movies,tv}` + `tank/downloads`
  split was retired in Phase 2 for exactly this reason.)
- `tank/nixarr` — *arr SQLite state, nixarr's `stateDir` (recordsize=128K;
  aggressive snapshots, same template as jellyfin/config)
- `tank/jellyfin`, `tank/jellyfin/config`, `tank/jellyfin/cache` —
  Jellyfin state (recordsize=128K; aggressive snapshots on config)
- `tank/archive` — main copy of cold project media (video, frames,
  renders, datasets) archived from the laptops by the `media` tool.
  Layout mirrors the laptop's home: `~/Code/x/data` lives at
  `/tank/archive/Code/x/data`. Owned by `patrikpersson` (tmpfiles rule),
  written over SSH (recordsize=128K; hourly/daily/weekly/monthly
  snapshots, because the laptop copy is gone once an archive verifies).
  No quota yet; add one when it nears media's size.
  `z840-home/` holds folders moved off z840's own boot NVMe: `studio` and
  `scratch` (symlinked from the home directory) and `agent-history`, the
  Claude, Codex and Gemini transcripts. The Claude and Gemini folders are bind
  mounts declared in `modules/nixos/zfs-tank.nix`. `~/.codex/sessions` and
  `~/.codex/archived_sessions` are symlinks.
  The private `/tank/archive/recording-reviews` holds OBS transfer receipts,
  screened findings and weekly reports. No raw screen or microphone data belongs there.
- `tank/nix-build` — Nix build scratch (`nix.settings.build-dir`), so big
  builds don't fill the boot NVMe's `/tmp`. Created with
  `zfs create -o mountpoint=legacy -o sync=disabled tank/nix-build`
  (scratch, so losing in-flight writes on a crash is fine). Not snapshotted.
- `tank/work` — development worktrees, private run scratch and temporary files.
  The private `/tank/work/recordings` directory holds Shallow work recordings
  for 30 days after verification. There is no snapshot or offsite copy of this
  directory. The user timer `recording-archive.timer` pulls from carbon every
  three minutes after the last pass. Use `journalctl --user -u recording-archive`
  for transfer failures. See `~/Code/directing-intelligence/skills/recording`
  for recovery, review and retention details.
  Created with `zfs create -o mountpoint=legacy tank/work`. Inherits lz4,
  128K records and normal sync. No snapshots. The root stays root-owned.
  `tank-work-dirs.service` requires the mount before preparing three 0700
  directories owned by patrikpersson. T3 on z840 uses `/tank/work/worktrees`
  for new checkouts. Existing Git paths remain valid. Put bulky output in
  `/tank/work/scratch/<project>/<run>`. New Zsh sessions and the T3 service
  direct temporary files to `/tank/work/tmp`. A running service inherits the
  change on its next start. Leave private sandbox tmpfs mounts in place.
  Check the backing dataset with `findmnt -T /tank/work/tmp -no SOURCE`.
  Clean up each job's private scratch at completion. Never sweep live worktrees.
- `tank/studio` — regenerable output of the Studio and film-tool work:
  per-run working copies, build folders and render scratch that used to
  fill the boot NVMe under `~/drafts/studio-rewrite` and `~/studio`. Owned
  by `patrikpersson` (tmpfiles rule). Created with
  `zfs create -o mountpoint=legacy tank/studio` (lz4 and 128K inherited).
  Not snapshotted: everything here can be built again. Sources, scripts
  and hand-written files stay in the home directory.
- `tank/manual` — hands-on 3D guides to physical things, served at
  `https://manual.papersson.com` (tailnet only) by Caddy from `site/`. Owned by
  `patrikpersson`, world-readable for Caddy. Created with
  `zfs create -o mountpoint=legacy tank/manual`; same snapshots as the archive.
  `/tank/manual/README.md` says how to add a guide.
- `tank/library` — digital books (single HTML files), served at
  `https://library.papersson.com` (tailnet only) by Caddy from `site/`. Owned
  by `patrikpersson`, world-readable for Caddy. Created with
  `zfs create -o mountpoint=legacy tank/library`; same snapshots as the archive.
  `/tank/library/README.md` says how to add a book.
- `tank/products` holds separate Tailscale sites. Caddy serves the product
  list and marketing films from `site/` at `https://products.papersson.com`.
  The Craftwell app lives in the sibling directory `craftwell/` at
  `https://craftwell.papersson.com`. Install finished files with mode 0640
  and group `caddy`. Keep source material outside both web roots.
  Created with `zfs create -o mountpoint=legacy
  tank/products` and snapshotted like the archive.

> **Gotcha — new dataset + its consumer in one rebuild.** If you `zfs
> create` a dataset and enable a service that writes to it in the *same*
> `nixos-rebuild`, `systemd-tmpfiles` can run before the dataset mounts and
> create the service dirs on the (soon-shadowed) mountpoint, so the service
> fails to find them. Fix: `sudo systemd-tmpfiles --create` with the dataset
> mounted, then re-switch. It self-heals on the next boot (mounts precede
> tmpfiles), so it only bites on the introducing rebuild.
