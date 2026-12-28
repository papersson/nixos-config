{ config, pkgs, ... }:

# Only the voice routes go to this service. The standalone app works even if
# the relay is stopped. Keep the executable release and mutable allowance
# outside the web root, and never initialize a new trial at boot.
let
  root = "/var/lib/craftwell";
  python = pkgs.python3.withPackages (ps: [ ps.aiohttp ps.pillow ]);
  key = config.sops.secrets."craftwell/elevenlabs".path;
  model = pkgs.fetchurl {
    url = "https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/ggml-base.en-q5_1.bin";
    sha256 = "4baf70dd0d7c4247ba2b81fafd9c01005ac77c2f9ef064e00dcf195d0e2fdd2f";
  };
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
  ];

  systemd.services.craftwell-voice = {
    description = "Private Craftwell speech relay";
    wantedBy = [ "multi-user.target" ];
    after = [ "network.target" ];
    unitConfig.ConditionPathExists = [
      "${root}/app/live_voice.py"
      "${root}/state/trial.sqlite3"
    ];
    path = [ pkgs.ffmpeg pkgs.whisper-cpp ];
    environment.LIVE_WHISPER_MODEL = model;
    serviceConfig = {
      User = "craftwell";
      Group = "craftwell";
      WorkingDirectory = "${root}/app";
      LoadCredential = "elevenlabs:${key}";
      ExecStart = "${python}/bin/python -B ${root}/app/live_voice.py ${root}/app/Craftwell.html --origin https://craftwell.papersson.com --port 8098 --local-hearing --key-file %d/elevenlabs --state ${root}/state/trial.sqlite3";
      Restart = "on-failure";
      RestartSec = 5;
      UMask = "0077";
      NoNewPrivileges = true;
      PrivateTmp = true;
      PrivateDevices = true;
      ProtectHome = true;
      ProtectSystem = "strict";
      ReadWritePaths = [ "${root}/state" ];
      LimitCORE = 0;
      TimeoutStopSec = 10;
    };
  };
}
