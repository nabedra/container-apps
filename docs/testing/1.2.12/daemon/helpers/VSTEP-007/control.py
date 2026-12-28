"""The negative control of VSTEP-007: on the release build of 1.2.11 version 1 answers blue, version 2 (another image,
green) breaks every request and fails, and then a machine with a pod of version 1 is killed or drained. The record
says that the pod comes back as image 1 with green.

    python3 control.py NCA_1.2.11 OUT kill|drain      OUT/control/ is what the evidence keeps
"""
import collections
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, say, timed, until  # noqa: E402


def answers(rows):
    """How many answers each image gave with each color and status. A pod that comes back with the settings of
    version 2 also breaks as version 2 does."""
    return dict(collections.Counter(f"image {v.image} {v.color} {v.status}" for v in rows if v.version))


out, how = Path(sys.argv[2]), sys.argv[3]
BACK = 180  # seconds a lost pod gets to come back. The record gives the product 120
with timed(), Cluster("vstep007control", sys.argv[1], out, machines=4) as cluster:
    keep = out / "control"
    keep.mkdir()
    app = {"host": "web.test", "scale": 4}
    say(f"version 1: {cluster.ended(cluster.deploy('web', image='1', env={'COLOR': 'blue'}, **app))['state']}")
    before = cluster.containers("web")
    load = cluster.visitors("web.test", get=100, visitors=1000)
    time.sleep(5)
    deployment = cluster.deploy("web", image="2", env={"COLOR": "green", "FAIL": "500"}, **app)
    failed = cluster.ended(deployment)
    say(f"version 2: {failed['state']}: {failed['message']}")
    time.sleep(15)  # past everything the trial still does
    left = cluster.containers("web")

    leader = cluster.leader()
    victim = next(m for m in ("m4", "m3") if m != leader and any(
        c["machine"] == m and c["image"] == "1" for c in left))
    lost = [c for c in left if c["machine"] == victim]
    gone = time.time()
    cluster.kill(victim) if how == "kill" else cluster.drain(victim)
    say(f"{how} {victim} (leader {leader}) with {[(c['alloc'], c['image'], c['color']) for c in lost]}")
    known = {c["id"] for c in left}

    def back():
        return [c for c in cluster.containers("web") if c["id"] not in known]

    returned = until("a pod is started for the lost one", BACK, back, 1) or []
    began = time.time()
    time.sleep(30)  # it gets requests once it was ready for 10 s
    returned = back()
    visits = load.stop()
    since = visits.between(began)
    result = {
        "build": (out / "version.txt").read_text().split("\n")[0],
        "deploy_of_2": {"state": failed["state"], "message": failed["message"]},
        "lost": {"how": how, "machine": victim, "leader": leader, "pods": lost},
        "came_back": [{**c, "after_s": round(c["started"] - gone, 1)} for c in returned],
        "watched_s": round(time.time() - gone),
        "status_at_the_end": cluster.status("web"),
        "pods_at_the_end": [{k: p[k] for k in ("id", "slot", "generation", "state", "ready", "machine_id", "message")}
                            for p in cluster.pods("web")],
        "answers_before_the_deploy": answers(visits.between(0, deployment["at"])),
        "answers_at_the_end": answers(since),
        "requests": len(visits), "failed_after_it": len(visits.between(gone).failed()),
        "containers_before": before, "containers_after_the_failed_deploy": left,
        "containers_at_the_end": cluster.containers("web"),
        "events": [{k: e[k] for k in ("type", "timestamp", "data")} for e in cluster.events(app="web")],
    }
    result["as_the_record_says"] = bool(returned) and all((c["image"], c["color"]) == ("1", "green") for c in returned)
    (keep / "result.json").write_text(json.dumps(result, indent=1) + "\n")
    (keep / "version.txt").write_text((out / "version.txt").read_text())
    since.save(keep / "load-at-the-end.tsv.gz")
    for key in ("came_back", "answers_at_the_end", "pods_at_the_end", "failed_after_it", "as_the_record_says"):
        say(f"{key}: {result[key]}")
sys.exit(not result["as_the_record_says"])
