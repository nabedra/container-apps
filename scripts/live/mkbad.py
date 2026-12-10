"""mkbad.py BACKUP OUTDIR: three damaged copies of a backup file: one byte changed in the middle of the
state database, the last byte cut off, one byte appended (decision 37: any changed, missing or extra
byte refuses the restore). Writes OUTDIR/bad-changed.db, bad-cut.db and bad-extra.db."""

import os
import sys

data = open(sys.argv[1], "rb").read()
out = sys.argv[2]
middle = len(data) // 2
changed = bytearray(data)
changed[middle] ^= 0x01
for name, content in (("bad-changed.db", bytes(changed)), ("bad-cut.db", data[:-1]), ("bad-extra.db", data + b"x")):
    path = os.path.join(out, name)
    with open(path, "wb") as f:
        f.write(content)
    os.chmod(path, 0o600)
print(f"{len(data)} bytes; changed byte {middle}")
