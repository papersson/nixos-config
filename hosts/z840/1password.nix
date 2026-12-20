{ config, lib, pkgs, ... }:

# Scoped, headless 1Password CLI access for AI agents on z840.
#
# Security boundary:
#   - Patrik's built-in `Personal` vault stays structurally unreachable from
#     z840 (1Password's server protocol forbids Service Accounts from accessing
#     Personal/Private or default Shared vaults).
#   - `op-agent` authenticates with the `z840-agents` 1Password Service Account
#     token (read/write on custom vaults `Agent-z840` and `Infra-Root`, per
#     owner preference so agents can manage homelab and infra credentials
#     autonomously).
#   - The token itself is sealed via sops-nix in `secrets/z840-1password.yaml`
#     (decrypted to `/run/secrets/1password/service_account_token`, owned by
#     patrikpersson, mode 0400). Before that file exists, `hasSecret` stays
#     false so z840 still rebuilds cleanly and `op-agent` fails fast with a
#     setup pointer.
#
# Runbook: `docs/runbooks/1password-setup.md`
let
  secretFile = ../../secrets/z840-1password.yaml;
  hasSecret = builtins.pathExists secretFile;
  tokenPath =
    if hasSecret
    then config.sops.secrets."1password/service_account_token".path
    else "/run/secrets/1password/service_account_token";
  opBin = "${pkgs.unstable._1password-cli}/bin/op";

  opAgent = pkgs.writeShellApplication {
    name = "op-agent";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      if [ ! -r "${tokenPath}" ]; then
        echo "op-agent: Service Account token not provisioned at ${tokenPath}." >&2
        echo "Seal the z840-agents token with scripts/seal-1password-token.sh (see docs/runbooks/1password-setup.md), then rebuild z840." >&2
        exit 1
      fi

      perms=$(stat -c '%a' "${tokenPath}")
      case "$perms" in
        400|600|440|640) ;;
        *)
          echo "op-agent: refusing to read ${tokenPath} with insecure mode $perms (expected 400/600)" >&2
          exit 1
          ;;
      esac

      OP_SERVICE_ACCOUNT_TOKEN="$(< "${tokenPath}")"
      export OP_SERVICE_ACCOUNT_TOKEN

      if [ -z "$OP_SERVICE_ACCOUNT_TOKEN" ]; then
        echo "op-agent: token file ${tokenPath} is empty" >&2
        exit 1
      fi

      case "''${1:-}" in
        status)
          shift
          exec ${opBin} service-account ratelimit "$@"
          ;;
        "")
          echo "usage: op-agent status | op-agent <op subcommand...>" >&2
          echo "examples:" >&2
          echo "  op-agent status" >&2
          echo "  op-agent item list --vault Agent-z840" >&2
          echo "  op-agent run --env-file=.env.tpl -- <command>" >&2
          exit 2
          ;;
        *)
          exec ${opBin} "$@"
          ;;
      esac
    '';
  };
in
{
  environment.systemPackages = [
    pkgs.unstable._1password-cli
    pkgs.age
    opAgent
  ];

  sops.secrets = lib.mkIf hasSecret {
    "1password/service_account_token" = {
      sopsFile = secretFile;
      owner = "patrikpersson";
      mode = "0400";
    };
  };
}
