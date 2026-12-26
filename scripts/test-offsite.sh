#!/usr/bin/env bash
# Run from the checkout with bash, restic, rclone, jq and coreutils on PATH.
# Exercise only a throwaway local rclone remote. Never touch production data.
set -euo pipefail
umask 077
script=$(realpath "$(dirname "$0")/../hosts/z840/mac-offsite.sh")
root=$(mktemp -d /tmp/offsite-fixture.XXXXXXXX)
trap 'rm -rf -- "$root"' EXIT
cd "$root"
mkdir src remote
echo sample >src/history.db.zst
echo project >src/projects.tar.zst
echo history >src/history.tar.zst
(
  cd src
  sha256sum projects.tar.zst >projects.sha256
  sha256sum history.tar.zst >history.sha256
  sha256sum history.db.zst >databases.sha256
)
head -c 48 /dev/urandom | base64 >password
printf '[homelab]\ntype = local\n' >drive.conf
sed -e "s|/run/secrets/offsite_password|$root/password|" -e "s|^D=.*|D=$root|" \
    -e "s|^export RESTIC_REPOSITORY=.*|export RESTIC_REPOSITORY=$root/repo|" \
    -e "s|^src=.*|src=$root/src|" -e "s|^dest=.*|dest=homelab:$root/remote|" \
    -e '/^mountpoint/d' -e '/^export RCLONE_TPSLIMIT/d' "$script" > test.sh
if grep -Eq '/tank/|/var/lib/|/run/secrets/|homelab:Homelab' test.sh; then
  echo 'Fixture failed to isolate paths' >&2
  exit 1
fi
bash test.sh
test -s verified
test -f "remote/snapshots/$(cat verified)"
bash test.sh | grep 'Verified within'
echo corruption >>src/history.db.zst
if bash test.sh >failure.log 2>&1; then exit 1; fi
grep -F 'history.db.zst: FAILED' failure.log
echo 'Restore, repeat run and corrupt source checks passed'
