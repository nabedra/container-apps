"""TCP and UDP echo and the ordinary client traffic used by the live fixture."""

from concurrent.futures import ThreadPoolExecutor
import errno
import json
import selectors
import socket
import sys
import time


def server(port, metrics):
    with selectors.DefaultSelector() as selector:
        for kind, number in ((socket.SOCK_STREAM, port), (socket.SOCK_DGRAM, port),
                             (socket.SOCK_STREAM, metrics)):
            listener = socket.socket(socket.AF_INET, kind)
            listener.bind(("", number))
            if kind == socket.SOCK_STREAM:
                listener.listen(64)
            selector.register(listener, selectors.EVENT_READ, kind)
        while True:
            for item, _ in selector.select():
                listener = item.fileobj
                if item.data == socket.SOCK_DGRAM:
                    value, peer = listener.recvfrom(128)
                    listener.sendto(value, peer)
                else:
                    connection, _ = listener.accept()
                    with connection:
                        connection.settimeout(3)
                        try:
                            with connection.makefile("rb") as stream:
                                value = stream.readline(128)
                            if value:
                                connection.sendall(value)
                        except OSError:
                            pass


def client(protocol, destination, port, tag):
    kind = socket.SOCK_STREAM if protocol == "tcp" else socket.SOCK_DGRAM

    def attempt(number):
        token = f"{tag}:{number}\n".encode()
        with socket.socket(socket.AF_INET, kind) as connection:
            connection.settimeout(2)
            start = time.time_ns()
            local = None
            try:
                connection.connect((destination, port))
                local = connection.getsockname()
                connection.sendall(token)
                if kind == socket.SOCK_STREAM:
                    with connection.makefile("rb") as stream:
                        response = stream.readline(128)
                else:
                    response = connection.recv(128)
                result = "echo" if response == token else "wrong-payload"
            except TimeoutError:
                result = "timeout"
            except OSError as error:
                result = errno.errorcode.get(error.errno, type(error).__name__)
            return {"attempt": number, "start": start, "local": local, "result": result}

    with ThreadPoolExecutor(max_workers=20) as pool:
        print(json.dumps(list(pool.map(attempt, range(1, 21)))))


if __name__ == "__main__":
    mode, *args = sys.argv[1:]
    if mode == "server":
        server(*map(int, args))
    else:
        protocol, destination, port, tag = args
        client(protocol, destination, int(port), tag)
