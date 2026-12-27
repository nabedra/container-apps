"""Two fixed-rate intervals. Timings end on a committed deploy response."""
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from nabedra_container_apps import App
from fixture import Worker, bootstrap, cli, clock, log, mx, request, rows, sql, status, run, wait


def counters(n):
    # The daemon's user + system CPU ticks and the machine's Ethernet traffic.
    return list(map(int, mx(n, "sh", "-ec", """
        p=$(systemctl show -p MainPID --value nca)
        awk '{print $14+$15}' /proc/$p/stat
        cd /sys/class/net/eth0/statistics
        cat rx_bytes tx_bytes
    """).split()))


def writes():
    device = os.stat("/").st_dev
    stat = Path(f"/sys/dev/block/{os.major(device)}:{os.minor(device)}/stat")
    data = list(map(int, stat.read_text().split()))
    return data[4], data[7]


def sample(n):
    return int(sql(n, "SELECT log_idx FROM applied"))


def deploy(image, size, i, start):
    app = App("pulse", image=image, port=8080, scale=1, reserved_cpu=0.05, reserved_memory="32Mi",
              max_memory="64Mi", stop_timeout="1s", requires={"host": "real"},
              command=["sh", "-c", f"echo {size}-{i} >/tmp/index.html; exec httpd -f -p 8080 -h /tmp"])
    body = {"resources": [{"kind": "app", "spec": app.to_dict()}]}
    t = clock()
    result = request(1, "/v3/deploy", body)
    ms = round(1000*(clock()-t), 3)
    log("commit", workers=size, n=i, at=round(t-start, 3), ms=ms, deployment=result["id"])
    return result["id"], ms, t-start


def interval(workers, votes):
    size = len(workers)
    def registered():
        active = {m["id"] for m in rows().values() if m["role"] == "worker" and m["state"] == "active"}
        return active == {w.mid for w in workers}

    wait("registered workers", registered)
    first = rows()
    assert len(first) == size+3 and sum(m["role"] == "worker" for m in first.values()) == size
    leader = next(n for n, m in first.items() if m["raft_role"] == "leader")
    before = counters(leader)
    writes0, ms0 = writes()
    jobs, reports, changes, lags, backlog, delays = [], [], [], [], [], []
    roles = {n: (m["role"], m["raft_role"]) for n, m in first.items()}
    with ThreadPoolExecutor(36) as pool:
        start = clock()
        # A new status receipt every second, naming the last sampled applied point.
        # Each worker owns a single serial connection, as in the actual sender.
        idx = sample(leader)
        for tick in range(60):
            time.sleep(max(0, start+tick-clock()))
            delays.append(round(clock()-start-tick, 4))
            backlog.append(sum(not f.done() for f in reports))
            reports.extend(pool.submit(w.report, leader, idx) for w in workers)
            if tick % 5 == 0:
                jobs.append(pool.submit(deploy, sys.argv[1], size, tick//5, start))
            current = status()
            members = rows()
            observed = {n: (m["role"], m["raft_role"]) for n, m in members.items()}
            if sorted(current["voter_ids"]) != votes or observed != roles:
                changes.append([tick, current["voter_ids"], observed])
            measured = list(pool.map(sample, [1, 2, 3]))
            idx = measured[leader-1]
            lags.append([max(0, idx-j) for n, j in enumerate(measured, 1) if n != leader])
        time.sleep(max(0, start+60-clock()))
        backlog.append(sum(not f.done() for f in reports))
        for f in reports:
            f.result()
        results = [job.result() for job in jobs]
    duration = clock()-start
    writes1, ms1 = writes()
    after = counters(leader)
    commits = [m for _, m, _ in results]
    ack = int(sql(leader, "SELECT COUNT(*) FROM machine_view_loaded WHERE machine IN "
                  "(SELECT machine FROM machine_identity WHERE NOT control_plane) AND idx > 0"))
    ok = (len(set(d for d, _, _ in results)) == 12 and len(reports) == size*60 and ack == size
          and not changes and sorted(status()["voter_ids"]) == votes
          and all(abs(t-5*i) < 0.3 for i, (_, _, t) in enumerate(results)))
    log("interval", ok=ok, workers=size, seconds=round(duration, 3), commits=len(results),
        median_ms=round(statistics.median(commits), 3), p95_ms=max(commits),
        reports=len(reports), workers_acked=ack, pending=backlog, follower_lag=lags,
        leader=leader, changes=changes, votes=votes, max_delay=max(delays),
        cpu_cores=round((after[0]-before[0])/os.sysconf("SC_CLK_TCK")/duration, 4),
        eth_rx=after[1]-before[1], eth_tx=after[2]-before[2],
        writes=writes1-writes0, write_ms=round((ms1-ms0)/(writes1-writes0), 4))
    return ok


def main():
    bootstrap()
    votes = sorted(status()["voter_ids"])
    for m in rows().values():
        cli(1, "machine", "label", m["id"], "host=real")
    workers = []
    results = []
    for size in (3, 30):
        for i in range(len(workers), size):
            workers.append(Worker(40+i))
        results.append(interval(workers, votes))
    assert all(results)


run(main)
