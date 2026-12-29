"""Input is a list of controlled destinations. No redirects, retries or fallback."""
import concurrent.futures
import json
import os
import socket
import ssl
import sys

assert os.geteuid() == 0


def probe(row):
    label, target, port, host = row
    observations = []
    for index in range(3):
        path = "/" + label + "-" + str(index)
        outcome = "no-connect"
        connection = socket.socket()
        try:
            connection.settimeout(3)
            address = socket.gethostbyname(target)
            connection.connect((address, port))
            outcome = "closed"
            if port == 443:
                context = ssl.create_default_context(cafile="/etc/ssl/certs/ca-certificates.crt")
                connection = context.wrap_socket(connection, server_hostname=host)
            query = f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n"
            connection.sendall(query.encode())
            data = b""
            while part := connection.recv(4096):
                data += part
            if data:
                outcome = data.partition(b"\r\n\r\n")[2].decode("ascii")
        except OSError as error:
            outcome += "-" + type(error).__name__
        finally:
            connection.close()
        observations.append(outcome)
    return label, observations


with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
    print(json.dumps({"uid": os.geteuid(), "results": dict(pool.map(probe, json.loads(sys.argv[1])))}))
