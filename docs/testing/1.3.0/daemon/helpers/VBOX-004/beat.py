"""Runs in the source. Every 10 ms: one datagram to the host's clock, and one 32-byte draw from the kernel.

The guest's own clock may stand still with the guest, so listener.py outside times the beats. The draws show what
a program that was already running gets after a copy. Only their digests leave the guest."""
import fcntl
import hashlib
import os
import socket
import time

out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
out.setblocking(False)
random = os.open("/dev/urandom", os.O_RDONLY)
log = open("/run/beats", "w", buffering=1)
number, due = 0, time.monotonic()


def address():
    try:
        return socket.inet_ntoa(fcntl.ioctl(out, 0x8915, b"eth0".ljust(40, b"\0"))[20:24])  # SIOCGIFADDR
    except OSError:
        return "none"


while True:
    draw = os.read(random, 32)
    at = time.monotonic_ns()
    number += 1
    try:
        out.sendto(f"{socket.gethostname()} {address()} {number} {at}".encode(), ("11.55.0.1", 17005))
    except OSError:
        pass  # the listener sees the missing number
    log.write(f"{number} {at} {hashlib.sha256(draw).hexdigest()[:32]}\n")
    due = max(due + .01, time.monotonic())
    time.sleep(max(0, due - time.monotonic()))
