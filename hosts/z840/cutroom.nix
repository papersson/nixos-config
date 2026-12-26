{ config, pkgs, ... }:

# Cutroom: always-on dailies review, diffing, and decision web app for
# `visually-explain` on z840.
#
#   - Listens on 0.0.0.0:8768 (blocked on raw LAN by nixos-fw; reachable directly
#     over the trusted `tailscale0` interface at `http://100.77.126.122:8768/`
#     with no MagicDNS/DoH dependency, matching `t3code.nix` on `:3773`) and also
#     publishes over Tailscale HTTPS on :8445 (`https://z840.tail7bf5b7.ts.net:8445/`,
#     tailnet-only, never Funnel), alongside nixbot (:443) and T3 Code (:8444).
#   - Serves shoots under `/tank/work/scratch/visually-explain` with live SSE
#     auto-refresh (`/api/events`) and per-film Feedback ready hooks.
#   - Runs directly from Python 3.12 + numpy + ffmpeg (no uv cold start) and
#     automatically prefers `~/Code/papershop/visually-explain` once merged.
let
  cutroomPython = pkgs.python312.withPackages (ps: [ ps.numpy ]);

  cutroomServe = pkgs.writeShellApplication {
    name = "cutroom-serve";
    runtimeInputs = [
      cutroomPython
      pkgs.ffmpeg
      config.services.tailscale.package
    ];
    text = ''
      app_dir="''${CUTROOM_APP_DIR:-}"
      if [ -z "$app_dir" ]; then
        for cand in \
          "/home/patrikpersson/Code/papershop/visually-explain" \
          "/tank/work/worktrees/papershop/t3-visually-explain-cut-c0cbab0164771bb0/visually-explain"
        do
          if [ -f "$cand/film/cutroom.py" ]; then
            app_dir="$cand"
            break
          fi
        done
      fi
      if [ -z "$app_dir" ] || [ ! -f "$app_dir/film/cutroom.py" ]; then
        echo "cutroom-serve: film/cutroom.py not found" >&2
        exit 1
      fi
      export PYTHONPATH="$app_dir''${PYTHONPATH:+:$PYTHONPATH}"
      export TMPDIR="''${TMPDIR:-/tank/work/tmp}"
      mkdir -p "$TMPDIR"
      exec python3 -m film.cutroom serve --host 0.0.0.0 --port 8768 "$@"
    '';
  };
in
{
  systemd.services.cutroom = {
    description = "Cutroom dailies review web app for visually-explain";
    after = [ "network-online.target" "zfs.target" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    environment = {
      HOME = "/home/patrikpersson";
      TMPDIR = "/tank/work/tmp";
      CUTROOM_ROOTS = "/tank/work/scratch/visually-explain";
    };
    serviceConfig = {
      Type = "simple";
      User = "patrikpersson";
      Group = "users";
      WorkingDirectory = "/tank/work/scratch/visually-explain";
      ExecStart = "${cutroomServe}/bin/cutroom-serve";
      Restart = "on-failure";
      RestartSec = 3;
      # Slice, Nice, and OOMScoreAdjust are consolidated in hosts/z840/resources.nix.
    };
  };

  # Publish Cutroom over Tailscale HTTPS on :8445 (tailnet-only, never Funnel).
  # Re-applied on boot and rebuild so Nix stays the source of truth.
  systemd.services.cutroom-tailscale-serve = {
    description = "Expose Cutroom over Tailscale HTTPS on :8445 (tailnet only)";
    after = [ "tailscaled.service" "cutroom.service" ];
    wants = [ "tailscaled.service" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      Restart = "on-failure";
      RestartSec = 10;
      TimeoutStartSec = 90;
    };
    path = [ config.services.tailscale.package pkgs.jq ];
    script = ''
      # The local API can return success while the backend is still in NoState.
      until tailscale status --json | jq -e '.BackendState == "Running"' >/dev/null; do
        sleep 1
      done
      tailscale serve --bg --yes --https=8445 http://127.0.0.1:8768
    '';
  };
}
