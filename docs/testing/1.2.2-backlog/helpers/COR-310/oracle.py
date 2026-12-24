"""COR-310 oracle, from the record's sentences only: which sets of machines can be removed together.

A state: {"machines": {name: {"controller", "eligible", "cpu", "mem", "labels", "zone"}},
          "pods": [{"m", "cpu", "mem", "requires", "disk_zone"}], "local": {names holding a local persistent volume}}
cpu in millicores, mem in bytes, `cpu`/`mem` of a machine its allocatable.
"""
import itertools


def workers(state):
    return sorted(m for m, v in state["machines"].items() if not v["controller"])


def removable(state, chosen, zones=True, local=True):
    """True when every machine of `chosen` can be removed at once. `zones`/`local` False: that rule is ignored
    (only to show that a fixture is decided by it)."""
    machines = state["machines"]
    if any(machines[m]["controller"] for m in chosen):
        return False
    if local and set(chosen) & set(state["local"]):
        return False
    rest = [m for m, v in machines.items() if m not in chosen and v["eligible"]]
    free = {m: [machines[m]["cpu"], machines[m]["mem"]] for m in rest}
    for p in state["pods"]:
        if p["m"] in free:
            free[p["m"]][0] -= p["cpu"]
            free[p["m"]][1] -= p["mem"]
    homeless = sorted((p for p in state["pods"] if p["m"] in chosen), key=lambda p: (-p["cpu"], -p["mem"]))

    def allowed(p, m):
        v = machines[m]
        if any(v["labels"].get(k) != x for k, x in p["requires"].items()):
            return False
        return not (zones and p["disk_zone"] is not None and v["zone"] != p["disk_zone"])

    def place(i):
        if i == len(homeless):
            return True
        p = homeless[i]
        for m in rest:
            if free[m][0] >= p["cpu"] and free[m][1] >= p["mem"] and allowed(p, m):
                free[m][0] -= p["cpu"]
                free[m][1] -= p["mem"]
                ok = place(i + 1)
                free[m][0] += p["cpu"]
                free[m][1] += p["mem"]
                if ok:
                    return True
        return False

    return place(0)


def removable_subsets(state, **kw):
    """Every non-empty removable subset of the workers (brute force over all subsets)."""
    names = [m for m in workers(state) if state["machines"][m]["eligible"]]
    return [list(s) for k in range(1, len(names) + 1) for s in itertools.combinations(names, k)
            if removable(state, s, **kw)]


def each_alone(state):
    """The machines that are removable when looked at one by one (what the record's negative control reports)."""
    return [m for m in workers(state) if state["machines"][m]["eligible"] and removable(state, [m])]
