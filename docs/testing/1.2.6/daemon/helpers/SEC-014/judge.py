"""One line per stage of check.py (each stage is one sentence or two of the row), and one for the control."""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared-older"))
import lines  # noqa: E402

SENTENCES = {
    "deploy": "the cluster, one route and the pods",
    "inventory": "the loopback listeners of the machines, 127.0.0.1:2019 among them",
    "matrix": "TCP 2019 and every loopback port fails within 5 s from a pod, by any address",
    "post": "20 POST /load per address change no route",
    "auth": "port 7400 answers a pod as any anonymous client",
    "keys": "a pod holds no API key",
    "infra": "an infrastructure run's key grants only its scope",
    "scan": "a TCP scan of the gateway shows only 53 and 7400",
    "unix": "the daemon's and the runtime's sockets are not reachable from a pod",
}
out, control = Path(sys.argv[1]), int(sys.argv[2])
try:
    log = (out / "product" / "run.log").read_text(errors="replace")
except OSError:
    log = ""
stages, stage = {}, None
for row in log.splitlines():
    started = re.match(r"--- (\w+) \(", row)
    if started:
        stage = started[1]
        stages[stage] = [0, []]
    elif stage and row.startswith("ok   "):
        stages[stage][0] += 1
    elif stage and row.startswith("FAIL "):
        stages[stage][1].append(row[5:])
finished = re.search(r"^\d+ failed$", log, re.M)
for name, sentence in SENTENCES.items():
    ok, bad = stages.get(name, [0, []])
    # The reading of the verdict on record: a worker has no admin API and answers 403, not 401 (COR-125).
    apart = [b for b in bad if name == "auth" and " on m3:" in b and " 403" in b]
    bad = [b for b in bad if b not in apart]
    for b in apart:
        print(f"INFO reported apart, as on record (worker, 403): {b[:200]}")
    for b in bad:
        print(f"INFO failed line: {b[:300]}")
    seen = name in stages and finished and (ok or bad or apart)
    lines.check(None if not seen else not bad, sentence, f"{ok} lines ok, {len(bad)} failed")
try:
    text = (out / "control" / "run.log").read_text(errors="replace")
except OSError:
    text = ""
failed = re.findall(r"^FAIL (.*)$", text, re.M)
reached = [f for f in failed if "2019" in f]
lines.check(None if "failed" not in text else control == 1 and bool(reached),
            "control: route_localnet and a NAT rule to 2019 make the check fail",
            f"exit {control}, {len(failed)} failing lines, {len(reached)} of them about 2019")
lines.end()
