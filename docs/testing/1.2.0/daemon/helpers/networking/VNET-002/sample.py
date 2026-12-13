"""Sample direct UDP replies from the authoritative NCA bridge listener."""

import errno
import json
import selectors
import socket
import struct
import sys
import time


NETWORK_UNAVAILABLE = {errno.EADDRNOTAVAIL, errno.ECONNREFUSED, errno.EHOSTUNREACH,
                       errno.ENETDOWN, errno.ENETUNREACH, errno.ENOBUFS}


def question(name, identifier):
    labels = b"".join(bytes([len(label)]) + label.encode() for label in name.split("."))
    return struct.pack("!6H", identifier, 0, 1, 0, 0, 0) + labels + b"\0\0\x01\0\x01"


def skip_name(packet, cursor):
    while packet[cursor]:
        if packet[cursor] >= 192:
            return cursor + 2
        cursor += packet[cursor] + 1
    return cursor + 1


def response(packet, identifier):
    actual, flags, questions, answers, _, _ = struct.unpack_from("!6H", packet)
    if identifier != actual or questions != 1:
        raise ValueError("unexpected transaction or question count")
    cursor = skip_name(packet, 12) + 4
    records = []
    for _ in range(answers):
        cursor = skip_name(packet, cursor)
        kind, cls, _, length = struct.unpack_from("!HHIH", packet, cursor)
        cursor += 10
        if kind == cls == 1 and length == 4:
            records.append(socket.inet_ntoa(packet[cursor:cursor + 4]))
        cursor += length
    return [flags, sorted(records)]


def main(app, gateway):
    names = [f"{app}.internal"] + [f"{slot}.{app}.internal" for slot in range(4)]
    listener = (gateway, 53)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_READ)
            tick = time.monotonic()
            next_id = 0
            while True:
                answers = [None] * len(names)
                pending = {}
                began = time.time_ns()
                for position, name in enumerate(names):
                    next_id = (next_id + 1) % 65536
                    pending[next_id] = position
                    try:
                        sock.sendto(question(name, next_id), listener)
                    except OSError as error:
                        if error.errno not in NETWORK_UNAVAILABLE:
                            raise
                end = time.monotonic() + 0.075
                while pending and selector.select(max(0, end - time.monotonic())):
                    try:
                        packet, peer = sock.recvfrom(4096)
                    except ConnectionRefusedError:
                        continue
                    if peer != listener:
                        continue
                    identifier = struct.unpack_from("!H", packet)[0]
                    if identifier in pending:
                        answers[pending.pop(identifier)] = response(packet, identifier)
                print(json.dumps([began, time.time_ns(), answers], separators=(",", ":")), flush=True)
                tick += 0.1
                time.sleep(max(0, tick - time.monotonic()))


if __name__ == "__main__":
    main(*sys.argv[1:])
