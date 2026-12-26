set -euo pipefail
D=/var/lib/homelab-drive
issues=()
for pool in tank fast; do
    info=$(zpool list -H -o health,capacity "$pool" 2>/dev/null || echo 'missing 0%')
    read -r health used <<< "$info"
    echo "$pool $health $used used"
    [[ $health == ONLINE ]] || issues+=("$pool $health")
    (( ${used%\%} < 85 )) || issues+=("$pool above 85%")
done
for dir in /fast /tank/archive /tank/work; do
    mountpoint -q "$dir" || issues+=("$dir missing")
done
ups=$(timeout 8 upsc cyberpower ups.status 2>/dev/null || echo unavailable)
echo "UPS $ups"
[[ " $ups " == *' OL '* && " $ups " != *' RB '* && " $ups " != *' LB '* ]] || issues+=("UPS $ups")
for unit in upsmon.service sanoid.timer zfs-scrub.timer mac-offsite.timer; do
    systemctl is-active --quiet "$unit" || issues+=("$unit inactive")
done
now=$(date +%s)
last=$(zfs list -H -p -t snapshot -o creation -s creation -r tank/archive | tail -1)
(( now - ${last:-0} < 10800 )) || issues+=("Archive snapshots overdue")
state=$(systemctl show -p ActiveState --value mac-offsite.service)
stamp=$(stat -c %Y "$D/verified" 2>/dev/null || echo 0)
echo "Google Drive job $state"
if (( stamp )); then
    echo "Last verified $(date -d "@$stamp" -Is)"
    (( now - stamp < 129600 )) || issues+=("Drive verification overdue")
else
    echo 'Full offsite copy unverified'
    start=$(stat -c %Y "$D/first-attempt" 2>/dev/null || echo 0)
    (( now - start < 43200 )) || issues+=("No verified full Drive backup")
fi
[[ $state != failed ]] || issues+=("Drive backup failed")
msg=$(printf '%s\n' "${issues[@]}")
if [[ ${1:-} == --notify && "$msg" != "$(cat "$D/last-alert" 2>/dev/null || true)" ]]; then
    ha-notify "Z840 homelab" "${msg:-Monitored checks recovered}"
    echo "$msg" > "$D/last-alert"
fi
if [[ -n $msg ]]; then echo "$msg"; exit 2; fi
