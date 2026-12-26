{ pkgs, ... }:
let
  tools = with pkgs; [ bash coreutils diffutils util-linux restic rclone jq ];
  health = pkgs.writeShellScriptBin "homelab-health" ''
    export PATH=/run/current-system/sw/bin:${pkgs.lib.makeBinPath tools}
    ${builtins.readFile ./homelab-health.sh}
  '';
in {
  sops.secrets.offsite_password.sopsFile = ../../secrets/z840-offsite.yaml;
  sops.secrets.offsite_drive.sopsFile = ../../secrets/z840-offsite.yaml;
  environment.systemPackages = [ health pkgs.restic pkgs.rclone ];
  systemd.services.mac-offsite = {
    description = "Verify and upload the sealed Mac export to Google Drive";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    unitConfig.RequiresMountsFor = [ "/tank/archive" "/tank/work" ];
    path = tools;
    serviceConfig = {
      Type = "oneshot";
      Nice = 12;
      UMask = "0077";
      StateDirectory = "homelab-drive";
      StateDirectoryMode = "0700";
      TimeoutStartSec = "36h";
    };
    restartIfChanged = false;
    script = ''
      set -eu
      D=/var/lib/homelab-drive
      umask 077
      # Keep the writable OAuth token cache across activations and refreshes.
      if ! test -s "$D/drive.conf"; then
        install -m 600 /run/secrets/offsite_drive "$D/drive.conf"
      fi
      test -e "$D/first-attempt" || touch "$D/first-attempt"
      ${builtins.readFile ./mac-offsite.sh}
    '';
  };
  systemd.timers.mac-offsite = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "8min";
      OnCalendar = "daily";
      OnUnitInactiveSec = "2h";
      Persistent = true;
    };
  };
  systemd.services.homelab-health = {
    description = "Check storage, UPS and offsite recovery status";
    serviceConfig = {
      Type = "oneshot";
      UMask = "0077";
      ExecStart = "${health}/bin/homelab-health --notify";
      SuccessExitStatus = [ 2 ];
    };
  };
  systemd.timers.homelab-health = {
    wantedBy = [ "timers.target" ];
    timerConfig = { OnBootSec = "3min"; OnUnitActiveSec = "2min"; AccuracySec = "10s"; };
  };
}
