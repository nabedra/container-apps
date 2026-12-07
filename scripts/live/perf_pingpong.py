"""Time one-byte TCP exchanges without Nagle on either connection."""

import json
import socket
import sys
import time


PORT = 5202


def serve():
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("0.0.0.0", PORT))
        listener.listen()
        while True:
            peer, _ = listener.accept()
            with peer:
                peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                while data := peer.recv(1):
                    peer.sendall(data)


def measure(host, count):
    samples = []
    with socket.create_connection((host, PORT), timeout=3) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        for _ in range(count):
            start = time.perf_counter_ns()
            sock.sendall(b"x")
            if sock.recv(1) != b"x":
                raise RuntimeError("echo failed")
            samples.append(time.perf_counter_ns() - start)
    print(json.dumps(samples))


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        serve()
    else:
        measure(sys.argv[1], int(sys.argv[2]))
