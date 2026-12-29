"""Use the existing systemd and Docker live harness for the ordinary app."""
import os
from pathlib import Path
import sys
import time

root = Path(__file__).resolve().parents[6]
sys.path.insert(0, str(root / "docs/testing/1.2.12/daemon/helpers/shared"))
from harness import Cluster, done, until

work = Path(sys.argv[1]).resolve()
source = root / "docs/testing/1.2.4/daemon/helpers/shared/final/source.sh"

with Cluster(f"vbox024{os.getpid()}", work / "nca", work / "ordinary", 1, 1) as cluster:
    env = dict(os.environ, FIX_PREFIX=cluster.prefix, FIX_SUBNET=cluster.subnet,
               FIX_WORK=str(cluster.work))

    def fixture(*args):
        return done("bash", source, *args, env=env).strip()

    fixture("start")
    try:
        fixture("publish", work / "good")
        fixture("trust", cluster.prefix + "-m1")
        url = fixture("url")
        updates = {"kind": "updates", "spec": {"automatic": False, "source": url}}
        assert cluster.call("POST", "/v3/deploy", {"resources": [updates]})["status"] < 300
        t = time.monotonic()
        result = cluster.ended(cluster.deploy("ordinary", image="1", host="ordinary.test", scale=1))
        assert result["state"] == "ready"
        time.sleep(max(0, 17 - (time.monotonic() - t)))
        fact = cluster.get("/v3/machines")["items"][0]["sandboxes"]
        print("sandbox fact", fact)
        assert fact.startswith(("install xfsprogs", "install e2fsprogs", "enable nested"))
        response = done("curl", "--noproxy", "*", "-fsS", "--max-time", "10",
                        "-H", "Host: ordinary.test", f"http://{cluster.ip('m1')}/")
        print("HTTP 200", response.split(" pod=")[0])
        assert "image=1" in response
        assert cluster.on("m1", "test", "!", "-e", "/var/lib/nca/sandbox-runtime").returncode == 0
        requests = Path(fixture("log")).read_text()
        assert "nca-sandbox-x86_64.tar.zst" not in requests
        print("sandbox archives requested 0, runtime absent")
    finally:
        fixture("remove")
