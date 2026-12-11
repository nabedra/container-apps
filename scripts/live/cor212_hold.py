"""cor212_hold.py WATCH POD LO_MS HI_MS: summarise one pod of a bt_watch.py file over a window (BOOTTIME ms).

Prints `n=N ready2=K notready=J minready=A maxready=B first_unready=MS first_ready=MS` where N is the number of readings in
the window, K the readings with the app's ready count equal to 2, J the readings in which the pod is listed with ready false,
and the two times are relative to LO_MS ("-1": never)."""
import sys

path, pod, lo, hi = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
n = ready2 = notready = 0
minr, maxr = 10**9, -1
fu = fr = -1
for line in open(path):
    p = line.split()
    if len(p) < 6 or p[1] == "error":
        continue
    ts = int(p[0])
    if ts < lo or ts > hi:
        continue
    r = int(p[3].split("=")[1])
    n += 1
    minr, maxr = min(minr, r), max(maxr, r)
    if r == 2:
        ready2 += 1
    state = None
    for item in p[5].split(","):
        f = item.split("|")
        if len(f) >= 4 and f[0] == pod:
            state = f[3] == "1"
    if state is False:
        notready += 1
        if fu < 0:
            fu = ts - lo
    elif state is True and fr < 0:
        fr = ts - lo
print("n=%d ready2=%d notready=%d minready=%d maxready=%d first_unready=%d first_ready=%d" % (n, ready2, notready, 0 if minr == 10**9 else minr, maxr, fu, fr))
