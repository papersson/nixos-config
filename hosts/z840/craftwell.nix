{ config, pkgs, ... }:

# Caddy exposes only the voice routes. The private page and the relay
# must agree on who transcribes before the relay accepts any audio.
let
  root = "/var/lib/craftwell";
  guide = "/var/lib/craftwell-guide";
  python = pkgs.python3.withPackages (ps: [ ps.aiohttp ps.pillow ]);
  key = config.sops.secrets."craftwell/elevenlabs".path;
in
{
  sops.secrets."craftwell/elevenlabs" = {
    sopsFile = ../../secrets/z840-craftwell.yaml;
    restartUnits = [ "craftwell-voice.service" ];
  };

  users.groups.craftwell = { };
  users.users.craftwell = {
    isSystemUser = true;
    group = "craftwell";
  };
  systemd.tmpfiles.rules = [
    "d ${root} 0750 root craftwell -"
    "d ${root}/state 0700 craftwell craftwell -"
    "d ${guide} 0755 root root -"
  ];

  # Caddy is the only socket client. The guide additionally verifies device
  # ownership against tailscaled. It has no speech key or private project data.
  systemd.sockets.craftwell-guide = {
    description = "Private Craftwell guide socket";
    wantedBy = [ "sockets.target" ];
    socketConfig = {
      ListenStream = "/run/craftwell-guide.sock";
      SocketUser = config.services.caddy.user;
      SocketMode = "0600";
      RemoveOnStop = true;
    };
  };
  systemd.services.craftwell-guide = {
    description = "Craftwell design and research on explicit requests";
    requires = [ "craftwell-guide.socket" ];
    after = [ "craftwell-guide.socket" "tailscaled.service" ];
    unitConfig.ConditionPathExists = "${guide}/app/guide_server.py";
    path = [ pkgs.codex pkgs.tailscale ];
    environment = {
      HOME = "/home/patrikpersson";
      TMPDIR = "/tank/work/tmp";
      CLAUDE_CODE_TMPDIR = "/tank/work/tmp";
    };
    serviceConfig = {
      User = "patrikpersson";
      WorkingDirectory = "${guide}/app";
      ExecStart = "${python}/bin/python -B ${guide}/app/guide_server.py --origin https://craftwell.papersson.com";
      # Only the local app-server manages its existing ChatGPT sign-in.
      # Its ephemeral sessions must confirm isolation before seeing a turn.
      ProtectHome = "tmpfs";
      ProtectSystem = "strict";
      InaccessiblePaths = [ "/var/lib/craftwell" ];
      TemporaryFileSystem = [ "/tank:ro" ];
      BindPaths = [ "/home/patrikpersson/.codex" "/tank/work/tmp" ];
      PrivateTmp = true;
      PrivateDevices = true;
      ProtectProc = "invisible";
      ProtectKernelTunables = true;
      ProtectControlGroups = true;
      ProtectKernelModules = true;
      NoNewPrivileges = true;
      RestrictSUIDSGID = true;
      RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" "AF_NETLINK" ];
      UMask = "0077";
      LimitCORE = 0;
      MemoryMax = "2G";
      TasksMax = 384;
      TimeoutStopSec = 10;
    };
  };

  systemd.services.craftwell-voice = {
    description = "Private Craftwell speech relay";
    wantedBy = [ "multi-user.target" ];
    after = [ "network.target" ];
    unitConfig.ConditionPathExists = [
      "${root}/app/live_voice.py"
      "${root}/app/Craftwell.html"
    ];
    serviceConfig = {
      User = "craftwell";
      Group = "craftwell";
      WorkingDirectory = "${root}/app";
      LoadCredential = "elevenlabs:${key}";
      ExecStart = "${python}/bin/python -B ${root}/app/live_voice.py ${root}/app/Craftwell.html --origin https://craftwell.papersson.com --port 8098 --key-file %d/elevenlabs";
      Restart = "on-failure";
      RestartSec = 5;
      UMask = "0077";
      NoNewPrivileges = true;
      PrivateTmp = true;
      PrivateDevices = true;
      ProtectHome = true;
      ProtectSystem = "strict";
      LimitCORE = 0;
      TimeoutStopSec = 10;
    };
  };
}
