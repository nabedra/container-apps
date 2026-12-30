"""VROLL-002 again: the driver of 1.2.6, with the packets around each of the six bad versions beside it.

  wire.jsonl   every request that the ingress machines sent to a bad version (wire.py)
  data.jsonl   also "said": between which two times the deploy began to read as failed

    python3 driver.py OUT STEP...      as the driver of 1.2.6
"""
import json
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "1.2.6-rollouts/daemon/helpers/VROLL-002"))
sys.path.append(str(HERE))
import driver as old  # noqa: E402
import wire  # noqa: E402

# The capture goes on so long after the verdict. A request is over 3 s after it was sent at the latest, and tcpdump can
# keep the last second of packets to itself when it is stopped: with 3.5 s one machine's packets ended after 2.6 s.
AFTER = 6.0


class Cluster(old.Cluster):
    def __init__(self, controllers):
        super().__init__(controllers)
        self.wire = wire.Capture({m: f"{old.PREFIX}-m{m}" for m in old.IP}, old.OUT)

    def case(self, letter):
        deploy, watchers = self.api.deploy, []

        def watched(app, version, mode, retry=True):
            if version != letter:
                return deploy(app, version, mode, retry)
            self.wire.start(f"wire-{letter}")
            sent, ident = deploy(app, version, mode, retry)
            watchers.append(threading.Thread(target=self.watch, args=(letter, ident)))
            watchers[0].start()
            return sent, ident

        self.api.deploy = watched
        try:
            super().case(letter)
        finally:
            self.api.deploy = deploy
            for watcher in watchers:
                watcher.join()

    def watch(self, letter, ident):
        not_before, end = time.time(), time.time() + 60
        while time.time() < end:
            asked = time.time()
            if self.api.deployment(ident)["state"] in ("failed", "ready"):
                break
            not_before = asked
            time.sleep(0.05)
        said = {"letter": letter, "not_before": not_before, "not_after": time.time()}
        time.sleep(AFTER)
        found = self.wire.stop()
        with open(old.OUT / "wire.jsonl", "a") as file:
            file.writelines(json.dumps({"case": letter, **row}) + "\n" for row in wire.requests(found, letter))
        old.note("said", **said, pods={ip: sorted(names) for ip, names in wire.versions(found).items()},
                 packets={m: len(all_of) for m, (all_of, _) in found.items()})


old.Cluster = Cluster
if __name__ == "__main__":
    old.main()
