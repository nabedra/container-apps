"""sig_status.py FILE CAUSE T0_MS: the status words of the pods of one COR-213 run (DECISIONS 81), from a podwatch.py file
sampled every 0.25 s from before the stop command (epoch ms T0_MS) until after the old containers were gone.

Expected: `stopped` only after `apps.stop` (the pods stay listed as stopped); for every other cause the pods that leave read
`draining` and then are gone from the pod list (for `remove` the pod list itself answers not found once the app is gone, so
the draining word may not be visible). Prints one line; exit status 1 when a word is wrong."""
import sys

path, cause, t0 = sys.argv[1], sys.argv[2], int(sys.argv[3])
samples = []  # (ts, {pod: status}) or (ts, None) for an error answer
for line in open(path):
    parts = line.split()
    if len(parts) < 3:
        continue
    ts = int(parts[0])
    if parts[2] == "error" or len(parts) < 5:
        samples.append((ts, None))
        continue
    pods = {}
    if parts[4] != "-":
        for item in parts[4].split(","):
            f = item.rsplit(":", 3)
            if len(f) == 4:
                pods[f[0]] = f[2]
    samples.append((ts, pods))
# the old pods: the last sample before the command in which every listed pod reads `ready` (a sample stamped just before the
# command can already show the first new pod of the rollout, answered a moment after the command began)
before = [s for s in samples if s[0] < t0 and s[1] and all(w == "ready" for w in s[1].values())]
old = set(before[-1][1]) if before else set()
after = [s for s in samples if s[0] >= t0]
seen = {p: [] for p in old}
for _ts, pods in after:
    if pods is None:
        continue
    for p in old:
        w = pods.get(p)
        if w and (not seen[p] or seen[p][-1] != w):
            seen[p].append(w)
final = after[-1][1] if after else None
gone = {p for p in old if final is None or p not in final}
errors = sum(1 for _t, p in after if p is None)
bad = []
if not old:
    bad.append("no pod listed before the command")
words = {w for ws in seen.values() for w in ws}
if cause == "stop":
    for p in old:
        if not seen[p] or seen[p][-1] != "stopped":
            bad.append(f"{p} ends as {seen[p][-1:] or 'not listed'} (want stopped)")
else:
    if "stopped" in words:
        bad.append("a pod read stopped without apps.stop")
    leavers = gone if cause != "scale" else gone
    if cause != "remove":
        for p in leavers:
            if "draining" not in seen[p]:
                bad.append(f"{p} left the list without reading draining (words seen: {seen[p]})")
        if cause == "scale" and len(gone) != 1:
            bad.append(f"{len(gone)} pods left the list (want 1)")
        if cause in ("update", "restart") and len(gone) != len(old):
            bad.append(f"{len(old) - len(gone)} of the old pods are still listed at the end")
    elif final is not None and any(p in final for p in old):
        bad.append("old pods are still listed after the app was removed")
summary = "; ".join("%s %s" % (p[-12:], "->".join(seen[p]) + (" (gone)" if p in gone else "")) for p in sorted(old))
print(f"status words ({cause}): {len(after)} samples after the command, {errors} not-found answers; old pods: {summary}" + ("; VIOLATIONS: " + " | ".join(bad) if bad else ""))
sys.exit(1 if bad else 0)
