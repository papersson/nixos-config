{ config, ... }:

{
  sops.secrets.nut_password = {
    sopsFile = ../../secrets/z840-nut.yaml;
    restartUnits = [ "upsd.service" "upsmon.service" ];
  };

  power.ups = {
    enable = true;
    mode = "standalone";
    ups.cyberpower = {
      driver = "usbhid-ups";
      port = "auto";
      description = "CyberPower CP1600EPFCLCD";
      directives = [ "vendorid = 0764" "productid = 0601" "pollonly" ];
    };

    upsd.listen = [ { address = "127.0.0.1"; } ];
    users.upsmon = {
      passwordFile = config.sops.secrets.nut_password.path;
      upsmon = "primary";
    };
    # Let the UPS signal low battery so the reserve tracks actual load.
    upsmon.monitor.cyberpower = {
      system = "cyberpower@127.0.0.1";
      user = "upsmon";
      type = "primary";
    };
  };

  systemd.services.upsdrv.serviceConfig = {
    Restart = "on-failure";
    RestartSec = 10;
  };
  systemd.services.upsd.serviceConfig.Restart = "on-failure";
  systemd.services.upsmon.serviceConfig.Restart = "on-failure";
}
