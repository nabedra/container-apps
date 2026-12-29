"""Out-of-guest witness. Read ext4 without mounting the live disk or calling NCA."""
import json
from pathlib import Path
import re
import subprocess as sp
import sys
import time

box = sys.argv[1]
assert re.fullmatch(r"sb_[0-9a-f]{12}", box)
disk = Path("worker/data/sandboxes/boxes", box, "root.ext4")
unit = "nca-sandbox@" + box + ".service"
previous = 0
while True:
    active = sp.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0
    data = b""
    if disk.exists():
        data = sp.run(["debugfs", "-R", "cat /ticks", disk],
                      stdout=sp.PIPE, stderr=sp.DEVNULL).stdout.rstrip(b"\0")
    complete = data[:len(data)//32*32]
    if complete and not re.fullmatch(rb"(?:[0-9]{6} [0-9]{19} (?:old1|new2)\n)+", complete):
        raise ValueError("invalid guest trace")
    delta = complete[previous:]
    previous = max(previous, len(complete))
    print(json.dumps([time.time_ns(), active, delta.decode()]), flush=True)
    time.sleep(.4)
