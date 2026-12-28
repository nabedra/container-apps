"""Uses each part of the harness once on a real cluster, so that a check that fails can blame the product. It needs
no feature of 1.2.12.

    python3 selftest.py NCA OUT      about 2 minutes, exit 0 when every line says ok
"""
import sys
import time
from pathlib import Path

from harness import App, Cluster, Route, say, until
from nabedra_container_apps import Login, PrivateImage, Secret

bad = []


def check(what, right, seen=""):
    say(f"{'ok ' if right else 'BAD'} {what} {seen}")
    if not right:
        bad.append(what)


def load(cluster, name, seconds=6, host="web.test", **options):
    visits = cluster.visitors(host, name=name, seconds=seconds, **options)
    visits.process.wait(seconds + 30)
    rows, total = visits.stop(), visits.sum
    check(f"load {name}", len(rows) == total["requests"] and not rows.failed()
          and {v.ingress for v in rows} == {"m1", "m2"} and abs(total["rate"] / total["asked"] - 1) < 0.02 and total["late_p99"] < 0.1,
          f"{total} failed {[(v.status, v.reason) for v in rows.failed()[:3]]}")
    return rows


def main(cluster):
    routes = [Route("web.test", https=False), Route("sealed.test", https="internal")]
    ready = cluster.ended(cluster.deploy("web", image="1", routes=routes, env={"COLOR": "blue"}))
    pods = cluster.containers("web")
    check("a deploy", ready["state"] == "ready" and [c["image"] for c in pods] == ["1"] * 4
          and {c["color"] for c in pods} == {"blue"}, [(c["machine"], c["alloc"], c["image"]) for c in pods])
    check("the API's pods", len(cluster.pods("web")) == 4 and cluster.status("web")["ready_pods"] == 4)

    rows = load(cluster, "http1", get=200, post=20)
    check("every pod answers", len({v.pod for v in rows}) == 4 and {v.color for v in rows} == {"blue"})
    check("a tenth is POST", 0.08 < len(rows.where(method="POST")) / len(rows) < 0.1)
    rows = load(cluster, "both", http="both", connections="own", visitors=200)
    check("HTTP/1.1 and HTTP/2", {v.http for v in rows} == {"1", "2"} and any(v.reused for v in rows))
    load(cluster, "sealed", host="sealed.test", http="2", tls=True, who="header:X-User")
    load(cluster, "new", http="both", connections="new", who="nothing")
    load(cluster, "fast", get=1000, http="both")

    # Pods change while they run, and the log of the pods sees what they got.
    visits = cluster.visitors("web.test", name="told", get=100, who="nothing")
    time.sleep(2)
    told = cluster.tell(cluster.containers("web"), FAIL=500, FAIL_FOR=2)
    time.sleep(4)
    rows = visits.stop()
    broke = rows.failed()
    check("told to break for 2 s", 150 < len(broke) < 260 and all(v.status == 500 for v in broke)
          and told - 1 < broke[0].begin and broke[-1].begin < told + 3, len(broke))
    logged = {x["id"] for x in cluster.pods_log.find(e="request", got="500")}
    check("the pods logged them", {str(v.id) for v in broke} <= logged)

    one = cluster.containers("web")[0]
    at = cluster.tell([one], EXIT_AFTER=0)
    exits = until("the exit", 60, lambda: [x for x in cluster.pods_log.find(e="die") if x["t"] > at - 1])
    check("told to exit", bool(exits) and exits[0]["exit_code"] == 1 and exits[0]["container"] == one["id"])
    check("it is back", bool(until("4 ready pods", 60, lambda: cluster.status("web")["ready_pods"] == 4)))

    # The registries.
    first, second = cluster.push("1", "web:latest"), None
    cluster.deploy("latest", image=first["ref"], scale=1)
    second = cluster.push("2", "web:latest")
    check("latest moves", first["ref"] == second["ref"] and first["digest"] != second["digest"])
    user, password = cluster.login()
    answer = cluster.call("PUT", "/v3/secrets/registry", {"value": password})
    check("a secret", answer["status"] < 300, answer["status"])
    private = PrivateImage(cluster.push("2", "own:1", private=True)["ref"],
                           credentials=Login(username=user, password=Secret("registry")))
    ready = cluster.ended(cluster.deploy("private", image=private, scale=1))
    check("a private image", ready["state"] == "ready", ready.get("message"))

    # A machine that dies and comes back, and one that is drained.
    say(f"the leader is {cluster.leader()} of {cluster.ids()}")
    killed = cluster.kill("m3")
    check("a killed machine has no containers", all(c["machine"] != "m3" for c in cluster.containers()))
    cluster.start("m3")
    check("its pod is back", bool(until("a pod on m3", 60, lambda: any(
        c["machine"] == "m3" for c in cluster.containers("web")), 1)))
    check("the log of the pods goes on", bool(until("a start on m3", 10, lambda: [
        x for x in cluster.pods_log.find(machine="m3", e="start") if x["t"] > killed])))
    answer = cluster.drain("m3")
    check("a drain", answer["status"] < 300, answer["status"])
    check("its pods move", bool(until("no pod on m3", 120, lambda: not any(
        c["machine"] == "m3" for c in cluster.containers("web")), 1)))
    check("events", {"app.ready"} <= {e["type"] for e in cluster.events()}, sorted({e["type"] for e in cluster.events()}))


if __name__ == "__main__":
    assert App  # what a check imports from here
    with Cluster("selftest", sys.argv[1], Path(sys.argv[2])) as cluster:
        main(cluster)
    sys.exit(f"{len(bad)} BAD: {bad}" if bad else 0)
