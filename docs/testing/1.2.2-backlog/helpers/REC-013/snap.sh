#!/bin/bash
# REC-013: state of the stateful volume of the db instance on this machine. Output is lines "key value".
echo "T $EPOCHREALTIME"
cid=$(docker ps -aq --filter label=nca.alloc=db/main/1 | head -1)
src=$(docker inspect "$cid" --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' 2>/dev/null)
echo "container $cid"
echo "mount_source $src"
if [ -n "$src" ] && [ -d "$src" ]; then
    echo "dir_inode $(stat -c %i "$src")"
    for f in payload payload.sha256 boots; do
        echo "stat $f $(stat -c '%i %s %Y' "$src/$f" 2>&1)"
    done
    echo "checksum_file_sha256 $(sha256sum < "$src/payload.sha256" | cut -d' ' -f1)"
    echo "checksum_file_text $(cat "$src/payload.sha256")"
    echo "payload_sha256 $(sha256sum < "$src/payload" | cut -d' ' -f1)"
    echo "payload_verifies $( (cd "$src" && sha256sum -c payload.sha256 >/dev/null 2>&1) && echo yes || echo no)"
    echo "boot_lines $(wc -l < "$src/boots")"
else
    echo "no_dir"
fi
