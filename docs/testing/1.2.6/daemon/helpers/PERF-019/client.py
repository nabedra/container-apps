"""50 requests per second to ADDRESS with HOST; one line each: sent done status body."""
import http.client
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

address, host = sys.argv[1:3]
lock = threading.Lock()


def one():
    sent = time.time_ns()
    try:
        connection = http.client.HTTPConnection(address, 80, timeout=5)
        connection.request("GET", "/", headers={"Host": host, "Connection": "close"})
        response = connection.getresponse()
        status, body = response.status, response.read(120).decode("ascii", "replace")
        connection.close()
    except Exception as error:
        status, body = 0, type(error).__name__
    with lock:
        print(sent, time.time_ns(), status, " ".join(body.split())[:80], flush=True)


pool = ThreadPoolExecutor(512)
due = time.monotonic()
while True:
    pool.submit(one)
    due += 0.02
    time.sleep(max(0.0, due - time.monotonic()))
