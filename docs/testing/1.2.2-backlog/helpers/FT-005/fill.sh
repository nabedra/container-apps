#!/bin/sh
# FT-005: runs INSIDE the container of the full voter (copied to /tmp/ft005-fill.sh and started with `docker exec -d`).
# Keeps /var/lib/nca at 0 bytes available, also to root (the filesystem has no blocks reserved for root): every 0.2 s it reads
# the available bytes, writes "<epoch> <available before> <available after>" to /tmp/ft005-free.tsv (tmpfs, not on the
# filesystem under test) and, when something was free (the daemon deleted or truncated a file), extends the filler file by
# exactly that much. The loop ends when /tmp/ft005-stop exists.
D=/var/lib/nca
F=$D/ft005.fill
: >/tmp/ft005-free.tsv
rm -f /tmp/ft005-stop
while [ ! -e /tmp/ft005-stop ]; do
    a=$(df -B1 --output=avail "$D" | tail -n 1 | tr -d ' ')
    if [ "$a" -gt 0 ]; then
        s=$(stat -c %s "$F" 2>/dev/null || echo 0)
        fallocate -o "$s" -l "$a" "$F" 2>/dev/null || dd if=/dev/zero of="$F" bs=4096 oflag=append conv=notrunc 2>/dev/null
        b=$(df -B1 --output=avail "$D" | tail -n 1 | tr -d ' ')
    else
        b=$a
    fi
    echo "$(date +%s.%N) $a $b" >>/tmp/ft005-free.tsv
    sleep 0.2
done
