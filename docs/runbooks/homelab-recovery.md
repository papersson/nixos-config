# Recovering the Mac export

Run `sudo homelab-health` on z840. Check `systemctl list-timers mac-offsite.timer homelab-health.timer sanoid.timer zfs-scrub.timer` and `sudo journalctl -u mac-offsite -n 40`. Home Assistant receives status changes via ha-notify. A server outage also stops its local alerts.

## Scope

The source is the sealed export under `/tank/archive/preassembly-20261226-0750/mac`. This job protects that export only. Changes on the Mac after the export need a fresh capture. The offsite job checks the export's checksum manifests before staging it in an encrypted restic repository under `/tank/work/homelab-offsite/mac-v1`. No unattended prune or remote deletion runs. Allow at least 120 GiB free for a new staging copy. Preserve the staged repository when rebuilding the machine. If it is lost, recover it from Drive before restarting the timer.

Drive folder `Homelab-mac-v1` holds the encrypted repository. Use the dedicated OAuth client for Homelab-mac-v1 and Homelab-probe. Only the original shared client sees the older test repository. The older `Homelab-restic` folder contains an earlier sample. Treat the full copy as pending until the remote comparison and restore succeed. The file `/var/lib/homelab-drive/verified` records the snapshot ID of the last successful check. The timer checks for retries every two hours and skips verification for 23 hours after success.

## Restore to a clean directory

Use a trusted machine with restic and rclone. Authenticate to the same Drive with the same OAuth client for drive.file access. The dedicated client is in Infra-Root under Homelab Drive OAuth. Recover the repository password from Homelab Google Drive restic in Infra-Root. Use private files with mode 0600. Keep credentials and recovery output out of logs. On z840 use a root shell with restic, rclone and coreutils on PATH.

```sh
set -eu
umask 077
export RCLONE_CONFIG=/var/lib/homelab-drive/drive.conf
export RESTIC_PASSWORD_FILE=/run/secrets/offsite_password
export RESTIC_REPOSITORY=rclone:homelab:Homelab-mac-v1
restic --no-lock snapshots
target=$(mktemp -d /tank/work/recovery.XXXXXXXX)
restic --no-lock restore latest --tag mac-preassembly --target "$target" --verify
cd "$target/tank/archive/preassembly-20261226-0750/mac"
sha256sum -c projects.sha256 history.sha256 databases.sha256
```

Review the restored files in isolation. Restore individual archives with restic restore --include if space is limited. The sample manifest lists files inside archives. Replacing production files requires separate review.

## Failure handling

If uploads fail, inspect the service journal and the Drive quota. After fixing the cause, run `sudo systemctl start --no-block mac-offsite`. Matching files are reused. Investigate checksum differences before retrying. Do not force overwrites. For a degraded pool, check `sudo zpool status -v` and record drive serials before any repair. For a UPS alert, check `upsc cyberpower` and power availability. Leave NUT shutdown protections enabled.
