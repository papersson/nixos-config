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
#   - `ha-notify "Title" "Message"` sends alerts from any local script or agent
#     to the `z840_notify` webhook.
let
  curl = "${pkgs.curl}/bin/curl";
  df = "${pkgs.coreutils}/bin/df";
  tail = "${pkgs.coreutils}/bin/tail";
  tr = "${pkgs.coreutils}/bin/tr";
  cat = "${pkgs.coreutils}/bin/cat";

  haNotify = pkgs.writeShellApplication {
    name = "ha-notify";
    runtimeInputs = [ pkgs.curl pkgs.jq ];
    text = ''
      if [ "$#" -lt 1 ]; then
        echo "usage: ha-notify <message> | ha-notify <title> <message>" >&2
        exit 2
      fi
      if [ "$#" -eq 1 ]; then
        title="z840"
        message="$1"
      else
        title="$1"
        shift
        message="$*"
      fi
      payload=$(jq -n --arg t "$title" --arg m "$message" '{title: $t, message: $m}')
      curl -sf --max-time 10 -X POST \
        -H "Content-Type: application/json" \
        -d "$payload" \
        http://127.0.0.1:8123/api/webhook/z840_notify >/dev/null
    '';
  };

  httpCheck = name: uniqueId: url: {
    name = name;
    unique_id = uniqueId;
    command = "${curl} -sfL --max-time 8 -o /dev/null '${url}' && echo ON || echo OFF";
    device_class = "connectivity";
    scan_interval = 120;
  };
in
{
  environment.systemPackages = [ haNotify ];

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
        customize = {
          "binary_sensor.192_168_1_112" = {
            friendly_name = "PlayStation 5";
            icon = "mdi:sony-playstation";
          };
          "binary_sensor.192_168_1_1" = {
            friendly_name = "Router (OpenWrt)";
            icon = "mdi:router-wireless";
          };
        };
      };

      http = {
        use_x_forwarded_for = true;
        trusted_proxies = [
          "127.0.0.1"
          "::1"
        ];
      };

      # Storage, ZFS health, and HTTP uptime probes on z840.
      command_line = [
        {
          sensor = {
            name = "z840 Root Disk Used";
            unique_id = "z840_root_disk_used";
            command = "${df} --output=pcent / | ${tail} -n 1 | ${tr} -dc '0-9'";
            unit_of_measurement = "%";
            state_class = "measurement";
            icon = "mdi:harddisk";
            scan_interval = 300;
          };
        }
        {
          sensor = {
            name = "z840 Tank Free";
            unique_id = "z840_tank_free_gb";
            command = "${df} --output=avail -BG /tank | ${tail} -n 1 | ${tr} -dc '0-9'";
            unit_of_measurement = "GB";
            state_class = "measurement";
            icon = "mdi:nas";
            scan_interval = 300;
          };
        }
        {
          sensor = {
            name = "z840 Tank Health";
            unique_id = "z840_tank_health";
            command = "${cat} /proc/spl/kstat/zfs/tank/state";
            icon = "mdi:database-check";
            scan_interval = 120;
          };
        }
        { binary_sensor = httpCheck "study.lindenphysio.com" "uptime_study_lindenphysio" "https://study.lindenphysio.com"; }
        { binary_sensor = httpCheck "Jellyfin Service" "uptime_jellyfin" "http://127.0.0.1:8096/health"; }
        { binary_sensor = httpCheck "Seerr Service" "uptime_seerr" "http://127.0.0.1:5055/api/v1/status"; }
        { binary_sensor = httpCheck "Cutroom Service" "uptime_cutroom" "http://127.0.0.1:8768/"; }
        { binary_sensor = httpCheck "T3 Code Service" "uptime_t3code" "http://127.0.0.1:3773/"; }
      ];

      # Reusable alert router: always posts a persistent HA notification and
      # pushes to Pixel 10 Pro automatically once the Companion app is signed in.
      "script manual" = {
        notify_patrik = {
          alias = "Notify Patrik";
          mode = "parallel";
          fields = {
            title = {
              description = "Notification title";
              example = "z840";
            };
            message = {
              description = "Notification body";
              example = "Check server";
            };
            notification_id = {
              description = "Optional deduplication id";
              example = "disk_alert";
            };
          };
          sequence = [
            {
              action = "persistent_notification.create";
              data = {
                title = "{{ title | default('Home Assistant') }}";
                message = "{{ message }}";
                notification_id = "{{ notification_id | default('ha_alert_' ~ now().timestamp() | int) }}";
              };
            }
            {
              action = "notify.mobile_app_pixel_10_pro";
              continue_on_error = true;
              data = {
                title = "{{ title | default('Home Assistant') }}";
                message = "{{ message }}";
              };
            }
          ];
        };
      };

      # Declarative automations (UI-created automations remain under `automation ui`).
      "automation manual" = [
        {
          id = "ps5_throttle_qbittorrent";
          alias = "PS5 on -> throttle qBittorrent";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = "binary_sensor.192_168_1_112";
              to = "on";
              for = "00:00:15";
            }
          ];
          actions = [
            {
              action = "switch.turn_on";
              target.entity_id = "switch.qbittorrent_alternative_speed";
            }
          ];
        }
        {
          id = "ps5_unthrottle_qbittorrent";
          alias = "PS5 off -> restore qBittorrent speed";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = "binary_sensor.192_168_1_112";
              to = "off";
              for = "00:02:00";
            }
          ];
          actions = [
            {
              action = "switch.turn_off";
              target.entity_id = "switch.qbittorrent_alternative_speed";
            }
          ];
        }
        {
          id = "qbittorrent_download_finished";
          alias = "qBittorrent download finished -> notify";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = "sensor.qbittorrent_active_torrents";
              to = "0";
            }
          ];
          conditions = [
            {
              condition = "template";
              value_template = "{{ trigger.from_state is not none and (trigger.from_state.state | int(0)) > 0 and (states('sensor.qbittorrent_errored_torrents') | int(0)) == 0 }}";
            }
          ];
          actions = [
            {
              action = "script.notify_patrik";
              data = {
                title = "Download finished";
                message = "qBittorrent finished active downloads — check Jellyfin.";
                notification_id = "qbit_finished";
              };
            }
          ];
        }
        {
          id = "qbittorrent_problem_alert";
          alias = "qBittorrent VPN/error alert";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = "sensor.qbittorrent_connection_status";
              from = "connected";
              for = "00:05:00";
            }
            {
              trigger = "numeric_state";
              entity_id = "sensor.qbittorrent_errored_torrents";
              above = 0;
              for = "00:05:00";
            }
          ];
          actions = [
            {
              action = "script.notify_patrik";
              data = {
                title = "qBittorrent needs attention";
                message = "Connection: {{ states('sensor.qbittorrent_connection_status') }}, errored torrents: {{ states('sensor.qbittorrent_errored_torrents') }}.";
                notification_id = "qbit_problem";
              };
            }
          ];
        }
        {
          id = "z840_disk_space_alert";
          alias = "z840 disk space alert";
          mode = "single";
          triggers = [
            {
              trigger = "numeric_state";
              entity_id = "sensor.z840_root_disk_used";
              above = 85;
              for = "00:05:00";
            }
            {
              trigger = "numeric_state";
              entity_id = "sensor.z840_tank_free";
              below = 2000;
              for = "00:05:00";
            }
          ];
          actions = [
            {
              action = "script.notify_patrik";
              data = {
                title = "z840 low disk space";
                message = "Root / is at {{ states('sensor.z840_root_disk_used') }}%, ZFS tank has {{ states('sensor.z840_tank_free') }} GB free.";
                notification_id = "z840_disk";
              };
            }
          ];
        }
        {
          id = "z840_tank_health_alert";
          alias = "z840 ZFS tank unhealthy alert";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = "sensor.z840_tank_health";
              from = "ONLINE";
              for = "00:02:00";
            }
          ];
          conditions = [
            {
              condition = "template";
              value_template = "{{ states('sensor.z840_tank_health') not in ['ONLINE', 'unknown', 'unavailable'] }}";
            }
          ];
          actions = [
            {
              action = "script.notify_patrik";
              data = {
                title = "ZFS tank health warning";
                message = "Pool tank state is {{ states('sensor.z840_tank_health') }} (expected ONLINE).";
                notification_id = "z840_tank_health";
              };
            }
          ];
        }
        {
          id = "service_down_alert";
          alias = "Service down alert";
          mode = "parallel";
          triggers = [
            {
              trigger = "state";
              entity_id = [
                "binary_sensor.study_lindenphysio_com"
                "binary_sensor.jellyfin_service"
                "binary_sensor.seerr_service"
                "binary_sensor.cutroom_service"
                "binary_sensor.t3_code_service"
              ];
              from = "on";
              to = "off";
              for = "00:03:00";
            }
          ];
          actions = [
            {
              action = "script.notify_patrik";
              data = {
                title = "Service down: {{ trigger.to_state.name }}";
                message = "{{ trigger.to_state.name }} has been unreachable for 3 minutes.";
                notification_id = "svc_{{ trigger.entity_id }}";
              };
            }
          ];
        }
        {
          id = "service_recovered_alert";
          alias = "Service recovered alert";
          mode = "parallel";
          triggers = [
            {
              trigger = "state";
              entity_id = [
                "binary_sensor.study_lindenphysio_com"
                "binary_sensor.jellyfin_service"
                "binary_sensor.seerr_service"
                "binary_sensor.cutroom_service"
                "binary_sensor.t3_code_service"
              ];
              from = "off";
              to = "on";
            }
          ];
          actions = [
            {
              action = "persistent_notification.dismiss";
              data.notification_id = "svc_{{ trigger.entity_id }}";
            }
          ];
        }
        {
          id = "z840_webhook_notify";
          alias = "Webhook z840_notify -> notify Patrik";
          mode = "parallel";
          triggers = [
            {
              trigger = "webhook";
              webhook_id = "z840_notify";
              allowed_methods = [ "POST" ];
              local_only = false;
            }
          ];
          actions = [
            {
              action = "script.notify_patrik";
              data = {
                title = "{{ trigger.json.title | default('z840') }}";
                message = "{{ trigger.json.message | default('Notification from z840') }}";
              };
            }
          ];
        }
      ];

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
