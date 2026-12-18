#!/bin/bash
# Mount the Automailic data disk (Azure LUN 0) at /srv/automailic.
#
# The disk holds the SQLite workspace (mail, program, encrypted secrets) and Caddy's
# certificates. It is formatted ONLY when it is completely blank: no filesystem signature and
# no partitions. A disk that already carries data (a VM rebuilt onto an existing disk) is
# mounted as-is, and a disk holding anything unexpected stops the boot instead of being wiped.
set -euo pipefail

LABEL=automailic
MOUNT=/srv/automailic

find_device() {
  local path
  for path in /dev/disk/azure/data/by-lun/0 /dev/disk/azure/scsi1/lun0; do
    if [[ -e "$path" ]]; then
      readlink -f "$path"
      return 0
    fi
  done
  return 1
}

dev=""
for _ in $(seq 1 60); do
  if dev=$(find_device); then
    break
  fi
  sleep 2
done
if [[ -z "$dev" ]]; then
  echo "prepare-disk: no data disk at LUN 0" >&2
  exit 1
fi

if ! blkid -L "$LABEL" > /dev/null 2>&1; then
  if blkid -p "$dev" > /dev/null 2>&1 || [[ -n "$(lsblk -nro NAME "$dev" | tail -n +2)" ]]; then
    echo "prepare-disk: $dev is not blank and has no '$LABEL' filesystem; refusing to format it" >&2
    exit 1
  fi
  mkfs.ext4 -q -L "$LABEL" "$dev"
fi

mkdir -p "$MOUNT"
if ! grep -q "^LABEL=$LABEL " /etc/fstab; then
  echo "LABEL=$LABEL $MOUNT ext4 defaults,nofail,noatime 0 2" >> /etc/fstab
fi
mountpoint -q "$MOUNT" || mount "$MOUNT"

# /data inside the container runs as uid 10001 (see Dockerfile); Caddy runs as root in its own
# container and keeps its ACME account and certificates under caddy/.
install -d -m 700 -o 10001 -g 10001 "$MOUNT/data"
install -d -m 700 -o root -g root "$MOUNT/caddy"
