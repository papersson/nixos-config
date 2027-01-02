{ config, lib, pkgs, osConfig, ... }:
let
  server = osConfig.networking.hostName == "z840";
  src = ./scripts/labjob;
  # Keep the CLI, forced-command endpoint and worker on one immutable release.
  tools = pkgs.runCommand "labjob" { } ''
    mkdir -p "$out"
    cp ${src}/{labjob.py,source.py,worker.py,route.js,LABJOB.md} "$out/"
    sed -i '1c#!${pkgs.python3}/bin/python3 -I' "$out/labjob.py"
    chmod +x "$out/labjob.py"
    ${pkgs.python3}/bin/python3 -IB "$out/labjob.py" --help > /dev/null
  '';
in {
  home.file = {
    ".local/bin/labjob".source = "${tools}/labjob.py";
    ".local/share/labjob/labjob.py".source = "${tools}/labjob.py";
    ".local/share/labjob/worker.py".source = "${tools}/worker.py";
    ".local/share/labjob/source.py".source = "${tools}/source.py";
  } // lib.optionalAttrs (!server) {
    ".local/bin/tfind".source = pkgs.writeShellScript "tfind" (builtins.readFile ./scripts/labjob/tfind);
  };

  # Pin the worker key for interactive diagnostics too. The remote forced
  # command still permits only the labjob endpoint.
  programs.ssh.matchBlocks = if server then {
    t14.extraOptions = {
      UserKnownHostsFile = "${config.home.homeDirectory}/.local/share/labjob/hosts";
      StrictHostKeyChecking = "yes";
      UpdateHostKeys = "no";
    };
  } else {
    z840 = { hostname = "192.168.1.10"; user = config.home.username; };
  };

  systemd.user = lib.mkIf server {
    services.labjob-dispatch = {
      Unit.Description = "Dispatch queued homelab jobs";
      Service = {
        Type = "oneshot";
        Environment = "PATH=%h/.local/bin:/etc/profiles/per-user/%u/bin:/run/current-system/sw/bin";
        ExecStart = "%h/.local/bin/labjob tick";
        TimeoutStartSec = "10min";
      };
    };
    timers.labjob-dispatch = {
      Unit.Description = "Collect results and dispatch queued homelab jobs";
      Timer = { OnStartupSec = "10s"; OnUnitInactiveSec = "5s"; AccuracySec = "1s"; };
      Install.WantedBy = [ "timers.target" ];
    };
  };
}
