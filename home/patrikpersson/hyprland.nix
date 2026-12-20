{ pkgs, lib, catp, ... }:

let
  # Switch every monitor to "row" N (1–3) of its workspace triplet in
  # one keypress: ws 1/4/7 → row 1, 2/5/8 → row 2, 3/6/9 → row 3. Works
  # per-monitor from whatever each one is currently showing, so it is
  # correct with or without the dock (undocked, the single monitor just
  # moves within its own triplet). Focus returns to the monitor that
  # had it before the switch.
  wsRow = pkgs.writeShellScript "hypr-ws-row" ''
    set -eu
    row=$1
    jq=${pkgs.jq}/bin/jq
    monitors=$(hyprctl monitors -j)
    focused=$(printf '%s' "$monitors" | $jq -r '.[] | select(.focused) | .name')
    batch=""
    for entry in $(printf '%s' "$monitors" | $jq -r '.[] | "\(.name):\(.activeWorkspace.id)"'); do
      name=''${entry%%:*}; ws=''${entry##*:}
      target=$(( (ws - 1) / 3 * 3 + row ))
      batch="$batch dispatch focusmonitor $name; dispatch workspace $target;"
    done
    hyprctl --batch "$batch dispatch focusmonitor $focused"
  '';
in
{
  wayland.windowManager.hyprland = {
    # The system module installs Hyprland + portal. package/portalPackage
    # = null here tells home-manager to only write the conf file.
    enable = true;
    package = null;
    portalPackage = null;

    # Hyprland plugins. Built against pkgs.hyprland in the same nixpkgs
    # as the running compositor, so the ABI matches. hyprpm is not used —
    # it rebuilds plugins at runtime against the wrong glibc on NixOS.
    plugins = with pkgs.hyprlandPlugins; [
      hyprexpo    # workspace overview grid, bound to $mod+grave below
      hyprtrails  # subtle motion trail behind moving windows
    ];

    # Propagate the full session env (DBUS_SESSION_BUS_ADDRESS,
    # WAYLAND_DISPLAY, XDG_*) into systemd user units. Without this,
    # waybar / mako / hyprpaper start with a stale env and misbehave.
    systemd.variables = [ "--all" ];

    settings = {
      "$mod" = "SUPER";

      # Monitor layout, left to right: laptop · LG 4K · Acer 1440p.
      # Externals are matched by `desc:` rather than DP-N connector
      # index — the index shifts when the dock re-enumerates, the
      # description doesn't. The desc strings are deliberately trimmed
      # to a unique *prefix*: Hyprland does partial matching, and the
      # Acer's full description ends in "#ASNuK+hpntPd" — a literal `#`
      # that Hyprland's parser treats as a line comment, silently
      # truncating the monitor line. Keep these prefixes `#`-free.
      # Positions are in *scaled* (logical) pixels:
      #   eDP-1  1920×1200 @1.25  → 1536×960 logical, at 0,240
      #   DP-3   3840×2160 @1.5   → 2560×1440 logical, at 1536,0
      #   DP-4   2560×1440 @1     → 2560×1440 logical, at 4096,0
      # The laptop gets y=240 so its 960px-tall logical area is centred
      # against the 1440px monitors — cursor crosses edges mid-height.
      # The Acer is a 144 Hz panel; `preferred` picks 60, so pin @144.
      # Trailing catch-all keeps any unknown display usable at 1×.
      monitor = [
        "eDP-1, 1920x1200@60, 0x240, 1.25"
        "desc:LG Electronics LG HDR 4K, 3840x2160@60, 1536x0, 1.5"
        "desc:Acer Technologies XB271HU, 2560x1440@144, 4096x0, 1"
        ", preferred, auto, 1"
      ];

      # Workspaces are pinned to monitors: 1–3 laptop, 4–6 the 4K,
      # 7–9 the Acer. `default:true` makes each monitor open on the
      # first of its range. Terminals live on the 4K (ws 4–6), browser
      # on the Acer (ws 7–9), laptop is the spare (ws 1–3). When the
      # dock is absent these rules simply fall back to the laptop.
      workspace = [
        "1, monitor:eDP-1, default:true"
        "2, monitor:eDP-1"
        "3, monitor:eDP-1"
        "4, monitor:desc:LG Electronics LG HDR 4K, default:true"
        "5, monitor:desc:LG Electronics LG HDR 4K"
        "6, monitor:desc:LG Electronics LG HDR 4K"
        "7, monitor:desc:Acer Technologies XB271HU, default:true"
        "8, monitor:desc:Acer Technologies XB271HU"
        "9, monitor:desc:Acer Technologies XB271HU"
      ];

      # Cursor size — Hyprland reads these env vars at startup. XCURSOR
      # covers XWayland + most apps; HYPRCURSOR is the newer Hyprland-
      # native format if a matching theme is installed (we use XCursor).
      env = [
        "XCURSOR_SIZE,24"
        "HYPRCURSOR_SIZE,24"
      ];

      # Look-and-feel values are the upstream defaults from
      # github.com/hyprwm/Hyprland/blob/main/example/hyprland.lua,
      # tightened on `gaps_out` because 20px is wasteful at 1920×1200.
      general = {
        gaps_in = 5;
        gaps_out = 10;
        border_size = 2;
        "col.active_border" = "rgba(5e81acff) rgba(81a1c1ff) 45deg";
        "col.inactive_border" = "rgba(2e3440aa)";
        resize_on_border = true;
        allow_tearing = false;
        layout = "dwindle";
      };

      decoration = {
        rounding = 8;
        rounding_power = 2;
        active_opacity = 1.0;
        inactive_opacity = 1.0;
        shadow = {
          enabled = true;
          range = 4;
          render_power = 3;
          color = "rgba(1a1a1aee)";
        };
        blur = {
          enabled = true;
          size = 3;
          passes = 1;
          vibrancy = 0.1696;
        };
      };

      # Animation curves + per-layer animation specs from the upstream
      # example. The "easeOutQuint" + "almostLinear" pair is what makes
      # the workspace + fade transitions feel current rather than the
      # 2022-era default exponential ease.
      animations = {
        enabled = true;
        bezier = [
          "easeOutQuint,   0.23, 1,    0.32, 1"
          "easeInOutCubic, 0.65, 0.05, 0.36, 1"
          "linear,         0,    0,    1,    1"
          "almostLinear,   0.5,  0.5,  0.75, 1"
          "quick,          0.15, 0,    0.1,  1"
        ];
        animation = [
          "global,        1, 10,   default"
          "border,        1, 5.39, easeOutQuint"
          "windows,       1, 4.79, easeOutQuint"
          "windowsIn,     1, 4.1,  easeOutQuint, popin 87%"
          "windowsOut,    1, 1.49, linear,       popin 87%"
          "fadeIn,        1, 1.73, almostLinear"
          "fadeOut,       1, 1.46, almostLinear"
          "fade,          1, 3.03, quick"
          "layers,        1, 3.81, easeOutQuint"
          "layersIn,      1, 4,    easeOutQuint, fade"
          "layersOut,     1, 1.5,  linear,       fade"
          "fadeLayersIn,  1, 1.79, almostLinear"
          "fadeLayersOut, 1, 1.39, almostLinear"
          "workspaces,    1, 1.94, almostLinear, fade"
          "workspacesIn,  1, 1.21, almostLinear, fade"
          "workspacesOut, 1, 1.94, almostLinear, fade"
          "zoomFactor,    1, 7,    quick"
        ];
      };

      dwindle = {
        preserve_split = true;
        smart_resizing = true;
      };

      input = {
        kb_layout = "us";
        follow_mouse = 1;
        # Hyprland defaults (600/25) feel sluggish; 250/50 is the typical
        # tiling-WM pick — closer to GNOME/KDE responsiveness.
        repeat_delay = 250;
        repeat_rate = 50;
        touchpad = {
          natural_scroll = true;
          disable_while_typing = true;
          tap-to-click = true;
          clickfinger_behavior = true;
        };
      };

      # Three-finger horizontal swipe → switch workspace (Hyprland 0.51+
      # unified `gesture` keyword; replaced gestures.workspace_swipe).
      gesture = [
        "3, horizontal, workspace"
      ];

      misc = {
        disable_hyprland_logo = true;
        disable_splash_rendering = true;
        # Don't pull the Hyprland default wallpaper — hyprpaper sets ours.
        force_default_wallpaper = 0;
        animate_manual_resizes = true;
        animate_mouse_windowdragging = true;
      };

      # Plugin configuration.
      plugin = {
        # hyprexpo: workspace overview, fired by the $mod+grave keybind
        # below. 3-column grid centred on the active workspace; gesture
        # support left off because the 3-finger horizontal swipe is
        # already mapped to workspace switching.
        hyprexpo = {
          columns = 3;
          gap_size = 5;
          bg_col = "rgb(0a0a0a)";
          workspace_method = "center current";
          enable_gesture = false;
        };
        # hyprtrails: motion trail behind moving windows. Mauve trail
        # (Catppuccin primary + 53% alpha) — visible during a drag /
        # resize, invisible at rest. Defaults for the bezier smoothness
        # are fine.
        hyprtrails = {
          color = "rgba(${lib.removePrefix "#" catp.mauve}88)";
        };
      };

      # Layer-shell rules. waybar is the bar's wl-layer namespace; blur
       # makes the windows behind the floating bar diffuse through it
       # (paired with the alpha(surface, 0.72) background in
       # desktop-shell.nix's waybar style). ignorezero stops the blur
       # bleeding past the rounded corners — the corner area is
       # fully-transparent CSS, ignorezero treats it as no-blur.
      layerrule = [
        "blur, waybar"
        "ignorezero, waybar"
      ];

      # Window rules. v2 form. Float ad-hoc dialogs and pin video PiP.
      windowrulev2 = [
        "float, class:^(pavucontrol)$"
        "float, class:^(blueman-manager)$"
        "float, class:^(nm-connection-editor)$"
        "float, title:^(File Operation Progress)$"
        # GTK file pickers (Zen's Save As, any GTK open/save dialog) come
        # from the portal process, not the app, so Hyprland doesn't see
        # them as child dialogs and tiles them. Left unfloated they pile
        # up as ever-smaller tiles until each new one looks like it never
        # opened.
        "float,        class:^(xdg-desktop-portal-gtk)$"
        "center,       class:^(xdg-desktop-portal-gtk)$"
        "size 60% 70%, class:^(xdg-desktop-portal-gtk)$"
        "float, title:^(Picture-in-Picture)$"
        "pin,   title:^(Picture-in-Picture)$"
        # Google Chrome always opens on the browser workspace (ws 7, the Acer).
        # Only the browser is pinned — terminals stay unpinned so they
        # open on whatever monitor is focused.
        "workspace 7, class:^(google-chrome)$"
      ];

      # XF86 media keys. Brightness + volume up/down repeat while held
      # (bindel) and route through swayosd-client, which performs the
      # change *and* shows an on-screen popup (see services.swayosd in
      # desktop-shell.nix). playerctl ships from the t14 thinkpad module.
      bindel = [
        ",XF86MonBrightnessUp,   exec, swayosd-client --brightness raise"
        ",XF86MonBrightnessDown, exec, swayosd-client --brightness lower"
        ",XF86AudioRaiseVolume,  exec, swayosd-client --output-volume raise"
        ",XF86AudioLowerVolume,  exec, swayosd-client --output-volume lower"
      ];

      # Non-repeating, and still fire on the lock screen (bindl). Mute
      # toggles and caps-lock also show a swayosd popup; the caps-lock
      # sleep lets the LED state settle before swayosd-client reads it.
      bindl = [
        ",XF86AudioMute,    exec, swayosd-client --output-volume mute-toggle"
        ",XF86AudioMicMute, exec, swayosd-client --input-volume mute-toggle"
        ",XF86AudioPlay,    exec, playerctl play-pause"
        ",XF86AudioNext,    exec, playerctl next"
        ",XF86AudioPrev,    exec, playerctl previous"
        ", Caps_Lock,       exec, sleep 0.1 && swayosd-client --caps-lock"
      ];

      bind = [
        # Apps
        "$mod, Return, exec, ghostty"
        "$mod, B,      exec, google-chrome-stable"
        "$mod, D,      exec, wofi --show drun"
        # NB: $mod+grave (workspace overview, hyprexpo:expo) is NOT
        # bound here. Its dispatcher only exists once the plugin loads,
        # and HM loads plugins via exec-once *after* the conf is
        # parsed — so a bind here would fail with "Invalid dispatcher
        # does not exist" at parse time. Bound imperatively via
        # `hyprctl keyword bind …` in the exec-once list below instead.
        # Clipboard history picker — cliphist's two watch services
        # (desktop-shell.nix) feed this list; decode + copy on select.
        "$mod, C,      exec, cliphist list | wofi --dmenu | cliphist decode | wl-copy"
        # Lock via logind so hypridle's lock_cmd runs hyprlock (one path
        # for manual lock, idle-timeout lock, and before-suspend lock).
        "$mod, Escape, exec, loginctl lock-session"
        "$mod SHIFT, E, exec, wlogout"
        # Window management
        "$mod, Q,      killactive,"
        "$mod, F,      fullscreen,"
        "$mod, V,      togglefloating,"
        "$mod, P,      pseudo,"
        # togglesplit lives on T because J is now focus-down (vim hjkl)
        "$mod, T,      togglesplit,"
        # Cycle windows without thinking about direction (Alt-Tab style)
        "$mod, Tab,       cyclenext,"
        "$mod SHIFT, Tab, cyclenext, prev"
        # Region screenshot to clipboard
        "$mod SHIFT, S, exec, grim -g \"$(slurp)\" - | wl-copy"
        # Focus movement — vim h/j/k/l = left/down/up/right
        "$mod, H, movefocus, l"
        "$mod, J, movefocus, d"
        "$mod, K, movefocus, u"
        "$mod, L, movefocus, r"
        # Move the focused window within the tiling tree
        "$mod SHIFT, H, movewindow, l"
        "$mod SHIFT, J, movewindow, d"
        "$mod SHIFT, K, movewindow, u"
        "$mod SHIFT, L, movewindow, r"
        # Resize the focused window in 40px steps
        "$mod CTRL, H, resizeactive, -40 0"
        "$mod CTRL, J, resizeactive,  0 40"
        "$mod CTRL, K, resizeactive,  0 -40"
        "$mod CTRL, L, resizeactive,  40 0"
        # Workspaces 1–9 (was 1–5)
        "$mod, 1, workspace, 1"
        "$mod, 2, workspace, 2"
        "$mod, 3, workspace, 3"
        "$mod, 4, workspace, 4"
        "$mod, 5, workspace, 5"
        "$mod, 6, workspace, 6"
        "$mod, 7, workspace, 7"
        "$mod, 8, workspace, 8"
        "$mod, 9, workspace, 9"
        "$mod SHIFT, 1, movetoworkspace, 1"
        "$mod SHIFT, 2, movetoworkspace, 2"
        "$mod SHIFT, 3, movetoworkspace, 3"
        "$mod SHIFT, 4, movetoworkspace, 4"
        "$mod SHIFT, 5, movetoworkspace, 5"
        "$mod SHIFT, 6, movetoworkspace, 6"
        "$mod SHIFT, 7, movetoworkspace, 7"
        "$mod SHIFT, 8, movetoworkspace, 8"
        "$mod SHIFT, 9, movetoworkspace, 9"
        # Workspace rows: $mod+Alt+N shows row N on all monitors at once
        # (1 → 1/4/7, 2 → 2/5/8, 3 → 3/6/9). See wsRow above.
        "$mod ALT, 1, exec, ${wsRow} 1"
        "$mod ALT, 2, exec, ${wsRow} 2"
        "$mod ALT, 3, exec, ${wsRow} 3"
        # Scroll workspaces with mouse wheel
        "$mod, mouse_down, workspace, e+1"
        "$mod, mouse_up,   workspace, e-1"
        # Special workspace (scratchpad): $mod+S toggles the hidden
        # "magic" workspace; $mod+Alt+S throws the focused window into
        # it. Handy for a stash terminal or notes window. ($mod+Shift+S
        # is taken by the region screenshot, hence Alt for move-to.)
        "$mod, S,     togglespecialworkspace, magic"
        "$mod ALT, S, movetoworkspace, special:magic"
      ];

      bindm = [
        "$mod, mouse:272, movewindow"
        "$mod, mouse:273, resizewindow"
      ];

      # Session autostart. waybar / mako / hyprpaper / hypridle / swayosd
      # / cliphist are all systemd user services now (see
      # desktop-shell.nix), so they restart cleanly on crash. Only the
      # polkit agent stays as exec-once — it has no HM systemd module.
      exec-once = [
        "${pkgs.polkit_gnome}/libexec/polkit-gnome-authentication-agent-1"
        # Start focused on the 4K (the primary), not whatever monitor
        # Hyprland enumerates first. No-op when the dock is absent.
        "hyprctl dispatch focusmonitor desc:LG Electronics LG HDR 4K"
        # Register plugin-dispatcher binds AFTER the HM-generated
        # `hyprctl plugin load` exec-once lines have run. Doing this
        # imperatively via `hyprctl keyword bind` (instead of putting
        # it in settings.bind) avoids the parse-time "Invalid
        # dispatcher" error — the bind is only created once the
        # dispatcher exists. 1 s sleep is the safety margin for the
        # plugin loads to land first.
        "sleep 1 && hyprctl keyword bind '$mod, grave, hyprexpo:expo, toggle'"
      ];
    };
  };
}
