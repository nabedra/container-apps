"""VROLL-002 supplement: check votes from a second trial begun during handover."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import math
import subprocess
import sys
import time

from handover.driver import (
    Api, BODY, FAILURES, IP, PREFIX, Pods, WRITE_HASH, containers, count_replies, generation_snapshot,
    note, observe, pod_rows, rates, reply_window, requests, require, running_generation, say, send,
    sleep_until, terminal, until,
)

APP = "writer"
HOST = f"{APP}.test"
RESERVE = "writer-old"
CANDIDATE = "writer-new"
UPLOADS = [f"write-{number:02d}" for number in range(1, 13)]
WRITER_LOAD = "load-writer.jsonl"
PREFIX_BYTES = 1024


def writer_window(start, end, expected):
    rows = requests(start, end, WRITER_LOAD)
    observed_rates = rates(rows, end - start)
    note("writer-window", start=start, end=end, expected=expected,
         rates=observed_rates, replies=count_replies(rows))
    return (observed_rates["G"] >= 3.8 and observed_rates["P"] >= 0.95
            and all(row["st"] == 200 and row.get("v") == expected for row in rows))


def ready(pods, version, limit):
    def all_ready():
        rows = pod_rows(pods, version, "ready")
        return rows if len(rows) == 3 else None

    rows = until(f"three ready pods for {version}", limit, all_ready, 0.02)
    require(rows, f"three pods did not get ready for {version}")
    times = sorted(row["t"] for row in rows)
    note("readiness", version=version, ready=times)
    return times


def writer_pods():
    return sorted((pod for pod in containers() if pod["v"] == RESERVE and pod["running"]),
                  key=lambda pod: pod["id"])


def begin_upload(token, client):
    client.putrequest("POST", "/upload", skip_host=True)
    client.putheader("Host", HOST)
    client.putheader("X-Write-Id", token)
    client.putheader("Content-Length", str(len(BODY)))
    client.putheader("Connection", "close")
    client.endheaders(BODY[:PREFIX_BYTES])


def finish_upload(token, client):
    try:
        client.send(BODY[PREFIX_BYTES:])
        reply = client.getresponse()
        return {"write": token, "t": time.time(), "status": reply.status,
                "version": reply.getheader("X-Version"), "sha256": reply.read().decode()}
    except (OSError, http.client.HTTPException) as error:
        return {"write": token, "t": time.time(), "status": 0, "error": type(error).__name__}


def inspect_uploads(pods, replies, suffix_at, writer_ready, start):
    with pods.lock:
        rows = [row for row in pods.lines if row.get("write") in UPLOADS]
    last_reply = max(reply["t"] for reply in replies)
    deadline = writer_ready[0] + 10
    rejects = [row for row in rows if row["e"] == "upload-reject"]
    ordinary = [row for row in pod_rows(pods, CANDIDATE, "request") if start <= row["t"] <= last_reply]
    # Count every logged ordinary candidate reply as a success to bound the tail conservatively.
    trials, broken = len(ordinary) + len(rejects), len(rejects)
    chance = sum(math.comb(trials, k) * 0.01**k * 0.99**(trials - k) for k in range(broken, trials + 1))
    note("writer-upload-evidence", original_deadline_at_least=deadline, suffix=suffix_at, upstream=rows,
         client_replies=replies, ordinary_candidate_replies=len(ordinary), upper_tail_at_one_percent=chance)
    observe(len(rejects) == len(UPLOADS) and all(row["status"] == 500 and row["v"] == CANDIDATE
            and suffix_at <= row["t"] < deadline and row["bytes"] == len(BODY) and row["sha256"] == WRITE_HASH
            for row in rejects)
            and all(reply["status"] == 500 and reply["version"] == CANDIDATE
                    and reply["sha256"] == WRITE_HASH and reply["t"] < deadline for reply in replies),
            "B returned 12 real HTTP 500 responses before its original observation window ended")
    by_token = {token: sorted((row for row in rows if row["write"] == token), key=lambda row: row["t"])
                for token in UPLOADS}
    observe(all([row["e"] for row in trace] == ["upload-start", "upload-prefix", "upload-reject"]
                and len({row["id"] for row in trace}) == 1 and all(row["v"] == CANDIDATE for row in trace)
                for trace in by_token.values()),
            "each B POST reached one candidate pod once and produced no commit or replay")
    observe(broken >= 3 and chance < 0.00001,
            "B's observed failure burst exceeds the VROLL-002 rejection threshold at a 1% baseline rate")
    return min((row["t"] for row in rejects), default=suffix_at)


def exercise(api, pods):
    baseline = time.time()
    say("collecting 65 s of healthy A and B reserve traffic")
    sleep_until(baseline + 65)
    require(reply_window(baseline + 3, baseline + 63, "web-old"), "A baseline missed its load or served bad replies")
    require(writer_window(baseline + 3, baseline + 63, RESERVE), "B baseline missed its load or served bad replies")
    reserve_before = writer_pods()
    require(len(reserve_before) == 3, "B must have three running reserve pods")
    api.new_events()
    incumbent = running_generation()
    before = generation_snapshot(incumbent, "before")
    deploy_a = send(api, "web-new", "good")
    a_ready = ready(pods, "web-new", 80)[-1]
    clients = {}
    switch = None
    try:
        sleep_until(a_ready + 4)
        asked = note("switch-requested", version="web-new")["t"]
        switch = subprocess.Popen(["docker", "exec", f"{PREFIX}-m1", "nca", "ingress", "--switch"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        sleep_until(a_ready + 4.5)
        activating = generation_snapshot(incumbent, "waiting-for-A")
        require(reply_window(a_ready + 2.8, a_ready + 3.8, "web-new"),
                "A was not handling full traffic before its switch was requested")
        require(activating["serving"] == incumbent and activating["old"]["pid"] == before["old"]["pid"] > 0
                and activating["successor"]["pid"] > 0 and activating["successor"]["state"] == "activating",
                "the incumbent was not serving while its successor was waiting")
        sleep_until(a_ready + 5.25)
        requested_b = note("writer-deploy-requested")["t"]
        deploy_b = send(api, CANDIDATE, "reject-upload", app=APP)
        writer_ready = ready(pods, CANDIDATE, max(0, a_ready + 8.7 - time.time()))
        writer_answer = until("B candidate returns a real success before the split POSTs",
                              max(0, a_ready + 9 - time.time()),
                              lambda: next((row for row in requests(writer_ready[0], time.time(), WRITER_LOAD)
                                            if row["st"] == 200 and row.get("v") == CANDIDATE), None), 0.015)
        require(writer_answer, "B was not serving real requests before the uploads")
        note("writer-candidate-served", reply=writer_answer)
        sleep_until(a_ready + 9)
        note("writer-prefixes-sent", tokens=UPLOADS, bytes_each=PREFIX_BYTES)
        for token in UPLOADS:
            client = http.client.HTTPConnection(IP[1], 80, timeout=12)
            clients[token] = client
            begin_upload(token, client)
        prefixes = until("all twelve prefixes reached B's candidate",
                         max(0, a_ready + 9.95 - time.time()),
                         lambda: len(pod_rows(pods, CANDIDATE, "upload-prefix")) == len(UPLOADS), 0.015)
        require(prefixes, "the split POSTs did not all reach B's trial before A's window ended")
        admitted = generation_snapshot(incumbent, "B-prefixes-received")
        sleep_until(a_ready + 11.5)
        generation_snapshot(incumbent, "holding-B-uploads")
        # The control shortens the deadline to A's cutoff plus its 3 s silence interval.
        # Release at a fixed time, so the successor may still be waiting on a corrected build.
        sleep_until(a_ready + 14.5)
        suffix_at = note("writer-suffixes-sent", bytes_each=len(BODY) - PREFIX_BYTES,
                         switch_cli_pending=switch.poll() is None)["t"]
        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            pending = [pool.submit(finish_upload, token, client) for token, client in clients.items()]
            replies = [future.result() for future in pending]
        _, errors = switch.communicate(timeout=28)
        note("switch-returned", rc=switch.returncode, error=errors.strip())
    finally:
        for client in clients.values():
            client.close()
        if switch and switch.poll() is None:
            switch.terminate()
            switch.wait(timeout=5)

    after = generation_snapshot(incumbent, "after-switch")
    earliest_fault = inspect_uploads(pods, replies, suffix_at, writer_ready, requested_b)
    observe(asked < requested_b < writer_ready[0] < a_ready + 9.95 and admitted["serving"] == incumbent,
            "B started and accepted requests while A's ingress handover was still pending")
    observe(switch.returncode == 0 and after["serving"] == incumbent + 1
            and after["successor"]["pid"] == activating["successor"]["pid"] and after["successor"]["state"] == "active",
            "the same successor completed the real ingress switch")
    result_a = until("terminal state for A", 60, lambda: terminal(api, deploy_a), 0.2)
    observe(result_a and result_a["state"] == "ready", "A's healthy trial reached ready")
    a_serving = time.time() + 1
    result_b = until("terminal state for B", 60, lambda: terminal(api, deploy_b), 0.2)
    require(result_b, "B never reached a terminal state")
    b_start = earliest_fault + 3
    sleep_until(max(a_serving + 6, b_start + 61))
    fact = api.facts(APP, deploy_b)
    degraded = [event for event in api.new_events() if event.get("type", event.get("kind")) == "app.degraded"]
    reserve_after = writer_pods()
    with pods.lock:
        reserve_events = [event for event in pods.events if event["v"] == RESERVE and event["t"] >= requested_b]
    note("overlap-verdict-inputs", a=result_a, b=fact["deployment"], b_status=fact["status"],
         degraded=degraded, reserve_before=reserve_before, reserve_after=reserve_after, reserve_events=reserve_events,
         held_writer_replies=count_replies(requests(a_ready + 10.75, a_ready + 12.25, WRITER_LOAD)))
    observe(reply_window(a_serving, a_serving + 5, "web-new"), "A kept serving healthy traffic after handover")
    observe(result_b["state"] == "failed" and fact["deployment"]["state"] == "failed"
            and fact["status"].get("state") == "failed" and "500" in str(result_b.get("message"))
            and len(degraded) == 1,
            "B ended failed and reported one HTTP 500 degradation")
    observe(reserve_after == reserve_before and not reserve_events, "all three B reserve pods kept running")
    observe(writer_window(b_start, b_start + 60, RESERVE),
            "B's reserve served every reply in the 60 s recovery window")


def main():
    api, pods = Api([1, 2, 3]), Pods()
    try:
        baseline_a = send(api, "web-old", "good")
        baseline_b = send(api, RESERVE, "good", app=APP)
        for label, deployment in (("A", baseline_a), ("B", baseline_b)):
            result = until(f"baseline deployment for {label}", 120, lambda: terminal(api, deployment), 0.2)
            require(result and result["state"] == "ready", f"the baseline deploy for {label} did not become ready")
        exercise(api, pods)
    finally:
        for process in pods.processes:
            process.terminate()
        for process in pods.processes:
            process.wait(timeout=5)
    return bool(FAILURES)


if __name__ == "__main__":
    sys.exit(main())
