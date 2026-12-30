"""Socket activation on the same address as the DNS delegation."""
import os
import socket

listeners = [socket.create_server(("10.90.23.1", port)) for port in (80, 443)]
for fd, listener in enumerate(listeners, start=3):
    assert fd == listener.fileno()
    listener.set_inheritable(True)
os.environ.update(LISTEN_FDS="2", LISTEN_PID=str(os.getpid()))
os.execv("./nca", ["nca", "ingress", "--number", "1"])
