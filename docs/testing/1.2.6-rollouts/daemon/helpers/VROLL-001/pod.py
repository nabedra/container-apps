"""The pod of VROLL-001. It answers with its image's version and its slot, and it writes down when its ready
check first passed: NCA asks for /health?probe=ready, and for /health?probe=live once the pod runs. SLOW=N makes every slot but FAST_SLOT ready N seconds later.
It ends well: on SIGTERM it takes no new connection, finishes what it has for 1 s and exits."""
import os
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = open("/version").read().strip()
SLOT = os.environ.get("NCA_SLOT", "?")
STARTED = time.time()
DELAY = float(os.environ.get("SLOW", "0")) if SLOT != os.environ.get("FAST_SLOT") else 0.0
BODY = f"v={VERSION} slot={SLOT} id={socket.gethostname()}".encode()
passes, lock, ending = [], threading.Lock(), threading.Event()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    wbufsize = 65536

    def answer(self, status, body):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if ending.is_set():
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path != "/health":
            return self.answer(200, BODY)
        now = time.time()
        if now - STARTED < DELAY:
            return self.answer(503, b"not yet")
        if query == "probe=ready" and self.headers.get("User-Agent") == "nca-health":
            with lock:
                self.answer(200, b"ok")
                self.wfile.flush()
                if len(passes) < 2:
                    passed = time.time()
                    passes.append(passed)
                    print(f"ready {passed:.6f} nca-health", flush=True)
        else:
            self.answer(200, b"ok")

    def log_message(self, *_):
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 512
    daemon_threads = True


server = Server(("0.0.0.0", 8080), Handler)


def end(*_):
    def close():
        ending.set()
        server.shutdown()
        server.socket.close()
        time.sleep(1)
        os._exit(0)

    threading.Thread(target=close).start()


signal.signal(signal.SIGTERM, end)
print(f"start {STARTED:.6f} slot {SLOT} version {VERSION} delay {DELAY}", flush=True)
server.serve_forever()
threading.Event().wait()
