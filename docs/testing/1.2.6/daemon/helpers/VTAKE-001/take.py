#!/usr/bin/env python3
"""Before ours opens the ports: tells the kernel to give every new connection to the running program.

  take.py PID INDEX PORT...     needs root (pidfd_getfd, Linux 5.6). Changes nothing in the other program.

Without it the kernel shares new connections between both sockets from the moment ours listens until the program
is attached, and ours could not answer them yet.
"""
import ctypes, os, socket, struct, sys

SYS_pidfd_getfd, SO_ATTACH_REUSEPORT_CBPF, SO_COOKIE = 438, 51, 57
pid, index, ports = int(sys.argv[1]), int(sys.argv[2]), set(map(int, sys.argv[3:]))
libc = ctypes.CDLL(None, use_errno=True)
pidfd = os.pidfd_open(pid)
found = set()
for name in os.listdir(f"/proc/{pid}/fd"):
    try:
        if not os.readlink(f"/proc/{pid}/fd/{name}").startswith("socket:"):
            continue
    except OSError:
        continue
    fd = libc.syscall(SYS_pidfd_getfd, pidfd, int(name), 0)
    if fd < 0:
        sys.exit(f"pidfd_getfd: {os.strerror(ctypes.get_errno())}")
    s = socket.socket(fileno=fd)
    if s.type != socket.SOCK_STREAM or not s.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
        continue
    at = s.getsockname()
    if at[1] in ports:
        code = ctypes.create_string_buffer(struct.pack("HBBI", 0x06, 0, 0, index))
        s.setsockopt(socket.SOL_SOCKET, SO_ATTACH_REUSEPORT_CBPF, struct.pack("HxxxxxxP", 1, ctypes.addressof(code)))
        found.add(at[1])
print(f"every new connection to {sorted(found)} goes to socket {index}")
sys.exit(0 if found == ports else "not all ports were found")
