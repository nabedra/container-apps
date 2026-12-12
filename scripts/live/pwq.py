"""pwq.py FILE POD FROM_MS TO_MS: summarise one pod in a podwatch.py output over a time window (epoch ms).

Prints `n=N ready=R first_unready=MS first_ready=MS` where the two times are relative to FROM_MS ("-1": never).
POD is a pod id, or a prefix of it ending in `:` is not needed: the id must match exactly. `pods=` of the whole app
is summarised with POD `*`: `n=N maxpods=M minpods=m maxready=R`."""
import sys

path, pod, lo, hi = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
n = ready = 0
first_unready = first_ready = -1
maxpods = maxready = 0
minpods = 10**9
for line in open(path):
    parts = line.split()
    if len(parts) < 5 or parts[2] == "error":
        continue
    ts = int(parts[0])
    if ts < lo or ts > hi:
        continue
    if pod == "*":
        pods = int(parts[2].split("=")[1])
        n += 1
        maxpods = max(maxpods, pods)
        minpods = min(minpods, pods)
        maxready = max(maxready, int(parts[3].split("=")[1]))
        continue
    state = None
    for item in parts[4].split(","):
        f = item.rsplit(":", 3)
        if len(f) == 4 and f[0] == pod:
            state = f[3] == "1"
    if state is None:
        continue
    n += 1
    if state:
        ready += 1
        if first_ready < 0:
            first_ready = ts - lo
    elif first_unready < 0:
        first_unready = ts - lo
if pod == "*":
    print("n=%d maxpods=%d minpods=%d maxready=%d" % (n, maxpods, 0 if minpods == 10**9 else minpods, maxready))
else:
    print("n=%d ready=%d first_unready=%d first_ready=%d" % (n, ready, first_unready, first_ready))
