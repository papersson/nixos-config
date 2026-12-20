#!/usr/bin/env bash
# Seal a 1Password Service Account token into secrets/z840-1password.yaml via
# sops without printing the token or writing plaintext outside /dev/shm.
#
# Usage:
#   scripts/seal-1password-token.sh                 # hidden prompt (interactive)
#   scripts/seal-1password-token.sh /path/to/file   # read token from a 0600 file
#   scripts/seal-1password-token.sh -               # read token from stdin
#
# The token must be a 1Password Service Account token (`ops_...`) scoped
# read-only to the custom `Agent-z840` vault. Never pass the token as a CLI
# argument (argv leaks into `ps` and shell history).
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo_root"

output_file="${SOPS_OUTPUT_FILE:-secrets/z840-1password.yaml}"
sops_bin="${SOPS_BIN:-sops}"

if ! command -v "$sops_bin" >/dev/null 2>&1; then
  echo "error: sops not found on PATH (run inside 'nix shell nixpkgs#sops')" >&2
  exit 1
fi
if ! command -v jq >/dev/null 2>&1; then
  echo "error: jq not found on PATH" >&2
  exit 1
fi

read_token() {
  local src="${1:-}"
  if [ -z "$src" ]; then
    if [ -t 0 ]; then
      printf 'Paste 1Password Service Account token (hidden): ' >&2
      IFS= read -r -s token
      printf '\n' >&2
    else
      IFS= read -r token || true
    fi
  elif [ "$src" = "-" ]; then
    IFS= read -r token || true
  else
    if [ ! -f "$src" ] || [ ! -r "$src" ]; then
      echo "error: cannot read token file: $src" >&2
      exit 1
    fi
    IFS= read -r token < "$src" || true
  fi
}

token=""
read_token "${1:-}"

# Strip leading/trailing whitespace and carriage returns.
token="${token#"${token%%[![:space:]]*}"}"
token="${token%"${token##*[![:space:]]}"}"

if [ -z "$token" ]; then
  echo "error: empty token" >&2
  exit 1
fi
if [[ "$token" != ops_* ]]; then
  echo "error: expected a 1Password Service Account token starting with 'ops_'" >&2
  exit 1
fi
if [[ "$token" =~ [[:space:]] ]]; then
  echo "error: token must not contain internal whitespace" >&2
  exit 1
fi

shm_base="/dev/shm"
if [ ! -d "$shm_base" ] || [ ! -w "$shm_base" ]; then
  shm_base="${TMPDIR:-/tmp}"
fi
tmp="$(mktemp -d "${shm_base}/op-seal.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
chmod 0700 "$tmp"

# Pass token via stdin to jq so it never appears in process argv.
printf '%s' "$token" | jq -Rs '{"1password": {"service_account_token": .}}' > "$tmp/secret.json"
unset token

"$sops_bin" encrypt \
  --filename-override secrets/z840-1password.yaml \
  --input-type json --output-type yaml \
  "$tmp/secret.json" > "$tmp/encrypted.yaml"

mv -f "$tmp/encrypted.yaml" "$output_file"

echo "Sealed 1Password Service Account token to ${output_file}."
echo "Next steps:"
echo "  1. git add ${output_file}"
echo "  2. sudo -n nixos-rebuild switch --flake ~/nixos-config#z840"
echo "  3. op-agent status"
