set -euo pipefail
umask 077
D=/var/lib/homelab-drive
export RESTIC_PASSWORD_FILE=/run/secrets/offsite_password RESTIC_CACHE_DIR=$D/cache RCLONE_CONFIG=$D/drive.conf
export RESTIC_REPOSITORY=/tank/work/homelab-offsite/mac-v1
src=/tank/archive/preassembly-20261226-0750/mac
dest=homelab:Homelab-mac-v1
mountpoint -q /tank/archive
mountpoint -q /tank/work
test -s "$RCLONE_CONFIG"
test -s "$RESTIC_PASSWORD_FILE"
cd "$src"
fingerprint() { stat -c '%n %s %y %z' ./* | sha256sum; }
if [[ -s $D/verified && -s $D/source.sha256 && $(cat "$D/source.sha256") == "$(fingerprint)" ]] && (( $(date +%s) - $(stat -c %Y "$D/verified") < 82800 )); then
    echo 'Verified within the past 23 hours'
    exit 0
fi
# This source is a sealed export. Revalidate it whenever file metadata changes.
before=$(fingerprint)
if [[ ! -s $D/source.sha256 || $(cat "$D/source.sha256") != "$before" || ! -s $RESTIC_REPOSITORY/config ]]; then
    sha256sum -c projects.sha256 history.sha256 databases.sha256
    if [[ ! -e $RESTIC_REPOSITORY/config ]]; then
        if [[ -e $D/verified || -n $(rclone lsf "$dest" --files-only --max-depth 1 2>/dev/null || echo unknown) ]]; then
            echo "Staging repository missing. Inspect Drive before initialization." >&2
            exit 1
        fi
        restic init
    fi
    restic backup --skip-if-unchanged --compression off --pack-size 128 --tag mac-preassembly "$src"
    [[ $(fingerprint) == "$before" ]]
    echo "$before" > "$D/source.sha256"
fi
restic check
id=$(restic snapshots --json --latest 1 --tag mac-preassembly | jq -er '.[0].id')
[[ $id =~ ^[0-9a-f]{64}$ ]]
# Never remove remote data. Publish snapshot metadata only after all packs arrive.
export RCLONE_TPSLIMIT=2 RCLONE_TPSLIMIT_BURST=1 RCLONE_DRIVE_CHUNK_SIZE=64M
export RCLONE_LOW_LEVEL_RETRIES=30 RCLONE_RETRIES=5 RCLONE_RETRIES_SLEEP=60s
copy=(--immutable --checksum --fast-list --transfers 2 --checkers 2 --stats 5m --stats-one-line --stats-log-level NOTICE)
rclone copy "$RESTIC_REPOSITORY" "$dest" "${copy[@]}" --exclude '/locks/**' --exclude '/snapshots/**'
rclone copy "$RESTIC_REPOSITORY/snapshots" "$dest/snapshots" "${copy[@]}"
rclone check "$RESTIC_REPOSITORY" "$dest" --one-way --exclude '/locks/**' --fast-list --checkers 2
tmp=$(mktemp -d "$D/verify.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
restic -r "rclone:$dest" --no-lock --no-cache dump "$id" "$src/history.db.zst" > "$tmp/restored"
cmp "$src/history.db.zst" "$tmp/restored"
echo "$id" > "$D/verified.tmp"
mv "$D/verified.tmp" "$D/verified"
echo "Google Drive verified. All encrypted files matched and the sample restored from snapshot $id."
