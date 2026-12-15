#!/usr/bin/env bash
# Run with bash from the repo root. Use a disposable Git repo and no network.
set -euo pipefail

script="$PWD/home/patrikpersson/nightly-bump.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp" GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.org
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.org
mkdir -p "$HOME/nixos-config/pkgs"
cp flake.lock "$HOME/nixos-config/"
cp pkgs/{codex,atuin,atuin-server,antigravity-cli}.nix "$HOME/nixos-config/pkgs/"
cd "$HOME/nixos-config"
git init -q
file=pkgs/antigravity-cli.nix
sed -i 's/^  version = .*/  version = "1.0.0";/; s/^  build = .*/  build = "123";/' "$file"
git add flake.lock pkgs/*.nix
git commit -qm fixture

printf 'release' > "$HOME/archive"
sha=$(sha512sum "$HOME/archive" | cut -d' ' -f1)
hash=$(nix hash file "$HOME/archive")
export sha hash
export version=1.0.1 build=456
curl() {
  case "$*" in
    *linux_amd64.json)
      printf '{"version":"%s","url":"https://storage.googleapis.com/antigravity-public/antigravity-cli/%s-%s/linux-x64/cli_linux_x64.tar.gz","sha512":"%s"}\n' \
        "$version" "$version" "$build" "$sha" ;;
    *openai/codex*) sed -n 's/^  version = "\(.*\)";/{"tag_name":"rust-v\1"}/p' pkgs/codex.nix ;;
    *atuinsh/atuin*) sed -n 's/^  version = "\(.*\)";/{"tag_name":"v\1"}/p' pkgs/atuin.nix ;;
    *) return 1 ;;
  esac
}
nix() {
  case "$*" in
    "flake update "*) return 0 ;;
    "store prefetch-file --json https://storage.googleapis.com/"*)
      echo fetch >> "$HOME/events"
      printf '{"storePath":"%s/archive","hash":"%s"}\n' "$HOME" "$hash" ;;
    *) return 1 ;;
  esac
}
sudo() {
  echo switch >> "$HOME/events"
  [[ ${fail_switch:-0} == 0 ]]
}
export -f curl nix sudo

run_bump() { bash -euo pipefail "$script"; }
run_bump
grep -Fxq '  version = "1.0.1";' "$file"
grep -Fxq '  build = "456";' "$file"
grep -Fxq "    hash = \"$hash\";" "$file"
git log -1 --format=%B | grep -Fq 'antigravity-cli 1.0.1-456'
run_bump
[[ $(cat "$HOME/events") == $'fetch\nswitch' ]]

build=789
if fail_switch=1 run_bump; then exit 1; fi
[[ -z $(git status --porcelain) ]]
if sha=$(printf '%0128d' 0) run_bump; then exit 1; fi
[[ -z $(git status --porcelain) ]]
[[ $(git rev-list --count HEAD) == 2 ]]
run_bump
grep -Fxq '  build = "789";' "$file"
[[ $(git rev-list --count HEAD) == 3 ]]
[[ $(cat "$HOME/events") == $'fetch\nswitch\nfetch\nswitch\nfetch\nfetch\nswitch' ]]
echo "Antigravity nightly bump tests passed"
