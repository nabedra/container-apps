"""EDGE-032: the bytes the container writes. Used by the image (to write them) and by check.py (to know them).

Layout, in this order, to stdout:
  S1  a 16 KiB line: "[S1]" + hex digits, 16,384 bytes, then LF
  S2  a 1 MiB line: "[S2]" + hex digits, 1,048,576 bytes, then LF
  S3  2 MiB with no newline: "[S3]" + hex digits, 2,097,152 bytes, no LF (so the first short line follows on the same line)
  S4  10,000 lines of 100 bytes: "[L00000]" ... "[L09999]" + hex digits, 100 bytes, then LF
  S5  256 bytes in the range 0x80 .. 0xFF (the 128 values twice, in order), then LF
The hex digits come from SHA-256 of a counter, so every piece of the stream is different from every other piece.
"""
import hashlib


def body(tag, n):
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hashlib.sha256(b"%s:%d" % (tag, i)).hexdigest().encode()
        i += 1
    return bytes(out[:n])


def line(tag, total):
    return tag + body(tag, total - len(tag))


def sections():
    s1 = line(b"[S1]", 16 * 1024) + b"\n"
    s2 = line(b"[S2]", 1024 * 1024) + b"\n"
    s3 = line(b"[S3]", 2 * 1024 * 1024)
    s4 = [line(b"[L%05d]" % i, 100) + b"\n" for i in range(10000)]
    s5 = bytes(range(0x80, 0x100)) * 2 + b"\n"
    return s1, s2, s3, s4, s5


def written():
    s1, s2, s3, s4, s5 = sections()
    return s1 + s2 + s3 + b"".join(s4) + s5
