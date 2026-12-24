"""COR-318, the handler run's side. Standard library only; it never prints an environment value other than the event id.

It opens a TCP listener on 8080 (the port of the app's route) and counts every accepted connection, connects once to its own pod address
(that connection is counted apart), sleeps 10 s and prints the counts:

    C318-EVENT <id of NCA_EVENT> <type>
    C318-CONN {"t", "peer", "line", "self"}      one per accepted connection
    C318-UP {"t", "ip"}                          listening, self-test done; the 10 s start here
    C318-COUNT {"t", "other", "self"}            other = connections that are not the self-test
"""
import json
import os
import socket
import threading
import time

counts = {"other": 0, "self": 0}
lock = threading.Lock()
seen_self = threading.Event()

event = json.loads(os.environ["NCA_EVENT"])
print(f"C318-EVENT {event['id']} {event['type']}", flush=True)

server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("0.0.0.0", 8080))
server.listen(128)


def serve(connection, peer):
    line = ""
    try:
        connection.settimeout(2.0)
        line = connection.recv(1024).decode("latin-1").split("\r\n")[0]
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\nConnection: close\r\n\r\nhandler\n")
    except OSError:
        pass
    finally:
        connection.close()
    own = "c318-self" in line
    with lock:
        counts["self" if own else "other"] += 1
    print("C318-CONN " + json.dumps({"t": time.time(), "peer": peer, "line": line[:120], "self": own}), flush=True)
    if own:
        seen_self.set()


def accept():
    while True:
        connection, (peer, _) = server.accept()
        threading.Thread(target=serve, args=(connection, peer), daemon=True).start()


threading.Thread(target=accept, daemon=True).start()

probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
probe.connect(("192.0.2.1", 9))  # no packet is sent: this only asks the kernel for the pod's own source address
address = probe.getsockname()[0]
probe.close()
with socket.create_connection((address, 8080), timeout=3) as client:
    client.sendall(b"GET /c318-self HTTP/1.1\r\nHost: self\r\n\r\n")
    client.recv(1024)
seen_self.wait(3)
print("C318-UP " + json.dumps({"t": time.time(), "ip": address}), flush=True)
time.sleep(10)
with lock:
    print("C318-COUNT " + json.dumps({"t": time.time(), **counts}), flush=True)
