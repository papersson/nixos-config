{ config, lib, pkgs, ... }:

# T3 Code headless environment host support for z840.
#
# Ownership boundary:
#   - ~/.t3 is mutable user state owned by the `t3` CLI (`~/.t3/runtime` holds
#     self-updating release binaries via `t3 update`, `~/.t3/userdata` holds
#     SQLite state, worktrees metadata, and pairing tokens).
#   - NixOS + Home Manager (home/patrikpersson/server.nix) own the OS contract
#     around it: nix-ld shared libraries, user lingering, Tailscale Serve HTTPS
#     routing on :8444 (tailnet-only, separate from nixbot on :443/:8443),
#     cgroup memory/OOM bulkheads (replacing `t3 service protect`, which cannot
#     write to NixOS's read-only /etc/systemd/system), and `t3-health`.
let
  t3Health = pkgs.writeShellApplication {
    name = "t3-health";
    runtimeInputs = with pkgs; [
      curl
      jq
      iproute2
      procps
      systemd
      coreutils
      gnugrep
      gnused
      gawk
      python3
      config.services.tailscale.package
    ];
    text = ''
      uid=1000
      user=patrikpersson
      home=/home/patrikpersson
      t3bin="$home/.local/bin/t3"
      export XDG_RUNTIME_DIR="/run/user/$uid"
      export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"

      fail=0
      ok()   { printf '  \033[32m✓\033[0m %s\n' "$1"; }
      bad()  { printf '  \033[31m✗\033[0m %s\n' "$1"; fail=1; }
      warn() { printf '  \033[33m!\033[0m %s\n' "$1"; }
      hdr()  { printf '\n\033[1m%s\033[0m\n' "$1"; }

      run_user() {
        if [ "$(id -u)" -eq "$uid" ]; then
          "$@"
        else
          /run/wrappers/bin/sudo -n -u "$user" \
            XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" \
            DBUS_SESSION_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" \
            HOME="$home" \
            "$@"
        fi
      }

      # ---------- 1. Daemon & bulkhead isolation ----------
      hdr "T3 Code daemon & bulkhead"
      if [ -x "$t3bin" ]; then
        ok "t3 binary: $(run_user "$t3bin" --version 2>/dev/null || echo present)"
      else
        bad "t3 launcher missing at $t3bin"
      fi

      ustate=$(run_user systemctl --user is-active t3code.service 2>/dev/null || true)
      if [ "$ustate" = active ]; then
        ok "t3code.service: active"
      else
        bad "t3code.service is ''${ustate:-unknown}"
      fi

      pid=$(pgrep -u "$uid" -f "t3 serve" | head -n 1 || true)
      if [ -n "$pid" ] && [ -r "/proc/$pid/oom_score_adj" ]; then
        oom=$(cat "/proc/$pid/oom_score_adj")
        if [ "$oom" -le -500 ]; then
          ok "OOM bulkhead: t3 serve (pid $pid) oom_score_adj=$oom"
        else
          bad "OOM bulkhead weak: t3 serve (pid $pid) oom_score_adj=$oom (expected <= -500)"
        fi

        envdump=$(tr '\0' '\n' < "/proc/$pid/environ" || true)
        p_path=$(printf '%s\n' "$envdump" | sed -n 's/^PATH=//p' | head -n 1)
        p_nixld=$(printf '%s\n' "$envdump" | sed -n 's/^NIX_LD=//p' | head -n 1)
        if [ -n "$p_nixld" ]; then
          ok "nix-ld injected in daemon env"
        else
          bad "NIX_LD missing from t3 serve daemon env"
        fi
        missing_tools=()
        for tool in git gh node claude codex agy chromium; do
          if ! PATH="$p_path" command -v "$tool" >/dev/null 2>&1; then
            missing_tools+=("$tool")
          fi
        done
        if [ "''${#missing_tools[@]}" -eq 0 ]; then
          ok "hermetic PATH resolves: git gh node claude codex agy chromium"
        else
          bad "daemon PATH missing tools: ''${missing_tools[*]}"
        fi
      else
        bad "no running t3 serve process found"
      fi

      memlow=$(cat /sys/fs/cgroup/user.slice/memory.low 2>/dev/null || echo 0)
      if [ -n "$memlow" ] && [ "$memlow" != "0" ]; then
        ok "cgroup memory.low active on user.slice ($memlow bytes)"
      else
        bad "cgroup memory.low is 0 on user.slice"
      fi

      code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:3773 || true)
      case "$code" in
        2??|3??|401|403) ok "loopback http://127.0.0.1:3773 answering (HTTP $code)" ;;
        *) bad "loopback http://127.0.0.1:3773 not responding (HTTP ''${code:-none})" ;;
      esac

      # ---------- 2. Trust boundary & Tailscale Serve ----------
      hdr "Trust boundary & Tailscale routes"
      ts_serve=$(tailscale serve status 2>/dev/null || true)
      if printf '%s\n' "$ts_serve" | grep -q "8444 (tailnet only)"; then
        ok "https://z840.tail7bf5b7.ts.net:8444 published (tailnet only)"
      else
        bad "Tailscale Serve missing :8444 (tailnet only) route"
      fi

      if printf '%s\n' "$ts_serve" | grep -q "https://z840.tail7bf5b7.ts.net (tailnet only)" \
         && printf '%s\n' "$ts_serve" | grep -q "8443 (Funnel on)"; then
        ok "co-tenant nixbot routes (:443 tailnet, :8443 webhook Funnel) intact"
      else
        bad "co-tenant nixbot Tailscale routes missing or altered"
      fi

      if printf '%s\n' "$ts_serve" | grep -E "8444|3773" | grep -qi "Funnel"; then
        bad "LEAK: T3 Code port appears in Tailscale Funnel!"
      else
        ok "leak guard: T3 Code absent from public Tailscale Funnel"
      fi

      ts_code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://100.77.126.122:3773 || true)
      case "$ts_code" in
        2??|3??|401|403) ok "tailnet IP http://100.77.126.122:3773 answering (HTTP $ts_code, no MagicDNS needed)" ;;
        *) bad "tailnet IP http://100.77.126.122:3773 not responding (HTTP ''${ts_code:-none})" ;;
      esac

      if systemctl is-active --quiet firewall.service || sudo -n /run/current-system/sw/bin/nft list table inet nixos-fw >/dev/null 2>&1; then
        if sudo -n /run/current-system/sw/bin/nft list chain inet nixos-fw nixos-fw 2>/dev/null | grep -q "3773"; then
          bad "firewall guard: port 3773 opened on untrusted LAN firewall!"
        else
          ok "firewall guard: raw LAN :3773 blocked by nixos-fw (tailscale0 trusted only)"
        fi
      else
        bad "firewall guard: nixos-fw is not active!"
      fi

      if [ -x "$t3bin" ]; then
        st_json=$(run_user "$t3bin" status --json 2>/dev/null || echo "{}")
        if [ "$(printf '%s' "$st_json" | jq -r '.connect.enabled // false')" = "false" ]; then
          ok "T3 Connect external relay: disabled"
        else
          warn "T3 Connect external relay is enabled"
        fi
      fi

      # ---------- 3. Agent providers & headless OAuth lifecycle ----------
      hdr "Agent providers & headless auth"
      cl_json=$(run_user /run/current-system/sw/bin/claude auth status 2>/dev/null || echo "{}")
      if [ "$(printf '%s' "$cl_json" | jq -r '.loggedIn // false')" = "true" ]; then
        exp=$(printf '%s' "$cl_json" | jq -r '.loginExpiresAt // empty')
        if [ -n "$exp" ]; then
          hrs=$(python3 -c '
import datetime, sys
exp = datetime.datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))
now = datetime.datetime.now(datetime.timezone.utc)
print(int((exp - now).total_seconds() // 3600))
' "$exp" 2>/dev/null || echo 9999)
          if [ "$hrs" -le 0 ]; then
            bad "claude OAuth EXPIRED ($exp) — renew: ssh -t z840 'claude auth login'"
          elif [ "$hrs" -le 120 ]; then
            days=$(( hrs / 24 ))
            rem=$(( hrs % 24 ))
            warn "claude logged in, expires in ''${days}d ''${rem}h ($exp) — renew soon: ssh -t z840 'claude auth login'"
          else
            ok "claude logged in (expires $exp, $(( hrs / 24 ))d left)"
          fi
        else
          ok "claude logged in"
        fi
      else
        bad "claude NOT logged in — run: ssh -t z840 'claude auth login'"
      fi

      cx_out=$(run_user /etc/profiles/per-user/patrikpersson/bin/codex login status 2>&1 || true)
      if printf '%s' "$cx_out" | grep -qi "Logged in"; then
        ok "codex: $cx_out"
      else
        bad "codex not logged in ($cx_out) — run: ssh -t z840 'codex login --device-auth'"
      fi

      if run_user /etc/profiles/per-user/patrikpersson/bin/agy --version >/dev/null 2>&1; then
        ok "antigravity (agy): $(run_user /etc/profiles/per-user/patrikpersson/bin/agy --version 2>/dev/null | head -n 1)"
      else
        bad "antigravity (agy) failed to execute"
      fi

      if run_user /run/current-system/sw/bin/gh auth status >/dev/null 2>&1; then
        ok "gh: authenticated (github.com)"
      else
        bad "gh: not authenticated"
      fi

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
  # T3 Code's Antigravity ACP provider driver requires `node` on PATH.
  environment.systemPackages = [ t3Health pkgs.nodejs ];

  # Publish T3 Code over Tailscale HTTPS on :8444 (tailnet-only, never Funnel),
  # keeping nixbot's :443 UI and :8443 webhook Funnel completely separate.
  # Re-applied on boot and rebuild so Nix stays the source of truth.
  systemd.services.t3code-tailscale-serve = {
    description = "Expose T3 Code over Tailscale HTTPS on :8444 (tailnet only)";
    after = [ "tailscaled.service" ];
    wants = [ "tailscaled.service" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    path = [ config.services.tailscale.package ];
    script = ''
      for _ in $(seq 60); do
        tailscale status --json >/dev/null 2>&1 && break
        sleep 1
      done
      tailscale serve --bg --yes --https=8444 http://127.0.0.1:3773
    '';
  };

  # Declarative cgroup memory & OOM bulkheads (the NixOS equivalent of
  # `t3 service protect`, which cannot write into /etc/systemd/system on NixOS).
  # Reserves memory for the control plane + SSH/Tailscale and biases the kernel
  # OOM killer toward runaway agent builds (+200) over the supervisors (-900).
  systemd.slices.user.sliceConfig.MemoryLow = "2G";
  systemd.slices."user-1000".sliceConfig.MemoryLow = "2G";
  systemd.slices.system.sliceConfig.MemoryLow = "512M";

  systemd.services."user@1000" = {
    overrideStrategy = "asDropin";
    serviceConfig = {
      MemoryLow = "2G";
      OOMScoreAdjust = -900;
    };
  };

  systemd.services.tailscaled.serviceConfig = {
    MemoryLow = "256M";
    Nice = -10;
    CPUWeight = 1000;
    OOMScoreAdjust = -900;
  };

  systemd.services.sshd.serviceConfig = {
    MemoryLow = "256M";
    OOMScoreAdjust = -900;
  };
}
