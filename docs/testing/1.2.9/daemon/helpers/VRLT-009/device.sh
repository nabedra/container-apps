#!/usr/bin/env bash
# This script is passed over SSH only after the owned EBS metadata is verified.
set -euo pipefail
fail() { printf 'guard:%s\n' "$1"; exit 1; }
device=$1
expected=$2
mode=$3
base="/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_$expected"
[[ "$expected" =~ ^vol[0-9a-f]{17}$ ]] || fail expected_serial
[[ "$device" == "$base" || "$device" == "${base}_1" ]] || fail exact_by_id
real=$(readlink -f -- "$device") || fail resolve_by_id
[[ -b "$real" && "$real" =~ ^/dev/nvme[0-9]+n[0-9]+$ ]] || fail whole_nvme_block_device
for alias in "$base" "${base}_1"; do
  if [[ -b "$alias" ]]; then
    [[ "$(readlink -f -- "$alias")" == "$real" ]] || fail exact_alias_identity
  fi
done
kind=$(lsblk -dn -o TYPE "$real") || fail read_type
[[ "$kind" == disk ]] || fail disk_type
serial=$(lsblk -dn -o SERIAL "$real" | xargs) || fail read_serial
[[ "$serial" == "$expected" ]] || fail exact_serial
size=$(blockdev --getsize64 "$real") || fail read_size
[[ "$size" == 1073741824 ]] || fail exact_size
readonly=$(blockdev --getro "$real") || fail read_readonly
[[ "$readonly" == 0 ]] || fail readonly_device
layout=$(lsblk -nr -o TYPE "$real") || fail read_layout
[[ "$layout" == disk ]] || fail no_partitions_or_holders
mounts=$(lsblk -nr -o MOUNTPOINTS "$real") || fail read_mounts
[[ -z "$mounts" ]] || fail no_mounts
if findmnt -rn --source "$real" >/dev/null; then
  fail device_mounted
else
  [[ $? == 1 ]] || fail mount_lookup
fi
if [[ "$mode" == new ]]; then
  signatures=$(wipefs -n --noheadings "$real") || fail read_signatures
  [[ -z "$signatures" ]] || fail no_signatures
  cmp -s -n 1073741824 "$real" /dev/zero || fail full_device_zero_read
  [[ "$(readlink -f -- "$device")" == "$real" ]] || fail stable_preformat_identity
  [[ "$(lsblk -dn -o SERIAL "$real" | xargs)" == "$expected" ]] || fail stable_preformat_serial
  mkfs.ext4 -q -L vrlt009 "$real" || fail create_ext4
elif [[ "$mode" != done ]]; then
  fail invalid_mode
fi
type=$(blkid -p -s TYPE -o value "$real") || fail read_filesystem
[[ "$type" == ext4 ]] || fail ext4_type
label=$(blkid -p -s LABEL -o value "$real") || fail read_label
[[ "$label" == vrlt009 ]] || fail ext4_label
[[ "$(readlink -f -- "$device")" == "$real" ]] || fail stable_postformat_identity
printf 'verified\n'
