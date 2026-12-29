"""VVOL-005: an app never runs without its volumes. python3 check.py BINARY OUT [--control]"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
from kit import disk, folder, main, say, until  # noqa: E402

SENTENCES = {
    "1": "After 3 stops and 2 kills `stored` starts on the disk and the folder with everything",
    "2": "Ready at most 60 s after the machine answers",
    "3": "A restart of the daemon touches nothing, and after a stop with the volumes gone (1) and (2) hold",
    "4": "A failed health check: restarted within 90 s with the folder and every line",
    "5": "No start on the machine's own disk, no file under a mount",
    "6": "The run of a job whose container was not started yet succeeds, once",
}


def came_back(kit, n, mark, answered, what):
    """`stored` started since `mark` on both volumes with everything, and is ready in time."""
    ready = kit.wait_ready(["stored"], 90, answered, mark[2])["stored"]
    kit.check("2" if n == "1" else n, f"{what}: ready after the answer", ready is not None and ready <= 60,
              "never" if ready is None else f"{ready:.1f} s")
    until("both start lines", lambda: len(kit.after(mark, "stored")) >= 2, 15)
    starts = kit.after(mark, "stored")
    bad = [b for b in (kit.good(s, mark) for s in starts) if b]
    paths = {s.path for s in starts}
    kit.check(n, f"{what}: on its volumes with everything", not bad and paths == {"/data", "/shared"},
              "; ".join(bad) or " ".join(f"{s.path} {s.fs} {s.lines} lines (had {mark[1].get(('stored', '0', s.path, s.path[1:]))})" for s in starts))


def run(kit, control):
    both = {"/data": disk("data"), "/shared": folder("shared")}
    kit.deploy(kit.writer("stored", both), kit.writer("web", {"/shared": folder("shared")}, web=True))
    ready = kit.wait_ready(["stored", "web"], 120)
    say("ready", ready)
    until("both files made", lambda: len(kit.made) == 3, 60)
    time.sleep(8)
    for i, how in enumerate(["stop"] * 3 + ["kill"] * 2):
        kit.power(how)
        mark = kit.mark()
        _, answered = kit.boot()
        came_back(kit, "1", mark, answered, f"{how} {i + 1}")
        kit.wait_ready(["web"], 90, fresh=mark[2])
        time.sleep(6)
        if control and i == 0:
            break
    if not control:
        daemon(kit)
        health(kit)
        job(kit)
    wrong = [f"{s.name} {s.path} on {s.fs}" for s in kit.starts if s.fs != {"/data": "ext4", "/shared": "nfs4"}[s.path]]
    kit.check("5", "every start of the run on its volume", not wrong, f"{len(wrong)} of {len(kit.starts)} wrong {wrong[:3]}")
    files = kit.beneath()
    kit.check("5", "files under the mounts", files == 0, files)


def daemon(kit):
    for i in range(3):
        before = {a: kit.of(a) for a in ("stored", "web")}
        t = time.time()
        kit.m("systemctl", "restart", "nca")
        kit.answering()
        time.sleep(12)
        same = before == {a: kit.of(a) for a in ("stored", "web")}
        gaps = [kit.gap(a, p, since=t - 3) for a, p in (("stored", "/data"), ("stored", "/shared"), ("web", "/shared"))]
        kit.check("3", f"daemon restart {i + 1}: the same containers, no gap over 3 s", same and max(gaps) <= 3,
                  f"same {same}, longest {max(gaps):.2f} s")
    kit.m("systemctl", "stop", "nca")
    kit.m("sh", "-c", "docker kill $(docker ps -q --filter name=^nca-)")
    time.sleep(1.5)
    mark = kit.mark()
    kit.m("sh", "-c", "umount /var/lib/nca/volumes/_mounts/*/")
    left = kit.m("sh", "-c", "findmnt -rn -o TARGET | grep _mounts || true")
    if left:
        raise RuntimeError(f"still mounted: {left}")
    kit.m("systemctl", "start", "nca")
    came_back(kit, "3", mark, kit.answering(), "daemon stopped, containers killed, volumes unmounted")
    kit.wait_ready(["web"], 60, fresh=mark[2])
    time.sleep(5)


def health(kit):
    (cid, _, _, started), = kit.of("web")
    folder_, = [kit.folder_of(v) for v in kit.volumes("web")]
    kit.m("umount", "-l", folder_)
    mark = kit.mark()
    t = time.time()
    kit.m("docker", "exec", cid, "pkill", "httpd")
    _, at = until("web is restarted", lambda: [c for c in kit.of("web") if c[3] != started], 120)
    kit.check("4", "restarted after its health check failed", at and at - t <= 90, at and f"{at - t:.1f} s")
    until("its start line", lambda: kit.after(mark, "web"), 20)
    starts = kit.after(mark, "web")
    bad = [b for b in (kit.good(s, mark) for s in starts) if b]
    kit.check("4", "that start has the folder with every line", starts and not bad,
              "; ".join(bad) or [f"{s.fs} {s.lines} lines (had {mark[1][('web', '0', '/shared', 'shared')]})" for s in starts])
    said = kit.m("sh", "-c", "journalctl -u nca -b --no-pager -o cat | grep -c 'health check failed' || true")
    kit.check("4", "the daemon says that the health check failed", int(said or 0) > 0, said)


def job(kit):
    spec = {"id": "late", "image": "busybox:stable", "reserved_cpu": 0.05, "reserved_memory": 32 << 20,
            "command": ["sh", "-c", "echo it ran; sleep 5"]}
    kit.call("POST", "/v3/deploy", {"resources": [{"kind": "job", "spec": spec}]})
    kit.m("pkill", "-STOP", "-x", "containerd")
    run_ = kit.call("POST", "/v3/jobs/late/runs", {})
    made, _ = until("its container is made", lambda: kit.m("docker", "ps", "-a", "--format", "{{.ID}} {{.Status}}", "--filter",
                                                          "name=late", "--filter", "status=created"), 40)
    kit.check("6", "the container was made and not started when the machine died", made, made)
    kit.power("kill")
    kit.boot()
    rid = run_.get("run_id") or run_.get("id")
    done, _ = until("the run ends", lambda: (lambda r: r if r.get("state") in ("succeeded", "failed", "canceled", "expired")
                                            else None)(kit.call("GET", f"/v3/runs/{rid}", ok=False)), 180, 1)
    kit.check("6", "the run succeeded", (done or {}).get("state") == "succeeded", done and {k: done.get(k) for k in ("state", "attempt", "message")})
    time.sleep(3)
    ran = [l for l in (kit.out / "containers.log").read_text().splitlines() if "late" in l and l.endswith("it ran")]
    kit.check("6", "its command ran exactly once", len(ran) == 1, len(ran))


if __name__ == "__main__":
    main(run, SENTENCES, ("1", "5"), 1, "v005")
