#!/usr/bin/env bash
# Run from the repo root. All remotes and identities are local fixtures.
set -euo pipefail
script="$PWD/home/patrikpersson/nixos-config-push.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.org
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.org
export GIT_ALLOW_PROTOCOL=file
remote="$tmp/origin.git"
git init -q --bare -b main "$remote"
git init -q -b main "$tmp/local"
cd "$tmp/local"
git remote add origin "$remote"
git commit -qm base --allow-empty
git push -qu origin main
base=$(git rev-parse main)

push_config() { bash -euo pipefail "$script" "$remote"; }
remote_main() { git --git-dir="$remote" rev-parse main; }

# Only committed main travels, even with another branch checked out and dirty.
git commit -qm nightly --allow-empty
git commit -qm agent --allow-empty
tip=$(git rev-parse main)
git tag -a local-tag -m local
git config push.followTags true
git switch -qc private
git commit -qm private --allow-empty
echo staged > work
git add work
echo dirty >> work
echo draft > draft
before=$(git status --porcelain)
push_config
[[ $(remote_main) == "$tip" && $(git rev-parse origin/main) == "$tip" ]]
[[ $(git --git-dir="$remote" for-each-ref --format='%(refname)') == refs/heads/main ]]
[[ $(git status --porcelain) == "$before" && $(git branch --show-current) == private ]]

# A current clone should make no network request. An outage must be retried.
mv "$remote" "$tmp/offline"
push_config
git branch -f main HEAD
if push_config 2>"$tmp/error"; then exit 1; fi
mv "$tmp/offline" "$remote"
push_config
[[ $(remote_main) == "$(git rev-parse main)" ]]

# Reject an extra push destination before writing to either remote.
git init -q --bare -b main "$tmp/other.git"
git remote set-url --add --push origin "$remote"
git remote set-url --add --push origin "$tmp/other.git"
git commit -qm next --allow-empty
git branch -f main HEAD
previous=$(remote_main)
if push_config 2>"$tmp/error"; then exit 1; fi
[[ $(remote_main) == "$previous" && -z $(git --git-dir="$tmp/other.git" for-each-ref) ]]
git config --unset-all remote.origin.pushurl

# Another writer won the race. Keep both histories and report failure.
other=$(git commit-tree "$base^{tree}" -p "$previous" -m concurrent)
git push -q "$remote" "$other:refs/heads/main"
local_tip=$(git rev-parse main)
if push_config 2>"$tmp/error"; then exit 1; fi
grep -q 'rejected' "$tmp/error"
[[ $(remote_main) == "$other" && $(git rev-parse main) == "$local_tip" ]]
echo "nixos-config push tests passed"
