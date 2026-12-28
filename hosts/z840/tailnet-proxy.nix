{ config, lib, pkgs, ... }:

# Tailnet-only HTTPS reverse proxy on z840 (:443 and :80 for HTTP->HTTPS
# redirects), bound strictly to z840's Tailscale IPs (never eno1 or 0.0.0.0)
# and never opened on the LAN firewall.
#
# Coexistence on :443:
#   - `z840.tail7bf5b7.ts.net` -> nixbot (`127.0.0.1:8010`), using Caddy's
#     native Tailscale cert manager (`services.tailscale.permitCertUid`) so
#     nixbot's UI and GitHub App OAuth callback stay at the exact same URL
#     while freeing :443 from `tailscale serve`.
#   - `*.papersson.com` -> custom tailnet-only subdomains, using a single
#     Let's Encrypt wildcard cert via Cloudflare DNS-01 (`security.acme`,
#     secret encrypted in `secrets/z840-acme.yaml`). Wildcard avoids leaking
#     individual subdomain names in public Certificate Transparency logs and
#     lets future siblings (`t3`, `jellyfin`, `cutroom`) join with one line.
#   - Other Tailscale Serve/Funnel ports (`:8443` nixbot webhook Funnel,
#     `:8444` T3 Code, `:8445` Cutroom) stay untouched.
let
  tailnetIPv4 = "100.77.126.122";
  tailnetIPv6 = "fd7a:115c:a1e0::9e01:7eb3";
  tailnetListen = [ tailnetIPv4 tailnetIPv6 ];

  # Tailnet-only HTTPS vhosts under *.papersson.com.
  # To add a sibling (e.g. "t3.papersson.com" = "127.0.0.1:3773"), add one
  # entry here and an unproxied Cloudflare A record -> 100.77.126.122.
  tailnetHosts = {
    "home.papersson.com" = "127.0.0.1:8123";
    "studio.papersson.com" = "127.0.0.1:8768";
  };

  # Tailnet-only static sites under *.papersson.com, served from a folder.
  # Same DNS record as above; the folder must be readable by the caddy user.
  tailnetSites = {
    "manual.papersson.com" = "/tank/manual/site";
    "library.papersson.com" = "/tank/library/site";
    "products.papersson.com" = "/tank/products/site";
    "craftwell.papersson.com" = "/tank/products/craftwell";
  };
in
{
  sops.secrets."acme/cloudflare-dns-api-token" = {
    sopsFile = ../../secrets/z840-acme.yaml;
  };

  security.acme = {
    acceptTerms = true;
    defaults.email = "patrikcpersson@gmail.com";
    certs."papersson.com" = {
      domain = "*.papersson.com";
      dnsProvider = "cloudflare";
      # Bypass Tailscale MagicDNS (100.100.100.100) for propagation checks so
      # lego verifies _acme-challenge TXT records directly against Cloudflare.
      dnsResolver = "1.1.1.1:53";
      credentialFiles = {
        "CF_DNS_API_TOKEN_FILE" = config.sops.secrets."acme/cloudflare-dns-api-token".path;
      };
      group = config.services.caddy.group;
      reloadServices = [ "caddy.service" ];
    };
  };

  # Allow Caddy to fetch & auto-renew z840.tail7bf5b7.ts.net TLS certs from
  # tailscaled's LocalAPI socket.
  services.tailscale.permitCertUid = config.services.caddy.user;

  services.caddy = {
    enable = true;
    # Lock every Caddy listener (including automatic :80 -> :443 redirects)
    # strictly to z840's Tailscale IPs. Keep the default localhost admin API
    # enabled so ACME cert renewals can run `systemctl reload caddy.service`,
    # and cap graceful shutdown at 5s so persistent Home Assistant WebSockets
    # never stall reloads.
    globalConfig = ''
      default_bind ${tailnetIPv4} ${tailnetIPv6}
      grace_period 5s
    '';

    virtualHosts =
      {
        "z840.tail7bf5b7.ts.net" = {
          listenAddresses = tailnetListen;
          extraConfig = ''
            tls {
              get_certificate tailscale
            }
            reverse_proxy 127.0.0.1:${toString config.services.nixbot.port}
          '';
        };
      }
      // lib.mapAttrs (_host: upstream: {
        listenAddresses = tailnetListen;
        useACMEHost = "papersson.com";
        extraConfig = ''
          reverse_proxy ${upstream}
        '';
      }) tailnetHosts
      // lib.mapAttrs (host: root:
        let
          staticSite = ''
            root * ${root}
            encode zstd gzip
            header Cache-Control "no-cache"
            file_server
          '';
        in {
          listenAddresses = tailnetListen;
          useACMEHost = "papersson.com";
          extraConfig = if host == "craftwell.papersson.com" then ''
            handle /guide/* {
              reverse_proxy unix//run/craftwell-guide.sock {
                header_up X-Craftwell-Client {remote_host}
              }
            }
            handle /voice/* {
              reverse_proxy 127.0.0.1:8098
            }
            handle {
              header X-Frame-Options "DENY"
              header Referrer-Policy "no-referrer"
              header Permissions-Policy "microphone=(self), camera=(self), geolocation=()"
              ${staticSite}
            }
          '' else staticSite;
        }) tailnetSites;
  };

  # Ensure tailscaled is up (with its Tailscale IP assigned) and tailscale
  # serve has relinquished :443 before Caddy binds 100.77.126.122:443.
  # Run Caddy in interactive.slice alongside tailscaled and sshd so heavy CI
  # builds never stall interactive HTTPS or WebSocket traffic.
  systemd.services.caddy = {
    after = [ "tailscaled.service" "nixbot-tailscale-serve.service" ];
    wants = [ "tailscaled.service" ];
    preStart = ''
      for _ in $(seq 30); do
        ${pkgs.iproute2}/bin/ip -4 addr show dev tailscale0 2>/dev/null | ${pkgs.gnugrep}/bin/grep -q "${tailnetIPv4}" && break
        sleep 1
      done
    '';
    serviceConfig.Slice = "interactive.slice";
  };
}
