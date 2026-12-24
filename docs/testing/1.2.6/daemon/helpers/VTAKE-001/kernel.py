#!/usr/bin/env python3
"""What the kernel does when a second program opens the ports of a running one. Root, any network namespace.

Each case: a first listener like Caddy's (root, [::]:P for IPv4 and IPv6, SO_REUSEPORT), then ours, a variation of
it. Printed: whether ours could open the port, and who got 200 new connections over IPv4 and 200 over IPv6.
"""
import collections, ctypes, os, socket, struct, subprocess, sys, time

SO_ATTACH_REUSEPORT_CBPF = 51
P = int(sys.argv[1]) if len(sys.argv) > 1 else 18480
MIGRATE = "/proc/sys/net/ipv4/tcp_migrate_req"


def listen(family=socket.AF_INET6, addr="::", v6only=0, reuse=True, port=P, mptcp=False):
    try:
        s = socket.socket(family, socket.SOCK_STREAM, 262 if mptcp else 0)
    except OSError as e:
        return e
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if reuse:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    if family == socket.AF_INET6:
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, v6only)
    try:
        s.bind((addr, port))
        s.listen(4096)
    except OSError as e:
        s.close()
        return e
    s.setblocking(False)
    return s


def as_user(uid, **kw):
    """The kernel compares the user that made the socket, so make it as that user."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.setresuid(-1, uid, -1):
        return OSError(ctypes.get_errno(), "seteuid")
    try:
        return listen(**kw)
    finally:
        libc.setresuid(-1, 0, -1)


def steer(s, index):
    """A classic BPF program of one instruction: `return index`."""
    code = ctypes.create_string_buffer(struct.pack("HBBI", 0x06, 0, 0, index))
    s.setsockopt(socket.SOL_SOCKET, SO_ATTACH_REUSEPORT_CBPF, struct.pack("HxxxxxxP", 1, ctypes.addressof(code)))


def connect(v6, n=200):
    out = []
    for _ in range(n):
        c = socket.socket(socket.AF_INET6 if v6 else socket.AF_INET, socket.SOCK_STREAM)
        c.settimeout(3)
        try:
            c.connect(("::1" if v6 else "127.0.0.1", P))
            out.append(c)
        except OSError as e:
            out.append(e)
    return out


def drain(names, kept=None):
    got = collections.Counter()
    for name, s in names.items():
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                break
            got[name] += 1
            c.close() if kept is None else kept.append(c)
    return dict(got)


def share(names):
    text = []
    for v6 in (False, True):
        cs = connect(v6)
        bad = collections.Counter(str(c) for c in cs if isinstance(c, OSError))
        text.append(f"{'v6' if v6 else 'v4'} {drain(names)}{' failed ' + str(dict(bad)) if bad else ''}")
        for c in cs:
            if not isinstance(c, OSError):
                c.close()
    return ", ".join(text)


def case(title, ours, first=None):
    a = listen(**(first or {}))
    if isinstance(a, OSError):
        print(f"{title}: the first could not open: {a}")
        return
    b = ours()
    if isinstance(b, OSError):
        print(f"{title}: REFUSED {b}")
        a.close()
        return
    line = f"{title}: opened; no program: {share({'caddy': a, 'ours': b})}"
    try:
        steer(b, 1)
        line += f"; `return 1`: {share({'caddy': a, 'ours': b})}"
    except OSError as e:
        line += f"; attach failed {e}"
    print(line)
    a.close()
    print(f"    the first closed: {share({'ours': b})}")
    b.close()


def reset(cs):
    lost = 0
    for c in cs:
        c.setblocking(False)
        try:
            c.recv(1)
        except BlockingIOError:
            continue
        except OSError:
            lost += 1
    return lost


def lose_acks(on):
    rule = ["-i", "lo", "-p", "tcp", "--dport", str(P), "--tcp-flags", "SYN,ACK", "ACK", "-j", "DROP"]
    return subprocess.run(["iptables", "-w", "-I" if on else "-D", "INPUT", *rule]).returncode == 0


print(os.uname().release, "tcp_migrate_req", open(MIGRATE).read().strip())
case("same user, [::] for both families", lambda: listen())
case("ours made by uid 65534", lambda: as_user(65534))
case("ours without SO_REUSEPORT", lambda: listen(reuse=False))
case("ours [::] IPv6 only", lambda: listen(v6only=1))
case("ours 0.0.0.0", lambda: listen(family=socket.AF_INET, addr="0.0.0.0"))
case("first without SO_REUSEPORT (another program)", lambda: listen(), first=dict(reuse=False))
case("first 0.0.0.0 with it, ours [::]", lambda: listen(), first=dict(family=socket.AF_INET, addr="0.0.0.0"))
case("first 127.0.0.1 without it, ours [::]", lambda: listen(),
     first=dict(family=socket.AF_INET, addr="127.0.0.1", reuse=False))

print("-- the first is an MPTCP socket, as Caddy's is where Linux has MPTCP")
case("first MPTCP, ours plain", lambda: listen(), first=dict(mptcp=True))
a = listen(mptcp=True)
if not isinstance(a, OSError):
    try:
        steer(a, 0)
        print("a program attached through it: works")
    except OSError as e:
        print(f"a program attached through it: {e}")
    open(MIGRATE, "w").write("1")
    b = listen()
    cs = connect(False, 50) + connect(True, 50)
    b.close()
    time.sleep(0.3)
    print(f"100 connections shared by both, then the plain one closes with tcp_migrate_req=1: {reset(cs)} reset, "
          f"the MPTCP one got {drain({'caddy': a})}")
    open(MIGRATE, "w").write("0")
    a.close()

print("-- the order in the group")
a, b = listen(), listen()
steer(b, 1)
a2 = listen()  # Caddy loads a config: a new socket, then the old one closes
print("caddy, ours, caddy2 with `return 1`:", share({"caddy": a, "ours": b, "caddy2": a2}))
a.close()
print("caddy closed (caddy2 takes its place):", share({"ours": b, "caddy2": a2}))
a2.close()
print("caddy2 closed, program still `return 1`:", share({"ours": b}))
a3 = listen()
print("caddy starts again, program still `return 1`:", share({"ours": b, "caddy3": a3}))
steer(b, 0)
print("program `return 0`:", share({"ours": b, "caddy3": a3}))
steer(b, 7)
print("program `return 7` (no such socket):", share({"ours": b, "caddy3": a3}))
b.close()
a3.close()

print("-- what the one that leaves takes with it")
for migrate in ("0", "1"):
    open(MIGRATE, "w").write(migrate)
    a = listen()
    cs = connect(False, 50)  # taken by the kernel, not yet by the program
    b = listen()
    steer(b, 1)
    a.close()
    time.sleep(0.3)
    print(f"tcp_migrate_req={migrate}: 50 in the accept queue of the one that closes: "
          f"{reset(cs)} reset, ours got {drain({'ours': b})}")
    b.close()
    a = listen()
    if not lose_acks(True):
        continue
    cs = connect(False, 50)  # the client is connected, the server still waits for its ACK
    b = listen()
    steer(b, 1)
    before = drain({"caddy": a})
    a.close()
    lose_acks(False)
    for c in cs:
        c.sendall(b"x")
    kept = []
    got, end = collections.Counter(), time.time() + 5
    while time.time() < end:
        got.update(drain({"ours": b}, kept))
        time.sleep(0.05)
    print(f"tcp_migrate_req={migrate}: 50 half open: ours got {dict(got)}, the first had {before}, {reset(cs)} reset")
    b.close()
open(MIGRATE, "w").write("0")
