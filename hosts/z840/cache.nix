{ lib, pkgs, ... }:

# Binary cache: harmonia serves z840's own /nix/store, signed with a key that
# never leaves the box. Everything z840 builds (nixbot's checks of
# papersson/apps, system rebuilds) is therefore in the cache the moment it is
# built, with no upload step. Reached over the trusted tailnet only, as
# http://z840:5000 (the firewall keeps it off the LAN).
#
# Clients add it with the public key printed by `cat /var/lib/harmonia/public-key`:
#   extra-substituters = http://z840:5000
#   extra-trusted-public-keys = z840-1:<key>
let
  keyDir = "/var/lib/harmonia";
in
{
  # The signing key is generated on first boot and kept on the host, not in
  # sops: nothing but harmonia ever needs it, and a lost key just means a new
  # one (clients swap the public key). Idempotent: an existing key is kept.
  systemd.services.harmonia-keygen = {
    description = "Generate harmonia's binary-cache signing key";
    wantedBy = [ "multi-user.target" ];
    before = [ "harmonia.service" ];
    requiredBy = [ "harmonia.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      UMask = "0077";
    };
    path = [ pkgs.nix ];
    script = ''
      # Readable directory, private key: UMask 0077 would make the directory 0700 too.
      mkdir -p ${keyDir}
      chmod 0755 ${keyDir}
      if [ ! -s ${keyDir}/secret-key ]; then
        nix key generate-secret --key-name z840-1 > ${keyDir}/secret-key.tmp
        mv ${keyDir}/secret-key.tmp ${keyDir}/secret-key
      fi
      nix key convert-secret-to-public < ${keyDir}/secret-key > ${keyDir}/public-key
      chmod 0644 ${keyDir}/public-key
    '';
  };

  services.harmonia = {
    enable = true;
    signKeyPaths = [ "${keyDir}/secret-key" ];
    settings = {
      bind = "[::]:5000";
      # Above cache.nixos.org's 40, so clients that list both still prefer
      # upstream for anything it has and only come here for our own builds.
      priority = 50;
    };
  };

  # Keep build inputs and outputs of rooted paths alive, so a GC doesn't throw
  # away the dependency graph nixbot reuses between runs.
  #
  # The store lives on the 468G boot NVMe, which also holds / and /home, so
  # it can't grow unbounded: when free space drops under min-free during a
  # build, Nix collects garbage until max-free is free. The weekly GC is
  # programs.nh.clean in default.nix (nixbot rebuilds anything it still
  # needs, and keep-outputs above protects whatever it has rooted); don't
  # also enable nix.gc.automatic, the two conflict.
  nix.settings = {
    keep-outputs = true;
    keep-derivations = true;
    min-free = 50 * 1024 * 1024 * 1024; # 50 GiB
    max-free = 150 * 1024 * 1024 * 1024; # 150 GiB
    auto-optimise-store = true;
    # Build scratch goes to tank, not the boot disk's /tmp: a big build's
    # unpacked sources and intermediates can be tens of GB. The dataset
    # (tank/nix-build, sync=disabled, no snapshots) is mounted by
    # modules/nixos/zfs-tank.nix.
    build-dir = "/tank/nix-build";
    # Bound build concurrency to ci.slice's 36 AllowedCPUs (hosts/z840/resources.nix).
    # Default `max-jobs = auto` (40) with `cores = 0` (40) lets concurrent checks
    # oversubscribe CPU to load 140-192 and trip Vitest's 5s test timeout.
    # 9 x 4 = 36 keeps parallel build throughput high without oversubscribing ci.slice.
    max-jobs = 9;
    cores = 4;
  };

  # Wants, not Requires: if tank fails to import, the daemon still starts
  # (builds then land in the empty mountpoint on /) so z840 can be rebuilt.
  systemd.services.nix-daemon.unitConfig.WantsMountsFor = [ "/tank/nix-build" ];
}
