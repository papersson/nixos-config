{ config, lib, pkgs, ... }:

# Consolidated CPU, cpuset, and memory/OOM resource policy for z840.
#
# Hardware topology (`lscpu -e=CPU,NODE,SOCKET,CORE,ONLINE` on 2x Xeon E5-2650 v3):
#   Socket 0 (NUMA 0): physical cores 0..9   -> logical CPUs 0..9   and SMT siblings 20..29
#   Socket 1 (NUMA 1): physical cores 10..19 -> logical CPUs 10..19 and SMT siblings 30..39
#
# Bulkhead design:
#   - Reserve 2 complete physical cores on Socket 0 (cores 0 and 1 = logical CPUs
#     0,1,20,21) outside the `AllowedCPUs` mask of all batch compute pools. Pairing
#     both SMT siblings keeps L1/L2 caches and execution units completely unshared.
#   - Batch pools (`ci.slice`, `app-t3code.slice`, `rex.service`) run on the remaining
#     18 complete physical cores (36 hardware threads: `2-19,22-39`) work-conservingly
#     against each other. `AllowedCPUs` updates `sched_getaffinity()`, so `nproc` and
#     modern runtimes see 36 threads instead of oversubscribing against a quota.
#   - Top-level sibling slices compare `CPUWeight` directly at the cgroup v2 root:
#       interactive.slice (1000) > ci.slice (400) > user.slice (100) / system.slice (100)
#   - `interactive.slice` (and `t3code.service` inside `app.slice`) stay unpinned on
#     all 40 CPUs, guaranteeing at least 4 uncontested threads even at load 100.
let
  batchCpus = "2-19,22-39";
  reservedCpus = "0-1,20-21";

  # `z840-cpu-audit` — fast, falsifiable check of live cgroup v2 weights, cpusets,
  # user-manager delegation, numerical thread defaults, and CPU PSI. Exit 0 = clean.
  z840CpuAudit = pkgs.writeShellApplication {
    name = "z840-cpu-audit";
    runtimeInputs = with pkgs; [ systemd coreutils gnugrep gnused gawk procps ];
    text = ''
      export XDG_RUNTIME_DIR="/run/user/1000"
      export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"

      fail=0
      ok()   { printf '  \033[32m✓\033[0m %s\n' "$1"; }
      bad()  { printf '  \033[31m✗\033[0m %s\n' "$1"; fail=1; }
      hdr()  { printf '\n\033[1m%s\033[0m\n' "$1"; }

      run_user() {
        if [ "$(id -u)" -eq 1000 ]; then
          "$@"
        else
          /run/wrappers/bin/sudo -n -u patrikpersson \
            XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" \
            DBUS_SESSION_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" \
            "$@"
        fi
      }

      hdr "Top-level cgroup v2 slices"
      for pair in "interactive.slice:1000:" "ci.slice:400:${batchCpus}" "user.slice::" "system.slice::"; do
        IFS=: read -r slice exp_w exp_cpus <<< "$pair"
        w=$(systemctl show "$slice" -p CPUWeight --value)
        c=$(cat "/sys/fs/cgroup/$slice/cpuset.cpus.effective" 2>/dev/null || echo "n/a")
        if [ -n "$exp_w" ] && [ "$w" != "$exp_w" ]; then
          bad "$slice CPUWeight=$w (expected $exp_w)"
        else
          ok "$slice CPUWeight=''${w:-default} cpuset=$c"
        fi
        if [ -n "$exp_cpus" ] && [ "$c" != "$exp_cpus" ]; then
          bad "$slice cpuset.cpus.effective=$c (expected $exp_cpus)"
        fi
      done

      hdr "Control-plane services in interactive.slice"
      for svc in tailscaled.service sshd.service cutroom.service jellyfin.service; do
        sl=$(systemctl show "$svc" -p Slice --value)
        st=$(systemctl is-active "$svc" 2>/dev/null || true)
        if [ "$sl" = "interactive.slice" ] && [ "$st" = "active" ]; then
          ok "$svc -> $sl (active)"
        else
          bad "$svc -> slice=$sl state=$st (expected interactive.slice, active)"
        fi
      done

      hdr "User-manager cpuset delegation & batch pools"
      ctrl=$(cat /sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/cgroup.controllers 2>/dev/null || true)
      if printf '%s' "$ctrl" | grep -qw cpuset; then
        ok "user@1000.service delegates cpuset ($ctrl)"
      else
        bad "user@1000.service missing cpuset controller ($ctrl)"
      fi

      for pair in \
        "app-t3code.slice:/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/app-t3code.slice:${batchCpus}" \
        "rex.service:/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/rex.service:${batchCpus}" \
        "t3code.service:/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/t3code.service:0-39"
      do
        IFS=: read -r unit cg exp_cpus <<< "$pair"
        cfg=$(run_user systemctl --user show "$unit" -p AllowedCPUs --value 2>/dev/null || true)
        if [ -f "$cg/cpuset.cpus.effective" ]; then
          eff=$(cat "$cg/cpuset.cpus.effective")
          if [ "$eff" = "$exp_cpus" ]; then
            ok "$unit cpuset.cpus.effective=$eff (AllowedCPUs=''${cfg:-unpinned})"
          else
            bad "$unit cpuset.cpus.effective=$eff (expected $exp_cpus; AllowedCPUs=''${cfg:-unpinned})"
          fi
        else
          ok "$unit cgroup not active yet (AllowedCPUs=''${cfg:-unpinned})"
        fi
      done

      hdr "User manager default numerical thread env"
      uenv=$(run_user systemctl --user show-environment 2>/dev/null || true)
      for kv in "OPENBLAS_NUM_THREADS=1" "MKL_NUM_THREADS=1" "OMP_NUM_THREADS=4" "OMP_WAIT_POLICY=PASSIVE" "LOKY_MAX_CPU_COUNT=4"; do
        if printf '%s\n' "$uenv" | grep -qx "$kv"; then
          ok "user-manager env: $kv"
        else
          bad "user-manager env missing: $kv"
        fi
      done

      hdr "Live pressure & headroom (reserved control-plane CPUs: ${reservedCpus})"
      printf '  load: %s\n' "$(uptime | sed 's/.*load average: //')"
      printf '  psi:  %s\n' "$(head -n 1 /proc/pressure/cpu)"

      echo
      if [ "$fail" -eq 0 ]; then
        printf '\033[32m\033[1mALL GREEN\033[0m\n'
      else
        printf '\033[31m\033[1mPROBLEMS FOUND — see ✗ above\033[0m\n'
      fi
      exit "$fail"
    '';
  };
in
{
  environment.systemPackages = [ z840CpuAudit ];

  # Top-level cgroup v2 slices — direct siblings under -.slice so CPUWeight
  # compares cleanly across interactive services, CI, user sessions, and system.
  systemd.slices.interactive.sliceConfig = {
    CPUWeight = 1000;
    IOWeight = 500;
    MemoryLow = "512M";
  };

  systemd.slices.ci.sliceConfig = {
    # Still 4x user.slice's default 100 so CI beats background agent batches,
    # while yielding 2.5:1 to interactive.slice (1000) and leaving physical
    # cores 0-1 (CPUs 0-1,20-21) untouched for interactive scheduling.
    CPUWeight = 400;
    IOWeight = 500;
    AllowedCPUs = batchCpus;
  };

  # Memory bulkheads (consolidated from t3code.nix): reserve RAM for system and
  # user control planes so runaway builds never thrash or OOM supervisors.
  systemd.slices.system.sliceConfig.MemoryLow = "512M";
  systemd.slices.user.sliceConfig.MemoryLow = "2G";
  systemd.slices."user-1000".sliceConfig.MemoryLow = "2G";

  # Control-plane services: top-level interactive.slice so they outrank both
  # ci.slice (400) and user.slice (100), and keep access to reserved CPUs 0-1,20-21.
  systemd.services.tailscaled.serviceConfig = {
    Slice = "interactive.slice";
    Nice = -10;
    MemoryLow = "256M";
    OOMScoreAdjust = -900;
  };

  systemd.services.sshd.serviceConfig = {
    Slice = "interactive.slice";
    Nice = -5;
    MemoryLow = "256M";
    OOMScoreAdjust = -900;
  };

  systemd.services.cutroom.serviceConfig = {
    Slice = "interactive.slice";
    Nice = -10;
    OOMScoreAdjust = -200;
  };

  systemd.services.jellyfin.serviceConfig = {
    Slice = "interactive.slice";
  };

  # Delegate `cpuset` and `io` into patrikpersson's systemd user manager
  # (upstream user@.service defaults to `pids memory cpu`), allowing user-level
  # drop-ins in home/patrikpersson/server.nix to pin `app-t3code.slice` and
  # `rex.service` to `2-19,22-39` while leaving `t3code.service` unpinned.
  systemd.services."user@1000" = {
    overrideStrategy = "asDropin";
    serviceConfig = {
      Delegate = "pids memory cpu cpuset io";
      MemoryLow = "2G";
      OOMScoreAdjust = -900;
    };
  };
}
