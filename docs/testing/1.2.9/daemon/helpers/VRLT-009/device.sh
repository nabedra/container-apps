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
sys="/sys/block/${real##*/}"
seq=$(cat "$sys/diskseq") || fail read_disk_sequence
[[ "$seq" =~ ^[0-9]+$ ]] || fail invalid_disk_sequence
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
  python3 - "$device" "$real" "$expected" "$seq" <<'PYSCAN'
import os
import stat
import sys
from pathlib import Path

alias, path, expected, sequence = sys.argv[1:]
size = 1073741824
chunk_size = 1 << 20
kernel = Path('/sys/block') / Path(path).name

def fail(guard):
    print(f'guard:{guard}', flush=True)
    raise SystemExit(1)


def identity(fd):
    current = os.fstat(fd)
    named = os.stat(path, follow_symlinks=False)
    linked = os.stat(alias)
    if not stat.S_ISBLK(current.st_mode) or not stat.S_ISBLK(named.st_mode) or not stat.S_ISBLK(linked.st_mode):
        fail('opened_block_device')
    if current.st_rdev != named.st_rdev or current.st_rdev != linked.st_rdev or os.path.realpath(alias) != path:
        fail('opened_device_identity_changed')
    if (kernel / 'diskseq').read_text().strip() != sequence:
        fail('disk_sequence_changed')
    for serial_path in (kernel / 'device/serial', kernel / 'serial'):
        if serial_path.is_file():
            if serial_path.read_text().strip() != expected:
                fail('opened_device_serial_changed')
            break
    else:
        fail('opened_device_serial_unavailable')
    return current.st_rdev


def no_writes():
    counters = [int(value) for value in (kernel / 'stat').read_text().split()]
    if len(counters) < 15:
        fail('disk_io_counters_unavailable')
    # Linux block stat fields: write requests and sectors, discarded requests
    # and sectors. A wholly fresh disk has neither writes nor discards.
    if any(counters[i] for i in (4, 5, 6, 11, 12, 13)):
        fail('disk_writes_or_discards_observed')


try:
    # O_EXCL on the whole block device refuses another kernel claim (for example a mount).
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_EXCL)
except OSError:
    fail('open_verified_block_device')
try:
    try:
        initial = identity(fd)
        no_writes()
        if os.lseek(fd, 0, os.SEEK_END) != size or os.lseek(fd, 0, os.SEEK_SET) != 0:
            fail('opened_device_size')
    except (OSError, ValueError):
        fail('initial_device_metadata_unavailable')
    # A new EBS volume is logically empty even when unused blocks read
    # as pseudorandom bytes. Keep the complete exclusive I/O and EOF checks.
    for offset in range(0, size, chunk_size):
        try:
            block = os.read(fd, chunk_size)
        except OSError:
            fail('full_read_io_error')
        if len(block) != chunk_size:
            fail('full_read_short')
    try:
        if os.read(fd, 1):
            fail('full_read_extra_byte')
    except OSError:
        fail('full_read_terminal_io_error')
    try:
        if identity(fd) != initial:
            fail('opened_device_identity_changed')
        no_writes()
    except (OSError, ValueError):
        fail('final_device_metadata_unavailable')
finally:
    os.close(fd)
PYSCAN
  [[ "$(readlink -f -- "$device")" == "$real" ]] || fail stable_preformat_identity
  [[ "$(cat "$sys/diskseq")" == "$seq" ]] || fail stable_preformat_disk_sequence
  [[ "$(lsblk -dn -o SERIAL "$real" | xargs)" == "$expected" ]] || fail stable_preformat_serial
  [[ "$(blockdev --getsize64 "$real")" == 1073741824 ]] || fail stable_preformat_size
  mounts=$(lsblk -nr -o MOUNTPOINTS "$real") || fail preformat_read_mounts
  [[ -z "$mounts" ]] || fail preformat_no_mounts
  if findmnt -rn --source "$real" >/dev/null; then
    fail preformat_device_mounted
  else
    [[ $? == 1 ]] || fail preformat_mount_lookup
  fi
  layout=$(lsblk -nr -o TYPE "$real") || fail preformat_read_layout
  [[ "$layout" == disk ]] || fail preformat_no_partitions_or_holders
  signatures=$(wipefs -n --noheadings "$real") || fail preformat_read_signatures
  [[ -z "$signatures" ]] || fail preformat_no_signatures
  read -r -a counters < "$sys/stat" || fail preformat_io_counters_unavailable
  [[ ${#counters[@]} -ge 15 ]] || fail preformat_io_counters_unavailable
  for index in 4 5 6 11 12 13; do
    [[ "${counters[$index]:-0}" == 0 ]] || fail preformat_writes_or_discards_observed
  done
  [[ "$(readlink -f -- "$device")" == "$real" && "$(cat "$sys/diskseq")" == "$seq" ]] || fail final_device_changed
  mkfs.ext4 -q -L vrlt009 "$real" || fail create_ext4
elif [[ "$mode" != done ]]; then
  fail invalid_mode
fi
type=$(blkid -p -s TYPE -o value "$real") || fail read_filesystem
[[ "$type" == ext4 ]] || fail ext4_type
label=$(blkid -p -s LABEL -o value "$real") || fail read_label
[[ "$label" == vrlt009 ]] || fail ext4_label
[[ "$(readlink -f -- "$device")" == "$real" ]] || fail stable_postformat_identity
[[ "$(cat "$sys/diskseq")" == "$seq" ]] || fail stable_postformat_disk_sequence
printf 'verified\n'
