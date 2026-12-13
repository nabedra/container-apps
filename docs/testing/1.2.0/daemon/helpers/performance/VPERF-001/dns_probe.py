"""Time A questions from inside the querying pod, using its configured resolver."""

import json
import socket
import struct
import sys
import time


def after_name(packet, cursor):
    while packet[cursor]:
        length = packet[cursor]
        if length & 0xC0 == 0xC0:
            return cursor + 2
        if length > 63:
            raise ValueError("invalid DNS label")
        cursor += length + 1
    return cursor + 1


def addresses(packet, identifier):
    ident, flags, questions, answers, _, _ = struct.unpack_from("!6H", packet)
    if ident != identifier or not flags & 0x8000 or flags & 0x020F or questions != 1:
        raise ValueError(f"unexpected DNS response ID, flags or question count ({ident}, {flags}, {questions})")
    cursor = after_name(packet, 12) + 4
    found = []
    for _ in range(answers):
        cursor = after_name(packet, cursor)
        kind, record_class, _, size = struct.unpack_from("!HHIH", packet, cursor)
        start = cursor + 10
        cursor = start + size
        if (kind, record_class, size) == (1, 1, 4):
            found.append(socket.inet_ntoa(packet[start:cursor]))
    return sorted(found)


def main(name, resolver, expected):
    expected = sorted(expected)
    question = b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.split("."))
    question += b"\x00\x00\x01\x00\x01"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.connect((resolver, 53))
        client.settimeout(0.25)
        deadline = time.monotonic() + 30
        ident = 2048
        while True:
            packet = struct.pack("!6H", ident, 0x0100, 1, 0, 0, 0) + question
            row = {"precondition": True, "resolver": resolver, "utc_ns": time.time_ns()}
            try:
                client.send(packet)
                row["addresses"] = addresses(client.recv(4096), ident)
                if row["addresses"] != expected:
                    raise ValueError("the Ready address set is not yet visible to the querying pod")
            except (OSError, ValueError, IndexError, struct.error) as error:
                row["error"] = str(error)
            print(json.dumps(row), flush=True)
            if "error" not in row:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("gateway did not publish the three Ready DNS addresses")
            ident += 1
            time.sleep(0.25)

        base = time.monotonic_ns() + 10_000_000
        for sample in range(200):
            scheduled = base + sample * 5_000_000
            time.sleep(max(0, scheduled - time.monotonic_ns()) / 1e9)
            packet = struct.pack("!6H", sample, 0x0100, 1, 0, 0, 0) + question
            sent = time.monotonic_ns()
            row = {"sample": sample + 1, "warmup": sample < 100, "send_lateness_ns": sent - scheduled,
                   "resolver": resolver}
            try:
                client.send(packet)
                response = client.recv(4096)
                row["elapsed_ns"] = time.monotonic_ns() - sent
                row["addresses"] = addresses(response, sample)
                if row["addresses"] != expected:
                    raise ValueError("A records differ from the three Ready pod addresses")
            except (OSError, ValueError, IndexError, struct.error) as error:
                row["error"] = str(error)
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3:])
