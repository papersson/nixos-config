{ config, lib, pkgs, ... }:

# Declarative, import-only configuration for the Z840 data pools.
#
# The pool is general-purpose; media is the first tenant, not the only one.
# New workloads add a `fileSystems` entry below plus (if they need snapshots)
# a sanoid template + dataset entry. See `docs/storage.md` for the full
# dataset-creation pattern and quota guidance.
#
# The pool itself is created exactly once, imperatively, by
# `docs/runbooks/zfs-pool-creation.md`. This module never creates or
# modifies the pool — it only imports it, declares mount points, and
# runs ongoing maintenance (scrubs, snapshots). Safe to re-run on every
# reinstall. The single most important rule of a z840 reinstall is that
# `tank` is never reformatted: see `docs/runbooks/reinstall-from-bare-metal.md`.

{
  # Kernel + userspace ZFS support.
  boot.supportedFilesystems = [ "zfs" ];
  boot.zfs.forceImportRoot = false;

  # Both pools already exist. Import only, including after a reinstall.
  boot.zfs.extraPools = [ "tank" "fast" ];
  systemd.services.zfs-import-fast.restartIfChanged = false;

  # Adding a dataset changes the import unit's Before= list. Restarting this
  # oneshot on switch would stop every mounted dataset that Requires it.
  # The pool is already imported. Apply import changes at the next boot.
  systemd.services.zfs-import-tank.restartIfChanged = false;

  # SCT Error Recovery Control: tell each tank drive to give up on a bad
  # sector after 7.0 seconds and return an error to the kernel, instead of
  # hanging the SATA bus for 30+ seconds trying internal recovery. ZFS
  # reconstructs the data from raidz2 parity in milliseconds; we want the
  # drive to fail fast so ZFS can do its job. Setting is volatile — drives
  # reset to "Disabled" on every power cycle — so this runs once at boot,
  # before the pool is imported. wwn list mirrors the runbook bay table; if
  # a drive is replaced, update it here too.
  systemd.services.tank-drive-erc = {
    description = "Set SCT ERC=7.0s on tank drives (resets on power cycle)";
    wantedBy = [ "zfs-import.target" ];
    before = [ "zfs-import.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    path = [ pkgs.smartmontools ];
    script = ''
      for d in /dev/disk/by-id/wwn-0x5000cca2a1e7ade9 \
               /dev/disk/by-id/wwn-0x5000cca2a1e805a2 \
               /dev/disk/by-id/wwn-0x5000cca2a1e7c8f3 \
               /dev/disk/by-id/wwn-0x5000cca284eb772f; do
        smartctl -l scterc,70,70 "$d"
      done
    '';
  };

  # Each dataset has `mountpoint=legacy` set during pool creation (see the
  # runbook). NixOS owns the mount points so they're declared in the flake
  # and systemd can derive service-to-mount dependencies automatically.
  # `tank/media` is a SINGLE dataset (no movies/tv/downloads children) on
  # purpose: nixarr's *arr import does an instant hardlink + atomic move from
  # the qBittorrent download dir (`/tank/media/qbittorrent`) into the library
  # (`/tank/media/library/...`), and hardlinks cannot cross ZFS datasets. One
  # dataset = one filesystem = hardlinks work, so an imported file seeds with
  # zero extra space. The cost is uniform recordsize=1M and that weekly
  # snapshots also cover in-progress torrents — both acceptable. `tank/nixarr`
  # holds the *arr SQLite state (pool-default 128K, snapshotted aggressively).
  fileSystems = {
    "/fast" = { device = "fast"; fsType = "zfs"; options = [ "nofail" ]; };
    "/tank/media"           = { device = "tank/media";           fsType = "zfs"; };
    "/tank/nixarr"          = { device = "tank/nixarr";          fsType = "zfs"; };
    "/tank/jellyfin"        = { device = "tank/jellyfin";        fsType = "zfs"; };
    "/tank/jellyfin/config" = { device = "tank/jellyfin/config"; fsType = "zfs"; };
    "/tank/jellyfin/cache"  = { device = "tank/jellyfin/cache";  fsType = "zfs"; };
    "/tank/archive"         = { device = "tank/archive";         fsType = "zfs"; };
    "/tank/nix-build"       = { device = "tank/nix-build";       fsType = "zfs"; };
    "/tank/work"            = { device = "tank/work";            fsType = "zfs"; };
    "/tank/studio"          = { device = "tank/studio";          fsType = "zfs"; };
    "/tank/manual"          = { device = "tank/manual";          fsType = "zfs"; };
    "/tank/library"         = { device = "tank/library";         fsType = "zfs"; };
    "/tank/products"        = { device = "tank/products";        fsType = "zfs"; };
  }
  # Agent transcripts live on the snapshotted archive and appear at the paths the
  # CLIs use. Mounts, because sandboxes mount their own folder over
  # ~/.claude/projects, which fails on a symlink. Codex is the exception: it moves
  # files from sessions/ to archived_sessions/, which can't cross two mounts, so
  # those two are symlinks made by hand. See docs/storage.md.
  // lib.mapAttrs (_: dir: {
    device = "/tank/archive/z840-home/agent-history/${dir}";
    fsType = "none";
    options = [ "bind" ];
    depends = [ "/tank/archive" ];
  }) {
    "/home/patrikpersson/.claude/projects" = "claude/projects";
    "/home/patrikpersson/.gemini/antigravity-cli/conversations" = "gemini/conversations";
    "/home/patrikpersson/.gemini/antigravity-cli/brain" = "gemini/brain";
    "/home/patrikpersson/.t3/userdata/providers/antigravity" = "t3/antigravity";
  };

  # Never create writable fallback directories on / if the pool is absent.
  systemd.services.tank-work-dirs = {
    description = "Prepare private development directories on tank";
    wantedBy = [ "multi-user.target" ];
    before = [ "home-manager-patrikpersson.service" ];
    unitConfig = {
      RequiresMountsFor = "/tank/work";
      ConditionPathIsMountPoint = "/tank/work";
    };
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${pkgs.coreutils}/bin/install -d -m 0700 -o patrikpersson -g users /tank/work/tmp /tank/work/scratch /tank/work/worktrees";
    };
  };

  # `tank/archive` is the main copy of cold project media pushed from the
  # laptops by the `media` tool; the laptops keep only a working cache. The
  # tool writes over SSH as the user, so the mount root belongs to the user.
  systemd.tmpfiles.rules = [
    "d /tank/archive 0750 patrikpersson users -"
    # Nix build scratch (nix.settings.build-dir in hosts/z840/cache.nix).
    # Root-owned like Nix's own build dirs; the daemon creates one private
    # subdirectory per build and removes it afterwards.
    "d /tank/nix-build 0755 root root -"
    # Regenerable film-tool output (build working copies, render scratch),
    # written by the user's agent sessions; keeps it off the boot NVMe.
    "d /tank/studio 0750 patrikpersson users -"
    # Hands-on guides served at manual.papersson.com; Caddy reads them.
    "d /tank/manual 0755 patrikpersson users -"
    # Digital books served at library.papersson.com; Caddy reads them.
    "d /tank/library 0755 patrikpersson users -"
    # Separate roots for the marketing films and the Craftwell app.
    "d /tank/products 2750 patrikpersson caddy -"
    "d /tank/products/site 2750 patrikpersson caddy -"
    "d /tank/products/craftwell 2750 patrikpersson caddy -"
  ];

  # Monthly scrubs catch silent bit-rot before it becomes data loss.
  # Default schedule (second Sunday of the month) is fine; empty `pools`
  # means "all imported pools" including `tank` and `fast`.
  services.zfs.autoScrub.enable = true;

  # Snapshot policy per `docs/media-server.md`:
  # - app-state datasets (tank/jellyfin/config, tank/nixarr): SQLite + small
  #   frequent writes — snapshot aggressively (hourly/daily/weekly).
  # - tank/media: bulk media + qBittorrent download dir, weekly only; raidz2
  #   covers drive loss, snapshots here only guard against accidental delete /
  #   corruption from above. Weekly cadence also sweeps up in-progress torrents,
  #   which is cheap and self-pruning at 4 weeks.
  # - tank/jellyfin/cache: not snapshotted (regenerable).
  # - tank/nix-build: not snapshotted (Nix build scratch, emptied after each build).
  # - tank/studio: not snapshotted (regenerable film builds and render scratch).
  # - tank/manual: finished guides and their sources, kept like the archive.
  # - tank/library: finished digital books, kept like the archive.
  # - tank/products: finished demos, kept like the archive.
  # - tank/archive: the laptop copy is deleted once an archive is verified, so
  #   snapshots are the only undo for a bad delete or overwrite here. Hourly
  #   for a fresh archive, months of tail; cheap because archives rarely change.
  services.sanoid = {
    enable = true;
    templates = {
      app-state = {
        hourly = 24;
        daily = 7;
        weekly = 4;
        autoprune = true;
        autosnap = true;
      };
      media-weekly = {
        weekly = 4;
        autoprune = true;
        autosnap = true;
      };
      archive = {
        hourly = 24;
        daily = 30;
        weekly = 8;
        monthly = 6;
        autoprune = true;
        autosnap = true;
      };
    };
    datasets = {
      "tank/jellyfin/config".useTemplate = [ "app-state" ];
      "tank/nixarr".useTemplate = [ "app-state" ];
      "tank/media".useTemplate = [ "media-weekly" ];
      "tank/archive".useTemplate = [ "archive" ];
      "tank/manual".useTemplate = [ "archive" ];
      "tank/library".useTemplate = [ "archive" ];
      "tank/products".useTemplate = [ "archive" ];
    };
  };
}
