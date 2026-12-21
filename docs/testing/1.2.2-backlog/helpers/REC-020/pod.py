# REC-020 pod program, run as `python3 -u -c <this file>` in a python:3.11 image. It is the whole app.
# Slot N (env NCA_SLOT) works in /data, its `local` volume:
#   volume empty (no entry at all): write /data/slot-N.bin (64 MiB of random bytes from random.Random("rec020-slot-N"),
#     written in 1 MiB chunks, flush + fsync), /data/slot-N.sha256 (sha256sum format, fsync), /data/writes (one line,
#     fsync), fsync of /data itself; print one line "WRITE slot=N sha=<hex> bytes=<n>" on standard output.
#   volume not empty: write nothing.
# Every start appends one line to /data/boots and prints "BOOT slot=N empty=<True|False> entries=<n>".
# Then it answers HTTP 200 on port 8080 for any path ("ok slot=N"). The standard output goes to the container's log file,
# which the engine keeps on the machine's disk and which only grows: the number of WRITE lines in it is the number of
# times this container wrote its data, also when the volume (and the file `writes` with it) was recreated.
import hashlib
import http.server
import os
import random
import socketserver

slot = int(os.environ["NCA_SLOT"])
d = "/data"
size = 64 * 1024 * 1024
chunk = 1024 * 1024


def fsync_path(path, flags=os.O_RDONLY):
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


entries = [n for n in os.listdir(d)]
empty = not entries
print(f"BOOT slot={slot} empty={empty} entries={len(entries)}", flush=True)
if empty:
    rng = random.Random(f"rec020-slot-{slot}")
    h = hashlib.sha256()
    with open(f"{d}/slot-{slot}.bin", "wb") as f:
        for _ in range(size // chunk):
            block = rng.randbytes(chunk)
            h.update(block)
            f.write(block)
        f.flush()
        os.fsync(f.fileno())
    digest = h.hexdigest()
    with open(f"{d}/slot-{slot}.sha256", "w") as f:
        f.write(f"{digest}  slot-{slot}.bin\n")
        f.flush()
        os.fsync(f.fileno())
    with open(f"{d}/writes", "a") as f:
        f.write(f"write slot={slot} sha={digest} bytes={size}\n")
        f.flush()
        os.fsync(f.fileno())
    fsync_path(d)
    print(f"WRITE slot={slot} sha={digest} bytes={size}", flush=True)
with open(f"{d}/boots", "a") as f:
    f.write(f"boot slot={slot}\n")
    f.flush()
    os.fsync(f.fileno())
fsync_path(d)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = f"ok slot={slot}\n".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


Server(("0.0.0.0", 8080), Handler).serve_forever()
