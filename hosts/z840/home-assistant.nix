{ config, lib, pkgs, ... }:

# Home Assistant on z840.
#
#   - Listens on :8123 (closed on LAN by nixos-fw; reachable directly over the
#     trusted `tailscale0` interface at `http://100.77.126.122:8123/`) and
#     published over tailnet-only HTTPS at `https://home.papersson.com/` via
#     Caddy (`hosts/z840/tailnet-proxy.nix`, never exposed to the public internet).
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

  haGrocery = pkgs.writeShellApplication {
    name = "ha-grocery";
    runtimeInputs = [ pkgs.curl pkgs.jq ];
    text = ''
      spec=""
      if [ "''${1:-}" = "--spec" ]; then
        if [ "$#" -lt 3 ]; then
          echo "usage: ha-grocery [--spec <note>] <item> [item ...]" >&2
          exit 2
        fi
        spec="$2"
        shift 2
      fi
      if [ "$#" -lt 1 ]; then
        echo "usage: ha-grocery [--spec <note>] <item> [item ...]" >&2
        exit 2
      fi
      for item in "$@"; do
        payload=$(jq -n --arg i "$item" --arg d "$spec" '{item: $i, description: $d}')
        curl -sf --max-time 10 -X POST \
          -H "Content-Type: application/json" \
          -d "$payload" \
          http://127.0.0.1:8123/api/webhook/z840_grocery >/dev/null
      done
    '';
  };

  homeOpsDashboard = pkgs.writeText "home-ops-dashboard.yaml" (builtins.toJSON {
    title = "Home & z840";
    views = [
      {
        title = "Home & z840";
        path = "home-ops";
        type = "masonry";
        cards = [
          {
            type = "gauge";
            entity = "sensor.z840_root_disk_used";
            name = "z840 NVMe Root (/)";
            min = 0;
            max = 100;
            needle = true;
            severity = {
              green = 0;
              yellow = 75;
              red = 85;
            };
          }
          {
            type = "entities";
            title = "z840 & Uptime";
            show_header_toggle = false;
            entities = [
              { entity = "sensor.z840_tank_health"; name = "ZFS Tank Health"; }
              { entity = "sensor.z840_tank_free"; name = "ZFS Tank Free"; }
              { entity = "binary_sensor.study_lindenphysio_com"; name = "study.lindenphysio.com"; }
              { entity = "binary_sensor.jellyfin_service"; name = "Jellyfin"; }
              { entity = "binary_sensor.seerr_service"; name = "Seerr"; }
              { entity = "binary_sensor.cutroom_service"; name = "Cutroom"; }
              { entity = "binary_sensor.t3_code_service"; name = "T3 Code"; }
              { entity = "binary_sensor.192_168_1_1"; name = "Router (OpenWrt)"; }
            ];
          }
          {
            type = "entities";
            title = "Downloads & PS5";
            show_header_toggle = false;
            entities = [
              { entity = "binary_sensor.192_168_1_112"; name = "PlayStation 5"; }
              { entity = "switch.qbittorrent_alternative_speed"; name = "qBittorrent Throttle (10 KB/s)"; }
              { entity = "sensor.qbittorrent_connection_status"; name = "VPN Connection"; }
              { entity = "sensor.qbittorrent_status"; name = "Status"; }
              { entity = "sensor.qbittorrent_active_torrents"; name = "Active Torrents"; }
              { entity = "sensor.qbittorrent_download_speed"; name = "Download Speed"; }
              { entity = "sensor.qbittorrent_errored_torrents"; name = "Errored Torrents"; }
              { entity = "sensor.sonarr_upcoming"; name = "Sonarr Upcoming"; }
            ];
          }
          {
            type = "entities";
            title = "Apartment Lights";
            show_header_toggle = true;
            entities = [
              { entity = "light.kontor"; name = "Kontor"; }
              { entity = "light.kok_bank"; name = "Kök Bänk"; }
              { entity = "light.kok_fonster"; name = "Kök Fönster"; }
              { entity = "light.vardagsrum"; name = "Vardagsrum"; }
              { entity = "light.hall"; name = "Hall"; }
              { entity = "light.sovrum"; name = "Sovrum"; }
            ];
          }
          {
            type = "entities";
            title = "Quick Scenes";
            show_header_toggle = false;
            entities = [
              { entity = "scene.office_concentrate"; name = "Office Concentrate"; }
              { entity = "scene.home_relax"; name = "Home Relax"; }
              { entity = "scene.home_rest"; name = "Home Rest"; }
            ];
          }
          {
            type = "todo-list";
            entity = "todo.home";
            title = "Groceries (Bring!)";
          }
          {
            type = "weather-forecast";
            entity = "weather.forecast_malmo";
            name = "Malmö";
          }
          {
            type = "entities";
            title = "Active Automations";
            show_header_toggle = false;
            entities = [
              { entity = "automation.ps5_on_throttle_qbittorrent"; secondary_info = "last-triggered"; }
              { entity = "automation.ps5_off_restore_qbittorrent_speed"; secondary_info = "last-triggered"; }
              { entity = "automation.qbittorrent_download_finished_notify"; secondary_info = "last-triggered"; }
              { entity = "automation.qbittorrent_vpn_error_alert"; secondary_info = "last-triggered"; }
              { entity = "automation.z840_disk_space_alert"; secondary_info = "last-triggered"; }
              { entity = "automation.z840_zfs_tank_unhealthy_alert"; secondary_info = "last-triggered"; }
              { entity = "automation.service_down_alert"; secondary_info = "last-triggered"; }
              { entity = "automation.webhook_z840_notify_notify_patrik"; secondary_info = "last-triggered"; }
              { entity = "automation.hue_dimmer_long_press_off_all_lights_off"; secondary_info = "last-triggered"; }
              { entity = "automation.hue_swedish_winter_warm_down_active_lights_only"; secondary_info = "last-triggered"; }
              { entity = "automation.ps5_on_after_sunset_dim_living_room"; secondary_info = "last-triggered"; }
              { entity = "automation.ps5_off_restore_living_room_light"; secondary_info = "last-triggered"; }
              { entity = "automation.living_room_tv_playing_after_sunset_dim_living_room"; secondary_info = "last-triggered"; }
              { entity = "automation.living_room_tv_paused_stopped_restore_living_room_light"; secondary_info = "last-triggered"; }
              { entity = "automation.away_all_lights_off"; secondary_info = "last-triggered"; }
              { entity = "automation.arrive_home_after_dark_hall_living_room_on"; secondary_info = "last-triggered"; }
            ];
          }
        ];
      }
    ];
  });

  httpCheck = name: uniqueId: url: {
    name = name;
    unique_id = uniqueId;
    command = "${curl} -sfL --max-time 8 -o /dev/null '${url}' && echo ON || echo OFF";
    device_class = "connectivity";
    scan_interval = 120;
  };
in
{
  environment.systemPackages = [ haNotify haGrocery ];

  services.home-assistant = {
    enable = true;
    openFirewall = false;

    # Backport bring-api 1.1.2's optional Content fields into 1.1.1 so Bring!'s
    # 2026 activity timeline (`content: {}`) does not crash deserialization.
    package = pkgs.home-assistant.override {
      packageOverrides = _self: super: {
        bring-api = super.bring-api.overridePythonAttrs (old: {
          postPatch = (old.postPatch or "") + ''
            substituteInPlace bring_api/types.py \
              --replace-fail \
                $'    urgent: bool\n    convenient: bool\n    discounted: bool' \
                $'    urgent: bool | None = False\n    convenient: bool | None = False\n    discounted: bool | None = False\n    uuid: str | None = None\n    source: str | None = None\n    companyBrn: str | None = None\n    newItemSection: str | None = None\n    newItemIcon: str | None = None\n    activeFrom: datetime | None = None\n    activeTo: datetime | None = None'
          '';
        });
      };
    };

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

      # Shared household workflows
      "bring"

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
        external_url = "https://home.papersson.com";
        internal_url = "https://home.papersson.com";
        customize = {
          "binary_sensor.192_168_1_112" = {
            friendly_name = "PlayStation 5";
            icon = "mdi:sony-playstation";
          };
          "binary_sensor.192_168_1_1" = {
            friendly_name = "Router (OpenWrt)";
            icon = "mdi:router-wireless";
          };
          "media_player.living_room_tv_2" = {
            friendly_name = "Living Room TV (Jellyfin)";
            icon = "mdi:movie-play";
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

        add_grocery_item = {
          alias = "Add grocery item to Bring! (deduplicated)";
          mode = "queued";
          max = 30;
          fields = {
            item = {
              description = "Item name to add to Bring! Home list";
              example = "Olive oil";
            };
            description = {
              description = "Optional Bring! specification (quantity/brand)";
              example = "500 ml";
            };
          };
          sequence = [
            {
              action = "todo.get_items";
              target.entity_id = "todo.home";
              data.status = "needs_action";
              response_variable = "grocery_list";
            }
            {
              variables = {
                wanted = "{{ item | default('') | trim }}";
                wanted_lower = "{{ wanted | lower }}";
                existing_lower = "{{ grocery_list['todo.home']['items'] | map(attribute='summary') | map('trim') | map('lower') | list }}";
                spec = "{{ description | default('') | trim }}";
              };
            }
            {
              condition = "template";
              value_template = "{{ wanted | length > 0 and wanted_lower not in existing_lower }}";
            }
            {
              choose = [
                {
                  conditions = [
                    {
                      condition = "template";
                      value_template = "{{ spec | length > 0 }}";
                    }
                  ];
                  sequence = [
                    {
                      action = "todo.add_item";
                      target.entity_id = "todo.home";
                      data = {
                        item = "{{ wanted }}";
                        description = "{{ spec }}";
                      };
                    }
                  ];
                }
              ];
              default = [
                {
                  action = "todo.add_item";
                  target.entity_id = "todo.home";
                  data = {
                    item = "{{ wanted }}";
                  };
                }
              ];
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
        {
          id = "z840_webhook_grocery";
          alias = "Webhook z840_grocery -> add to Bring! (deduplicated)";
          mode = "queued";
          max = 30;
          triggers = [
            {
              trigger = "webhook";
              webhook_id = "z840_grocery";
              allowed_methods = [ "POST" ];
              local_only = true;
            }
          ];
          actions = [
            {
              action = "script.add_grocery_item";
              data = {
                item = "{{ trigger.json.item | default('') }}";
                description = "{{ trigger.json.description | default('') }}";
              };
            }
          ];
        }
        {
          id = "hue_dimmer_goodnight_all_off";
          alias = "Hue dimmer long-press off -> all lights off";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = "event.hue_dimmer_switch_1_button_4";
            }
          ];
          conditions = [
            {
              condition = "template";
              value_template = "{{ state_attr('event.hue_dimmer_switch_1_button_4', 'event_type') == 'long_press' }}";
            }
          ];
          actions = [
            {
              action = "light.turn_off";
              target.entity_id = "light.home";
              data.transition = 2;
            }
          ];
        }
        {
          id = "hue_evening_warm_down";
          alias = "Hue Swedish winter warm-down (active lights only)";
          mode = "single";
          triggers = [
            {
              trigger = "sun";
              event = "sunset";
              offset = "-00:15:00";
              id = "dusk";
            }
            {
              trigger = "time";
              at = "21:00:00";
              id = "night";
            }
          ];
          variables = {
            active_lights = "{{ ['light.kontor', 'light.kok_bank', 'light.kok_fonster', 'light.vardagsrum', 'light.hall'] | select('is_state', 'on') | list }}";
          };
          conditions = [
            {
              condition = "template";
              value_template = "{{ active_lights | length > 0 }}";
            }
          ];
          actions = [
            {
              choose = [
                {
                  conditions = [
                    {
                      condition = "trigger";
                      id = "dusk";
                    }
                  ];
                  sequence = [
                    {
                      action = "light.turn_on";
                      target.entity_id = "{{ active_lights }}";
                      data = {
                        color_temp_kelvin = 2700;
                        transition = 60;
                      };
                    }
                  ];
                }
                {
                  conditions = [
                    {
                      condition = "trigger";
                      id = "night";
                    }
                  ];
                  sequence = [
                    {
                      action = "light.turn_on";
                      target.entity_id = "{{ active_lights }}";
                      data = {
                        color_temp_kelvin = 2300;
                        brightness_pct = 50;
                        transition = 60;
                      };
                    }
                  ];
                }
              ];
            }
          ];
        }
        {
          id = "hue_ps5_gaming_dim";
          alias = "PS5 on after sunset -> dim living room";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = "binary_sensor.192_168_1_112";
              to = "on";
              for = "00:00:15";
            }
          ];
          conditions = [
            {
              condition = "state";
              entity_id = "sun.sun";
              state = "below_horizon";
            }
            {
              condition = "state";
              entity_id = "light.vardagsrum";
              state = "on";
            }
          ];
          actions = [
            {
              action = "light.turn_on";
              target.entity_id = "light.vardagsrum";
              data = {
                brightness_pct = 25;
                color_temp_kelvin = 2400;
                transition = 5;
              };
            }
          ];
        }
        {
          id = "hue_ps5_gaming_restore";
          alias = "PS5 off -> restore living room light";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = "binary_sensor.192_168_1_112";
              to = "off";
              for = "00:02:00";
            }
          ];
          conditions = [
            {
              condition = "state";
              entity_id = "light.vardagsrum";
              state = "on";
            }
            {
              condition = "time";
              before = "23:30:00";
            }
          ];
          actions = [
            {
              action = "light.turn_on";
              target.entity_id = "light.vardagsrum";
              data = {
                brightness_pct = 65;
                color_temp_kelvin = 2600;
                transition = 3;
              };
            }
          ];
        }
        {
          id = "hue_tv_movie_dim";
          alias = "Living Room TV playing after sunset -> dim living room";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = [
                "media_player.living_room_tv"
                "media_player.living_room_tv_2"
              ];
              to = "playing";
              for = "00:00:15";
            }
          ];
          conditions = [
            {
              condition = "state";
              entity_id = "sun.sun";
              state = "below_horizon";
            }
            {
              condition = "state";
              entity_id = "light.vardagsrum";
              state = "on";
            }
            {
              condition = "template";
              value_template = "{{ trigger.to_state is not none and trigger.to_state.attributes.get('app_name') not in ['Spotify', 'YouTube Music', 'Tidal', 'Apple Music', 'SoundCloud'] and not trigger.to_state.attributes.get('media_artist') }}";
            }
          ];
          actions = [
            {
              action = "light.turn_on";
              target.entity_id = "light.vardagsrum";
              data = {
                brightness_pct = 20;
                color_temp_kelvin = 2300;
                transition = 5;
              };
            }
          ];
        }
        {
          id = "hue_tv_movie_restore";
          alias = "Living Room TV paused/stopped -> restore living room light";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = [
                "media_player.living_room_tv"
                "media_player.living_room_tv_2"
              ];
              from = "playing";
              for = "00:00:45";
            }
          ];
          conditions = [
            {
              condition = "state";
              entity_id = "light.vardagsrum";
              state = "on";
            }
            {
              condition = "state";
              entity_id = "binary_sensor.192_168_1_112";
              state = "off";
            }
            {
              condition = "template";
              value_template = "{{ not is_state('media_player.living_room_tv', 'playing') and not is_state('media_player.living_room_tv_2', 'playing') }}";
            }
            {
              condition = "time";
              before = "23:30:00";
            }
            {
              condition = "template";
              value_template = "{{ trigger.from_state is not none and trigger.from_state.attributes.get('app_name') not in ['Spotify', 'YouTube Music', 'Tidal', 'Apple Music', 'SoundCloud'] and not trigger.from_state.attributes.get('media_artist') }}";
            }
          ];
          actions = [
            {
              action = "light.turn_on";
              target.entity_id = "light.vardagsrum";
              data = {
                brightness_pct = 65;
                color_temp_kelvin = 2600;
                transition = 3;
              };
            }
          ];
        }
        {
          id = "hue_away_all_off";
          alias = "Everyone away -> all lights off (enable once both tracked)";
          initial_state = false;
          mode = "single";
          triggers = [
            {
              trigger = "numeric_state";
              entity_id = "zone.home";
              below = 1;
              for = "00:05:00";
            }
          ];
          actions = [
            {
              action = "light.turn_off";
              target.entity_id = "light.home";
              data.transition = 3;
            }
          ];
        }
        {
          id = "hue_welcome_home_after_dark";
          alias = "Arrive home after dark -> hall & living room on (if dark)";
          mode = "single";
          triggers = [
            {
              trigger = "state";
              entity_id = "person.patrik";
              from = "not_home";
              to = "home";
            }
          ];
          conditions = [
            {
              condition = "state";
              entity_id = "sun.sun";
              state = "below_horizon";
            }
            {
              condition = "state";
              entity_id = "light.hall";
              state = "off";
            }
            {
              condition = "state";
              entity_id = "light.vardagsrum";
              state = "off";
            }
          ];
          actions = [
            {
              action = "light.turn_on";
              target.entity_id = "light.hall";
              data = {
                brightness_pct = 60;
                color_temp_kelvin = 2700;
                transition = 3;
              };
            }
            {
              action = "light.turn_on";
              target.entity_id = "light.vardagsrum";
              data = {
                brightness_pct = 45;
                color_temp_kelvin = 2600;
                transition = 3;
              };
            }
          ];
        }
      ];

      # Clean, Nix-managed ops + home dashboard in the sidebar (Overview remains UI-editable).
      lovelace = {
        mode = "storage";
        dashboards."home-ops" = {
          mode = "yaml";
          title = "Home & z840";
          icon = "mdi:home-analytics";
          show_in_sidebar = true;
          filename = "dashboards/home-ops.yaml";
        };
      };

      # Keep UI-editable automations/scripts/scenes working alongside Nix-managed ones.
      "automation ui" = "!include automations.yaml";
      "script ui" = "!include scripts.yaml";
      "scene ui" = "!include scenes.yaml";
    };
  };

  # Ensure included YAML files exist before HA starts on a fresh state dir.
  systemd.tmpfiles.rules = [
    "d /var/lib/hass/dashboards 0755 hass hass -"
    "L+ /var/lib/hass/dashboards/home-ops.yaml - - - - ${homeOpsDashboard}" 
    "f /var/lib/hass/automations.yaml 0644 hass hass - []"
    "f /var/lib/hass/scripts.yaml 0644 hass hass - {}"
    "f /var/lib/hass/scenes.yaml 0644 hass hass - []"
  ];

  # Allow mDNS multicast/responses on the home LAN interface so HA zeroconf
  # discovers the Hue Bridge, Sony Bravia, and Home Connect appliances.
  networking.firewall.interfaces.eno1.allowedUDPPorts = [ 5353 ];
}
