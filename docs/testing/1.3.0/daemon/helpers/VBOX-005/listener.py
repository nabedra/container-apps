"""A single process per fixture, container or guest. Record accept before reading."""
import select
import socket
import ssl
import sys

listeners = {}
for item in sys.argv[1:]:
    name, host, port = item.split(",")
    sock = socket.socket()
    sock.bind((host, int(port)))
    sock.listen()
    listeners[sock] = name
    if port == "443":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain("origin.crt", "origin.key")
        context.set_servername_callback(lambda s, name, ctx: setattr(s, "sni", name))

print("ready", *listeners.values(), flush=True)
while True:
    for listener in select.select(list(listeners), [], [])[0]:
        connection, _ = listener.accept()
        name = listeners[listener]
        print("accept", name, flush=True)
        try:
            connection.settimeout(4)
            if listener.getsockname()[1] == 443:
                connection = context.wrap_socket(connection, server_side=True)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = connection.recv(4096)
                if not chunk:
                    raise OSError()
                data += chunk
            fields = data.decode("ascii").split("\r\n")
            path = fields[0].split()[1]
            host = next(line.split()[1] for line in fields if line.lower().startswith("host:"))
            print("request", name, path, host, getattr(connection, "sni", "-"), flush=True)
            body = (name + path).encode()
            connection.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: " +
                               str(len(body)).encode() + b"\r\n\r\n" + body)
        except OSError:
            pass
        finally:
            connection.close()
