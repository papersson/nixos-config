{ config, lib, pkgs, ... }:

# Home Assistant on z840.
#
#   - Listens on :8123 (closed on LAN by nixos-fw; reachable directly over the
#     trusted `tailscale0` interface at `http://100.77.126.122:8123/`) and
#     published over Tailscale HTTPS on :8446
#     (`https://z840.tail7bf5b7.ts.net:8446/`, tailnet-only, never Funnel),
#     alongside nixbot (:443), T3 Code (:8444), and Cutroom (:8445).
#   - State lives in `/var/lib/hass` on the NVMe root so SQLite recorder writes
#     stay fast and off the spinning ZFS tank.
#   - `configuration.yaml` is Nix-managed; UI-created automations/scripts/scenes
#     and integration auth tokens (`.storage/`) remain mutable under `/var/lib/hass`.
#   - UDP 5353 (mDNS) is opened on `eno1` only so zeroconf auto-discovers LAN
#     devices (Hue Bridge, Sony Bravia, Siemens Home Connect).
{
  services.home-assistant = {
    enable = true;
    openFirewall = false;

    extraComponents = [
      # Core, discovery, companion apps, AI/MCP
      "default_config"
      "isal"
      "met"
      "mobile_app"
      "mcp_server"
      "zeroconf"
      "ssdp"
      "dhcp"
      "radio_browser"
      "backup"

      # LAN devices
      "hue"
      "braviatv"
      "androidtv_remote"
      "cast"
      "home_connect"
      "playstation_network"

      # z840 media & monitoring stack
      "jellyfin"
      "qbittorrent"
      "radarr"
      "sonarr"
      "systemmonitor"
      "ping"
      "smhi"
      "sun"
      "uptime"
      "rest"
      "command_line"
      "webhook"
    ];

    config = {
      default_config = { };

      homeassistant = {
        name = "Home";
        unit_system = "metric";
        time_zone = "Europe/Stockholm";
        country = "SE";
        currency = "SEK";
        external_url = "https://z840.tail7bf5b7.ts.net:8446";
        internal_url = "https://z840.tail7bf5b7.ts.net:8446";
      };

      http = {
        use_x_forwarded_for = true;
        trusted_proxies = [
          "127.0.0.1"
          "::1"
        ];
      };

      # Keep UI-editable automations/scripts/scenes working alongside Nix-managed ones.
      "automation ui" = "!include automations.yaml";
      "script ui" = "!include scripts.yaml";
      "scene ui" = "!include scenes.yaml";
    };
  };

  # Ensure included YAML files exist before HA starts on a fresh state dir.
  systemd.tmpfiles.rules = [
    "f /var/lib/hass/automations.yaml 0644 hass hass - []"
    "f /var/lib/hass/scripts.yaml 0644 hass hass - {}"
    "f /var/lib/hass/scenes.yaml 0644 hass hass - []"
  ];

  # Allow mDNS multicast/responses on the home LAN interface so HA zeroconf
  # discovers the Hue Bridge, Sony Bravia, and Home Connect appliances.
  networking.firewall.interfaces.eno1.allowedUDPPorts = [ 5353 ];

  # Publish Home Assistant over Tailscale HTTPS on :8446 (tailnet-only, never Funnel).
  # Re-applied on boot and rebuild so Nix stays the source of truth.
  systemd.services.home-assistant-tailscale-serve = {
    description = "Expose Home Assistant over Tailscale HTTPS on :8446 (tailnet only)";
    after = [ "tailscaled.service" "home-assistant.service" ];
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
      tailscale serve --bg --yes --https=8446 http://127.0.0.1:8123
    '';
  };
}
