"""PYEDGE-011: the records the scripted endpoint sends and the client expects (shared by scripted.py and client.py)."""
import json

PAD = "x" * 86
MiB = 1 << 20
# the three calls of the record and the route each one reads
PATH = {"app_follow": "/v3/apps/a/logs", "app": "/v3/apps/a/logs", "run": "/v3/runs/r1/logs"}
CALLS = ("app_follow", "app", "run")


def text(i: int) -> str:
    """The message of numbered line ``i``: 12 digits, a space and 86 ``x`` (99 characters; 100 bytes with the LF)."""
    return f"{i:012d} {PAD}"


def obj(call: str, i: int, message: str | None = None) -> dict:
    msg = text(i) if message is None else message
    t = 1_700_000_000_000 + i
    if call == "run":
        return {"job_id": "j", "run_id": "r1", "attempt": 1, "pod_id": "p", "timestamp": t, "message": msg, "stream": "stdout"}
    return {"timestamp": t, "app_id": "a", "pod_id": "p", "stream": "stdout", "message": msg}


def line(call: str, i: int, message: str | None = None) -> bytes:
    """One NDJSON line: the record and LF."""
    return json.dumps(obj(call, i, message), separators=(",", ":")).encode() + b"\n"


def chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


_PATTERN = "0123456789abcdef"


def message_for(which: str, call: str) -> str:
    """The long message of scenario S3: ``16k`` is exactly 16 KiB, ``1m`` exactly 1 MiB and ``16m`` is as long as makes the
    whole wire line (without its LF) exactly 16 MiB."""
    if which == "16k":
        n = 16 * 1024
    elif which == "1m":
        n = MiB
    elif which == "16m":
        n = 16 * MiB - (len(line(call, 2, "")) - 1)
    else:
        raise ValueError(which)
    return (_PATTERN * (n // len(_PATTERN) + 1))[:n]
