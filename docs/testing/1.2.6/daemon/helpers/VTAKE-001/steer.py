#!/usr/bin/env python3
"""Tells the kernel which of the sockets that share a port gets every new connection.

  steer.py INDEX PORT...     root, in the network namespace of the ports. 0 is the socket opened first.

A program can be attached through any socket of the group, but not through Caddy's: with Linux's MPTCP it is an
MPTCP socket (Go's default), and the kernel answers "operation not supported". So a socket of our own joins last,
attaches the program and leaves. It is the last of the group, so nobody changes place when it goes.
Before the first program it can get a connection in the moment between its two calls: tcp_migrate_req=1 gives that
one to the others when it closes.
"""
import ctypes, socket, struct, sys, time

SO_ATTACH_REUSEPORT_CBPF, MIGRATE = 51, "/proc/sys/net/ipv4/tcp_migrate_req"
index, ports = int(sys.argv[1]), [int(p) for p in sys.argv[2:]]


def steer(index, port):
    s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    s.bind(("::", port))
    code = ctypes.create_string_buffer(struct.pack("HBBI", 0x06, 0, 0, index))
    program = struct.pack("HxxxxxxP", 1, ctypes.addressof(code))
    began = time.perf_counter()
    s.listen(4096)
    s.setsockopt(socket.SOL_SOCKET, SO_ATTACH_REUSEPORT_CBPF, program)
    gap = time.perf_counter() - began
    s.close()
    return gap * 1e6


with open(MIGRATE, "r+") as f:
    before = f.read().strip()
    f.seek(0)
    f.write("1")
gaps = [steer(index, p) for p in ports]
with open(MIGRATE, "w") as f:
    f.write(before)
print(f"every new connection to {ports} goes to socket {index} (gap {max(gaps):.0f} us)")
