"""The negative control of VSTEP-001: the release build of 1.2.11 gets the same app without the declaration that it
does not know, under the same load. The record says that it fails sentence (1): 3-7% of the visitors with the new
version in the first 60 s.

    python3 control.py NCA_1.2.11 OUT      OUT/control/ is what the evidence keeps
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, say, timed  # noqa: E402

STEP = 60  # seconds of the first step

out = Path(sys.argv[2])
with timed(), Cluster("vstep001control", sys.argv[1], out) as cluster:
    keep = out / "control"
    keep.mkdir()
    app = {"host": "web.test", "scale": 4}
    say(f"version 1: {cluster.ended(cluster.deploy('web', image='1', **app))['state']}")
    before = cluster.containers("web")
    load = cluster.visitors("web.test", get=200, visitors=2000)
    time.sleep(20)  # every visitor has asked, at both ingress machines
    seen = cluster.get("/v3/cluster/status")["revision"]
    deployment = cluster.deploy("web", image="2", **app)
    status = cluster.ended(deployment)
    after = cluster.containers("web", running=False)
    time.sleep(max(0, deployment["at"] + STEP + 15 - time.time()))
    visits = load.stop()

    first = visits.first("2")
    step = visits.between(first.begin, first.begin + STEP)
    last_old = visits.last("1")
    result = {
        "build": (out / "version.txt").read_text().split("\n")[0],
        "deploy_state": status["state"],
        "first_answer_of_2_after_deploy_s": round(first.end - deployment["at"], 2),
        "visitors_with_2_in_the_first_60_s": round(step.share("2"), 4),
        "sentence_1_wants": [0.03, 0.07],
        "last_request_answered_by_1_after_first_of_2_s": round(last_old.begin - first.begin, 2),
        "share_of_requests_with_2_by_second": [
            round(visits.between(first.begin + s, first.begin + s + 1).request_share("2"), 3) for s in range(8)],
        "visitors_who_went_back_to_1": len({v for _, v, _, new in visits.switches() if new == "1"}),
        "requests": len(visits), "failed": len(visits.failed()), "load": load.sum,
        "containers_before": before, "containers_after": after,
        "events": [{k: e[k] for k in ("type", "timestamp", "data")} for e in cluster.events(app="web")],
        "revision_before_deploy": seen,
    }
    result["control_fails_sentence_1"] = not 0.03 <= result["visitors_with_2_in_the_first_60_s"] <= 0.07
    (keep / "result.json").write_text(json.dumps(result, indent=1) + "\n")
    (keep / "by-second.tsv").write_text(visits.table(first.begin, 1, 30) + "\n")
    (keep / "version.txt").write_text((out / "version.txt").read_text())
    visits.between(first.begin - 2, first.begin + 14).save(keep / "load.tsv.gz")
    for key, value in result.items():
        if not isinstance(value, list) or key.startswith("share"):
            say(f"{key}: {value}")
sys.exit(not result["control_fails_sentence_1"])
