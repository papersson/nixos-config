# Nightly bump of the fast-moving agent tools on z840: Claude Code and the
# papershop skills (flake inputs), Codex, Atuin and Antigravity (binaries in
# pkgs/). One rebuild for all of them and one commit, made only if the switch
# succeeds; on failure the edits are reverted and the unit fails, so the
# journal (`journalctl --user -u nightly-bump`) says why.
#
# Rex is left out on purpose: updating it restarts the Rex server, which ends
# every z840 session. Bump it by hand with `nix flake update rex`.
#
# Skips the night when the repo has uncommitted changes, so it never commits
# someone's work in progress. The nixos-config-push timer publishes main.

repo="$HOME/nixos-config"
cd "$repo"

if [ -n "$(git status --porcelain)" ]; then
  echo "nightly-bump: $repo has uncommitted changes; skipping tonight"
  exit 0
fi

summary=()

# Check Google's manifest before touching the checkout. The build ID is
# part of the tarball URL and can change independently of the version.
agy_file=pkgs/antigravity-cli.nix
manifest=$(curl -fsSL --retry 2 --max-time 30 \
  https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json)
agy_version=$(jq -er '.version' <<< "$manifest")
url=$(jq -er '.url' <<< "$manifest")
sha512=$(jq -er '.sha512' <<< "$manifest")
base=https://storage.googleapis.com/antigravity-public/antigravity-cli
if [[ ! $agy_version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ||
      ! $sha512 =~ ^[[:xdigit:]]{128}$ ||
      ! $url =~ ^"$base/$agy_version-"([0-9]+)"/linux-x64/cli_linux_x64.tar.gz"$ ]]; then
  echo "nightly-bump: invalid Antigravity Linux manifest" >&2
  exit 1
fi
agy_build=${BASH_REMATCH[1]}
agy_hash=
if ! grep -Fxq "  version = \"$agy_version\";" "$agy_file" ||
   ! grep -Fxq "  build = \"$agy_build\";" "$agy_file"; then
  # Verify Google's SHA-512 before pinning the Nix SHA-256.
  download=$(nix store prefetch-file --json "$url")
  archive=$(jq -er .storePath <<< "$download")
  printf '%s  %s\n' "$sha512" "$archive" | sha512sum -c -
  agy_hash=$(jq -er .hash <<< "$download")
fi

lock_rev() {
  jq -r --arg n "$1" '.nodes[$n].locked.rev // .nodes[$n].locked.narHash' flake.lock | cut -c1-12
}

for input in nix-claude-code papershop; do
  before=$(lock_rev "$input")
  nix flake update "$input"
  after=$(lock_rev "$input")
  if [ "$before" != "$after" ]; then
    summary+=("$input $before -> $after")
  fi
done

# Usage: bump_release NAME FILE GITHUB_REPO TAG_PREFIX ASSET_SUFFIX
bump_release() {
  local name=$1 file=$2 gh=$3 prefix=$4 asset=$5 tag ver hash
  tag=$(curl -fsSL "https://api.github.com/repos/$gh/releases/latest" | jq -r .tag_name)
  ver=${tag#"$prefix"}
  if grep -q "version = \"$ver\"" "$file"; then
    return 0
  fi
  hash=$(nix store prefetch-file --json \
    "https://github.com/$gh/releases/download/$tag/$asset" | jq -r .hash)
  sed -i -e "s|version = \".*\";|version = \"$ver\";|" \
         -e "s|hash = \"sha256-.*\";|hash = \"$hash\";|" "$file"
  summary+=("$name $ver")
}

bump_release codex pkgs/codex.nix openai/codex rust-v codex-package-x86_64-unknown-linux-musl.tar.zst
bump_release atuin pkgs/atuin.nix atuinsh/atuin v atuin-x86_64-unknown-linux-musl.tar.gz

# The sync server takes the client's version (pkgs/atuin-server.nix), so
# only its hash needs to follow.
if ! git diff --quiet -- pkgs/atuin.nix; then
  ver=$(sed -n 's/^  version = "\(.*\)";/\1/p' pkgs/atuin.nix)
  hash=$(nix store prefetch-file --json \
    "https://github.com/atuinsh/atuin/releases/download/v$ver/atuin-server-x86_64-unknown-linux-musl.tar.gz" \
    | jq -r .hash)
  sed -i "s|hash = \"sha256-.*\";|hash = \"$hash\";|" pkgs/atuin-server.nix
fi

if [ -n "$agy_hash" ]; then
  sed -i -e "s|^  version = .*|  version = \"$agy_version\";|" \
         -e "s|^  build = .*|  build = \"$agy_build\";|" \
         -e "s|^    hash = .*|    hash = \"$agy_hash\";|" "$agy_file"
  summary+=("antigravity-cli $agy_version-$agy_build")
fi

files=(flake.lock pkgs/codex.nix pkgs/atuin.nix pkgs/atuin-server.nix "$agy_file")

if git diff --quiet -- "${files[@]}"; then
  echo "nightly-bump: everything is current"
  exit 0
fi

if ! sudo -n /run/current-system/sw/bin/nixos-rebuild switch --flake "$repo#z840"; then
  echo "nightly-bump: rebuild failed; reverting ${summary[*]}"
  git checkout -- "${files[@]}"
  exit 1
fi

{
  echo "z840: nightly bump"
  echo
  printf -- '- %s\n' "${summary[@]}"
} | git commit -q -F - -- "${files[@]}"
echo "nightly-bump: switched and committed: ${summary[*]}"
