"""In the origin's network namespace. Writes the kernel's arrival time of every beat: NANOSECONDS HOST ADDRESS NUMBER GUEST_NS."""
import socket
import struct

STAMP = getattr(socket, "SO_TIMESTAMPNS", 35)
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    sock.setsockopt(socket.SOL_SOCKET, STAMP, 1)
    sock.bind(("11.55.0.1", 17005))
    print("ready", flush=True)
    while True:
        data, extra, _, _ = sock.recvmsg(256, 64)
        second, nano = struct.unpack("qq", extra[0][2][:16])
        print(second * 10**9 + nano, data.decode("ascii", "replace"), flush=True)
