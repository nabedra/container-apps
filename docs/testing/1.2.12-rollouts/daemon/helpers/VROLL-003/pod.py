"""The app of VROLL-003. It answers a visitor with the version of its image, and writes down what reaches it, one line each:

    start T ID VERSION     it takes connections from now on
    ready T                it gave its first 200 to NCA's ready check, READY_AFTER seconds later
    request T NAME         a visitor's request came. NCA's own checks ask for /health and are not in here
    SIGTERM T              the signal came
    late T NAME            a visitor's request came after it
    end T                  the process exits, 1 s after the signal

It takes connections before it is ready, so a request that comes too early is seen here and not only refused. After SIGTERM
it gives no answer any more, as a process that is gone, but listens for one more second, so a request that comes too late is
seen too."""
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = os.environ["IMAGE_VERSION"]  # part of the image, not of what is deployed
READY_AFTER = float(os.environ.get("READY_AFTER", "3"))
ID = os.urandom(4).hex()
BODY = f"version={VERSION} pod={ID} ".encode().ljust(1024, b".")
ending, passed, first = threading.Event(), threading.Event(), threading.Lock()


def say(what, when, *more):
    os.write(1, " ".join([what, f"{when:.6f}", *more, "\n"]).encode())  # one write, so lines never mix


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    wbufsize = 65536

    def answer(self, status, body):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_GET(self):
        now = time.time()
        path, _, query = self.path.partition("?")
        if path == "/health":
            if now - STARTED < READY_AFTER:
                return self.answer(503, b"starting")
            self.answer(200, b"ok")
            if query == "probe=ready":
                with first:
                    if not passed.is_set():
                        passed.set()
                        say("ready", time.time())
            return
        say("late" if ending.is_set() else "request", now, path.rsplit("/", 1)[1])
        if ending.is_set():
            self.close_connection = True
            return
        self.answer(200, BODY)

    def log_message(self, *_):
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 512
    daemon_threads = True


def leave():
    time.sleep(1)
    say("end", time.time())
    os._exit(0)


def end(*_):
    ending.set()
    say("SIGTERM", time.time())
    threading.Thread(target=leave).start()


server = Server(("0.0.0.0", 8080), Handler)
signal.signal(signal.SIGTERM, end)
STARTED = time.time()
say("start", STARTED, ID, VERSION)
server.serve_forever()
