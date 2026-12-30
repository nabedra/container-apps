"""One guest on the worker runs one command. Called by smoke.sh inside the fixture of VBOX-005."""
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "VBOX-005"))
from check import worker
from fixture import controller
from nabedra_container_apps import Cluster

with controller() as key, Cluster("10.90.23.1:7400", api_key=key, timeout="120s") as admin, worker():
    began = time.monotonic()
    with admin.sandboxes.create("smoke", cpu=1, memory="1Gi", disk="2Gi") as box:
        result = box.run("id -un; uname -r; cat /proc/sys/kernel/random/boot_id")
        print("guest on", box.machine, "answered in", round(time.monotonic() - began, 2), "s, exit", result.exit_code)
        print(result.stdout.strip())
        assert result.exit_code == 0 and box.machine == "0000000000000002"
        assert result.stdout.split()[1] != Path("/proc/sys/kernel/osrelease").read_text().strip()
print("SMOKE PASS")
