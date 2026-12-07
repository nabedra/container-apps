"""Measure installed log decoding and streaming against a disposable cluster."""

from concurrent.futures import ThreadPoolExecutor
import math
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import time
import tracemalloc
import random
from urllib.parse import parse_qs, urlsplit
import uuid

import nabedra_container_apps as nca

sys.path.insert(0, str(Path(sys.argv[1]) / "tests"))
from review_wire import Reply, answer, certificates, emit, endpoint


INSTANCE_PATH = "/v1/apps/app/pods/web/instances"
LOG_PATH = INSTANCE_PATH + "/0/logs"
LINE_BYTES = 100
RECORDS = math.ceil((512 * 1024 * 1024) / LINE_BYTES)


def component(medium, count=10000):
    app = "log-review-" + uuid.uuid4().hex[:6]
    if medium == "large":
        command = f"""
printf '%08d%091d\n' 0 0
while [ ! -f /tmp/start ]; do sleep 0.05; done
i=1
while [ "$i" -lt {count} ]; do
  end=$((i + 20971))
  if [ "$end" -gt {count} ]; then end={count}; fi
  awk -v start="$i" -v end="$end" 'BEGIN {{ for (i=start; i<end; i++) printf "%08d%091d\\n", i, 0 }}'
  i=$end
  sleep 0.92
done
exec sleep 900
"""
    else:
        command = f"""awk 'BEGIN {{ for (i=0; i<{count}; i++) printf "%08d%091d\\n", i, 0 }}'; exec sleep 900"""
    pod = nca.Pod("work", "busybox:stable", command=["sh", "-ec", command],
                  resources=nca.Resources(cpu=0.6, memory="96Mi"), placement=nca.Placement(cells=["review-outside"]))
    return app, nca.Blueprint(apps=[nca.App(app, pods=[pod])])


def live(medium):
    endpoints = os.environ["NCA_ENDPOINTS"].split(",")
    creds = nca.Credentials.from_token(os.environ["NCA_TOKEN"], ca=os.environ["NCA_CA"])
    count = RECORDS if medium == "large" else 10_000
    app, blueprint = component(medium, count)
    with nca.Cluster.connect(endpoints, creds, timeout=12) as cluster:
        cluster.apply(blueprint)
        try:
            pod = cluster.apps.get(app).pods.get("work")
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                ready = [entry for entry in pod.instances() if str(entry.status).lower() == "ready"]
                if ready:
                    (instance,) = ready
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("live log fixture did not become Ready")

            tracemalloc.start()
            begun = time.monotonic()
            lines = instance.logs(follow=(medium == "large"))
            received = 0
            try:
                first = next(lines)
                first_s = time.monotonic() - begun
                assert len(first) == LINE_BYTES - 1 and int(first[:8]) == 0
                received = 1
                if medium == "large":
                    assert first_s <= 2, first_s
                    trigger = instance.exec(["touch", "/tmp/start"])
                    assert trigger.exit_code == 0, trigger.exit_code
                begun_stream = time.monotonic()
                for index, line in enumerate(lines, start=1):
                    assert len(line) == LINE_BYTES - 1 and int(line[:8]) == index, (index, line[:12], len(line))
                    received += 1
                    if received == count:
                        break
                assert received == count, received
                stream_s = time.monotonic() - begun_stream
                _, peak = tracemalloc.get_traced_memory()
                emit("PYEDGE-011" if medium == "large" else "PYCOR-019",
                     live_lines=received, encoded_bytes=received * LINE_BYTES, first_line_s=first_s,
                     stream_s=stream_s, peak_traced_bytes=peak,
                     average_mib_per_second=received * LINE_BYTES / stream_s / (1024 * 1024))
                if medium == "large":
                    assert peak < 32 * 1024 * 1024, peak
            except BaseException:
                emit("PYEDGE-011" if medium == "large" else "PYCOR-019",
                     failed_live_after_lines=received, trace_peak_bytes=tracemalloc.get_traced_memory()[1])
                raise
            finally:
                lines.close()
                tracemalloc.stop()
        finally:
            cluster.apps.delete(app)


def scripted():
    samples = [f"line-{i}".encode() + b"\n" for i in range(10)]
    sent = []
    observed_lags = []
    mode = "pace"
    oversized = 64 * 1024 * 1024
    block = b"q" * (64 * 1024)

    def serve(conn):
        if mode == "pace":
            conn.send_response(200)
            conn.send_header("Transfer-Encoding", "chunked")
            conn.end_headers()
            for item in samples:
                sent.append(time.monotonic())
                conn.wfile.write(f"{len(item):x}\r\n".encode() + item + b"\r\n")
                conn.wfile.flush()
                time.sleep(0.1)
            conn.wfile.write(b"0\r\n\r\n")
            conn.wfile.flush()
            return
        conn.send_response(200)
        conn.send_header("Content-Length", str(oversized))
        conn.end_headers()
        try:
            for _ in range(oversized // len(block)):
                conn.wfile.write(block)
        except (BrokenPipeError, OSError):
            pass

    def script(req):
        path = urlsplit(req.path).path
        if path == "/v1/status":
            return answer({"id": "cluster", "name": "scripted", "revision": 0, "voters": ["m1"]})
        if path == "/v1/machines":
            return answer({"items": [{"id": "m1", "daemon_version": "1.0.0"}]})
        if path == "/v1/apps/app":
            return answer({"name": "app"})
        if path == "/v1/apps/app/pods/web":
            return answer({"name": "web", "image": "busybox:stable"})
        if path == INSTANCE_PATH:
            return answer([{"name": "web-0"}])
        if path == LOG_PATH and mode == "line":
            return Reply(body=(b"q" * (16 * 1024)) + b"\n")
        if path == LOG_PATH:
            return serve
        return answer({}, 404)

    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)
        with endpoint(cert, script) as (address, requests):
            credentials = nca.Credentials.from_token("local-logs-fixture", ca=str(cert[0]))
            with nca.Cluster.connect([f"https://{address}"], credentials, timeout=5) as cluster:
                instance = cluster.apps.get("app").pods.get("web").instances()[0]
                for index, line in enumerate(instance.logs(follow=True)):
                    assert line == samples[index].decode().rstrip("\n")
                    observed_lags.append(time.monotonic() - sent[index])
                assert len(observed_lags) == len(samples)
                assert max(observed_lags) < 0.2
                assert parse_qs(urlsplit(requests[-1].path).query) == {"follow": ["1"]}
                emit("PYCOR-019", scripted_follow_lag_s=observed_lags, follow_query=True)

                mode = "line"
                assert list(instance.logs()) == ["q" * (16 * 1024)]
                mode = "long"
                tracemalloc.start()
                try:
                    try:
                        next(instance.logs())
                    except nca.TransportError as error:
                        assert "line" in str(error)
                    else:
                        raise AssertionError("an unterminated 64 MiB response yielded a line")
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                emit("PYEDGE-011", scripted_long_line_bytes=16 * 1024,
                     scripted_unterminated_body_bytes=oversized, scripted_peak_bytes=peak)
                assert peak < 40 * 1024 * 1024, peak


def follow_cases():
    total = 0
    clean = True

    def script(req):
        path = urlsplit(req.path).path
        if path == "/v1/status":
            return answer({"id": "cluster", "name": "scripted", "revision": 0, "voters": ["m1"]})
        if path == "/v1/machines":
            return answer({"items": [{"id": "m1", "daemon_version": "1.0.0"}]})
        if path == "/v1/apps/app":
            return answer({"name": "app"})
        if path == "/v1/apps/app/pods/web":
            return answer({"name": "web", "image": "busybox:stable"})
        if path == INSTANCE_PATH:
            return answer([{"name": "web-0"}])
        assert path == LOG_PATH and parse_qs(urlsplit(req.path).query) == {"follow": ["1"]}

        def chunk_stream(handler):
            handler.send_response(200)
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            payload = "".join(f"{i}\n" for i in range(total)).encode()
            for offset in range(0, len(payload), 512):
                part = payload[offset:offset+512]
                handler.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
            if clean:
                trailer = b"X-Fixture-Lines: " + str(total).encode() + b"\r\n" if total % 2 else b""
                handler.wfile.write(b"0\r\n" + trailer + b"\r\n")
            else:
                handler.close_connection = True
            handler.wfile.flush()
        return chunk_stream

    cases = [1, 5000] + [random.Random(seed).randint(1, 5000) for seed in range(1, 19)]
    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)
        with endpoint(cert, script) as (address, requests):
            credentials = nca.Credentials.from_token("local-chunks-fixture", ca=str(cert[0]))
            with nca.Cluster.connect([f"https://{address}"], credentials, timeout=5) as cluster:
                instance = cluster.apps.get("app").pods.get("web").instances()[0]
                for clean in (True, False):
                    for index, total in enumerate(cases):
                        yielded = []
                        started = time.monotonic()
                        try:
                            for line in instance.logs(follow=True):
                                yielded.append(int(line))
                        except nca.TransportError:
                            assert not clean
                        else:
                            assert clean, f"case {index} ended without the terminating chunk"
                        assert yielded == list(range(total))
                        emit("PYFT-008", index=index, clean_terminator=clean, lines=total,
                             elapsed_s=time.monotonic() - started, error=None if clean else "TransportError",
                             pathway=urlsplit(requests[-1].path).path)


def limits_and_close():
    mode = "max"
    cap = 16 * 1024 * 1024
    released = threading.Event()

    def script(req):
        path = urlsplit(req.path).path
        if path == "/v1/status":
            return answer({"id": "cluster", "name": "scripted", "revision": 0, "voters": ["m1"]})
        if path == "/v1/machines":
            return answer({"items": [{"id": "m1", "daemon_version": "1.0.0"}]})
        if path == "/v1/apps/app":
            return answer({"name": "app"})
        if path == "/v1/apps/app/pods/web":
            return answer({"name": "web", "image": "busybox:stable"})
        if path == INSTANCE_PATH:
            return answer([{"name": "web-0"}])
        assert path == LOG_PATH

        def chunk_stream(handler):
            handler.send_response(200)
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            if mode == "close":
                handler.wfile.write(b"6\r\nfirst\n\r\n")
                handler.wfile.flush()
                try:
                    handler.connection.settimeout(3)
                    closed = not handler.connection.recv(1)
                except TimeoutError:
                    closed = False
                except OSError:
                    closed = True
                if closed:
                    released.set()
                handler.close_connection = True
                return
            length = cap + (mode == "oversized")
            payload = b"x" * (length - 1) + b"\n"
            for offset in range(0, length, 32768):
                part = payload[offset:offset+32768]
                handler.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
            try:
                handler.wfile.write(b"0\r\n\r\n")
            except OSError:
                pass
        return chunk_stream

    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)
        with endpoint(cert, script) as (address, _):
            credentials = nca.Credentials.from_token("local-chunks-fixture", ca=str(cert[0]))
            with nca.Cluster.connect([f"https://{address}"], credentials, timeout=5) as cluster:
                instance = cluster.apps.get("app").pods.get("web").instances()[0]
                accepted = list(instance.logs(follow=True))
                assert len(accepted) == 1 and len(accepted[0]) == cap - 1
                mode = "oversized"
                try:
                    list(instance.logs(follow=True))
                except nca.TransportError as error:
                    assert "line too long" in error.message
                else:
                    raise AssertionError("an oversized line was accepted")
                emit("PYEDGE-011", chunked_line_limit_bytes_including_delimiter=cap,
                     first_oversized_bytes=cap+1, acceptance_and_refusal=True)

                mode = "close"
                for action in ("break", "close"):
                    released.clear()
                    if action == "break":
                        for item in instance.logs(follow=True):
                            assert item == "first"
                            started = time.monotonic()
                            break
                    else:
                        iterator = instance.logs(follow=True)
                        assert next(iterator) == "first"
                        started = time.monotonic()
                        iterator.close()
                    assert released.wait(2)
                    emit("PYFT-008", action=action, peer_eof_s=time.monotonic() - started)


def live_follow_stop():
    endpoints = os.environ["NCA_ENDPOINTS"].split(",")
    creds = nca.Credentials.from_token(os.environ["NCA_TOKEN"], ca=os.environ["NCA_CA"])
    app = "log-stop-" + uuid.uuid4().hex[:6]
    command = 'trap "exit 0" TERM; i=0; while true; do printf "%d\\n" "$i"; i=$((i+1)); sleep 0.1; done'
    spec = nca.Pod("work", "busybox:stable", command=["sh", "-ec", command],
                   resources=nca.Resources(cpu=0.1, memory="24Mi"),
                   placement=nca.Placement(cells=["review-outside"]),
                   lifecycle=nca.Lifecycle(grace_period="10s"))
    with nca.Cluster.connect(endpoints, creds, timeout=12) as cluster:
        cluster.apply(nca.Blueprint(apps=[nca.App(app, pods=[spec])]))
        docker_logs = None
        try:
            pod = cluster.apps.get(app).pods.get(spec.name)
            deadline = time.monotonic() + 85
            while time.monotonic() < deadline:
                running = [instance for instance in pod.instances() if str(instance.status).lower() == "ready"]
                if running:
                    (instance,) = running
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("live follow-stop workload never became Ready")
            machine = os.environ["NCA_REVIEW_PREFIX"] + "-m2"
            runtime = subprocess.run(
                ["docker", "exec", machine, "docker", "ps", "-q", "--filter", f"label=nca.alloc={app}/work/0"],
                check=True, capture_output=True, timeout=10, text=True,
            )
            (container_id,) = runtime.stdout.strip().splitlines()
            docker_logs = subprocess.Popen(
                ["docker", "exec", machine, "docker", "logs", "--follow", container_id],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            opened = threading.Event()
            observed = []

            def read():
                for line in instance.logs(follow=True):
                    observed.append(int(line))
                    if len(observed) >= 10:
                        opened.set()
                return time.monotonic()

            with ThreadPoolExecutor(max_workers=1) as pool:
                reader = pool.submit(read)
                try:
                    assert opened.wait(10)
                    start = time.monotonic()
                    pod.stop()
                    ended = reader.result(timeout=20)
                except BaseException:
                    cluster.disconnect()
                    raise
            output, stderr = docker_logs.communicate(timeout=10)
            expected = [int(line) for line in output.splitlines() if line.isdigit()]
            assert expected and observed and expected[-1] == observed[-1], (expected[-5:], observed[-5:], stderr)
            assert observed == list(range(len(observed)))
            assert ended-start <= 20, ended-start
            emit("PYFT-008", live_stop_elapsed_s=ended-start, live_lines=len(observed),
                 SDK_last=observed[-1], Docker_last=expected[-1], terminated_cleanly=True)

            pod.start()
            deadline = time.monotonic() + 85
            while time.monotonic() < deadline:
                ready = [entry for entry in pod.instances() if str(entry.status).lower() == "ready"]
                if ready:
                    (instance,) = ready
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("restarted follow workload never became Ready")

            def open_sockets():
                sample = subprocess.run(
                    ["ss", "-Htnp", "state", "established", "dport", "=", ":7400"],
                    capture_output=True, check=True, timeout=1, text=True,
                )
                return {tuple(row.split()[2:4]) for row in sample.stdout.splitlines()
                        if f"pid={os.getpid()}," in row}

            previous = open_sockets()
            for count, item in enumerate(instance.logs(follow=True), start=1):
                int(item)
                if count == 10:
                    active = open_sockets() - previous
                    assert len(active) == 1, (previous, active)
                    released_at = time.monotonic()
                    break
            else:
                raise AssertionError("follow ended before line 10")
            while active & open_sockets():
                assert time.monotonic() - released_at < 2
                time.sleep(0.025)
            elapsed = time.monotonic() - released_at
            assert elapsed < 2
            emit("PYFT-008", live_break_after_lines=count, ss_established_stream_disappeared=True,
                 peer_eof_s=elapsed)
        finally:
            if docker_logs is not None and docker_logs.poll() is None:
                docker_logs.kill()
                docker_logs.wait()
            with nca.Cluster.connect(endpoints, creds, timeout=12) as cleanup:
                cleanup.apps.delete(app)


def main():
    medium = sys.argv[2]
    if medium == "scripted":
        scripted()
    elif medium == "follow-cuts":
        follow_cases()
    elif medium == "limits":
        limits_and_close()
    elif medium == "live-stop":
        live_follow_stop()
    else:
        live(medium)


if __name__ == "__main__":
    main()

