#!/bin/sh
# Runs inside a machine container as the non-root user s41user (see check.py nonroot).
echo "id: $(id)"
nca cluster backup --out /tmp/s41-user.db >/tmp/s41-user.out 2>&1; echo "nca_exit=$?"
head -3 /tmp/s41-user.out
rm -f /tmp/s41-user.out
echo "file: $(ls /tmp/s41-user.db* 2>&1 | head -1)"
python3 -c "import socket;s=socket.socket(socket.AF_UNIX);s.connect('/run/nca/nca.sock')" 2>&1 | tail -1
cat /srv/s41/bk/loc-022.db >/dev/null 2>&1; echo "backup_cat_exit=$?"
cat /srv/s41/bk/ref-a.db >/dev/null 2>&1; echo "reference_cat_exit=$?"
cat /var/lib/nca/state.db >/dev/null 2>&1; echo "state_cat_exit=$?"
