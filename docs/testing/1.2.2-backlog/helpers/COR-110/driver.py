#!/usr/bin/env python3
"""COR-110 driver. Runs in the client container (Python 3.11, the SDK under test on PYTHONPATH). It holds the receivers (R1 and R2 of every
case of every seed), makes the events, edits, deletes and recreates the webhooks, releases the held requests, and writes the raw facts.
It judges nothing: check.py does.

    driver.py SUBNET OUTDIR [SEED ...]       env: NCA_API_KEY (never printed), NCA_FIXTURE_IMAGE

State of the controllers (cursor, claims, delivery rows) comes from the state service on the host (state_service.py), read-only.
No key, token or secret value is written: the signing secrets of a seed are random values kept in memory and given to the
receivers only to verify signatures.
"""
import json
import os
import secrets as pysecrets
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plan as P  # noqa: E402
from nabedra_container_apps import App, Cluster, NotFoundError, Secret, Webhook  # noqa: E402
from receiver import Listener, make_ctx  # noqa: E402

SUBNET = sys.argv[1]
OUT = sys.argv[2]
SEEDS = [int(a) for a in sys.argv[3:]] or P.SEEDS
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
CLIENT_IP = f"{SUBNET}.30"
STATE_URL = f"http://{SUBNET}.1:9810"
WAIT = 40.0           # seconds a stream may take to reach its target, the same for the product and the control


def endpoint(machine):
    return f"https://{SUBNET}.1{machine[1:]}:7400"


def api(machine):
    return Cluster(endpoint(machine), api_key=KEY)


class Events:
    """All events of the cluster, read incrementally."""

    def __init__(self, c):
        self.c = c
        self.items = {}
        self.last = 0
        self.lock = threading.Lock()

    def refresh(self):
        with self.lock:
            page = self.c._transport.paginate("/v3/events", query={"cursor": self.last} if self.last else None)
            for e in page:
                self.items[e["id"]] = e
                self.last = max(self.last, e["id"])
            return self.last

    def own(self, prefix):
        with self.lock:
            return sorted((e for e in self.items.values() if (e.get("app_id") or "").startswith(prefix)), key=lambda e: e["id"])

    def type_of(self, eid):
        for _ in range(3):
            with self.lock:
                if eid in self.items:
                    return self.items[eid]["type"]
            self.refresh()
        return None

    def all(self):
        with self.lock:
            return sorted(self.items.values(), key=lambda e: e["id"])


def http_json(url):
    return json.loads(urllib.request.urlopen(url, timeout=30).read())


def agree(raw, name):
    """The 3 controllers hold the same cursor, claim and resource rows of the webhook `name`."""
    sig = [json.dumps({k: sorted((r for r in raw[m].get(k, []) if r.get("webhook", r.get("name")) == name), key=json.dumps)
                       for k in ("cursor", "claim", "resource")}, sort_keys=True) for m in ("m1", "m2", "m4")]
    return len(set(sig)) == 1


class Seed:
    def __init__(self, seed, ctx, events):
        self.n = seed
        self.pl = P.plan(seed)
        self.pre = P.prefix(seed)
        self.ev = events
        self.c = {m: api(m) for m in P.CONTROLLERS}
        self.steps = []
        self.val = {"A": pysecrets.token_hex(16), "B": pysecrets.token_hex(16)}
        self.listeners = {}
        self.created = set()
        for case in P.CASES:
            for route in (1, 2):
                self.listeners[(case, route)] = Listener(f"{P.wid(seed, case)}:R{route}", P.port(seed, case, route), ctx,
                                                         {k: v.encode() for k, v in self.val.items()})
        self.result = {"seed": seed, "plan": self.pl, "steps": self.steps}

    # ---- plumbing
    def step(self, step_name, /, **data):
        self.steps.append({"t_ns": time.time_ns(), "step": step_name, **data})

    def L(self, case, route):
        return self.listeners[(case, route)]

    def url(self, case, route):
        return f"https://{CLIENT_IP}:{P.port(self.n, case, route)}/{P.wid(self.n, case)}"

    def sname(self, label):
        return f"{self.pre}k{label.lower()}"

    def wait(self, what, pred, timeout=WAIT, step=0.25):
        t0 = time.time()
        while time.time() - t0 < timeout:
            v = pred()
            if v:
                return v
            time.sleep(step)
        self.step("timeout", what=what, seconds=timeout)
        return None

    def read_state(self, name=None):
        """The webhook tables of the 3 controllers; with `name`, a read in which they differ on that webhook is repeated (3 times, 0.3 s apart)."""
        t0 = time.time_ns()
        for i in range(3 if name else 1):
            raw = http_json(f"{STATE_URL}/state?prefix={self.pre}")
            ok = all("error" not in raw[m] for m in raw) and (agree(raw, name) if name else True)
            if ok:
                break
            time.sleep(0.3)
        return {"t_ns": t0, "t_end_ns": time.time_ns(), "agree": ok, "tries": i + 1, "raw": raw}

    @staticmethod
    def cursors(st, name):
        out = {}
        for m, d in st["raw"].items():
            rows = [r["seq"] for r in d.get("cursor", []) if r["webhook"] == name]
            out[m] = rows[0] if rows else None
        return out

    def cursor_value(self, st, name):
        v = set(self.cursors(st, name).values())
        return v.pop() if len(v) == 1 else None

    @staticmethod
    def claims(st, name):
        return {m: [r for r in d.get("claim", []) if r["webhook"] == name] for m, d in st["raw"].items()}

    def received_ids(self, listener):
        return {r["body"]["id"] for r in listener.snapshot() if r["t_in"] and r["body"]}

    def deploy(self, ctl, case, route, events, label):
        name = P.wid(self.n, case)
        t0 = time.time_ns()
        r = self.c[ctl].deploy(Webhook(name, url=self.url(case, route), events=events, secret=Secret(self.sname(label))))
        t1 = time.time_ns()
        self.created.add(name)
        g = self.raw_get(self.c[ctl], name)
        d = {"ctl": ctl, "name": name, "url": self.url(case, route), "events": events, "secret_label": label,
             "t_send_ns": t0, "t_commit_ns": t1, "action": r.action, "revision": r.revision, "version": g["version"] if g else None}
        return d

    def remove(self, ctl, case):
        name = P.wid(self.n, case)
        t0 = time.time_ns()
        self.c[ctl].webhooks.remove(name)
        return {"ctl": ctl, "name": name, "t_send_ns": t0, "t_commit_ns": time.time_ns()}

    def raw_get(self, c, name):
        try:
            return c._transport.request("GET", f"/v3/webhooks/{name}")
        except NotFoundError:
            return None

    def observe(self, case):
        name = P.wid(self.n, case)
        out = {}
        for m, c in self.c.items():
            ids = [w.id for w in c.webhooks.list() if w.id.startswith(self.pre)]
            out[m] = {"t_ns": time.time_ns(), "listed": name in ids, "listed_ids": ids, "get": self.raw_get(c, name)}
        return out

    def deliveries(self, case):
        name = P.wid(self.n, case)
        try:
            return self.c["m1"]._transport.paginate(f"/v3/webhooks/{name}/deliveries")
        except NotFoundError:
            return None

    def cycle(self, k, tag):
        app = f"{self.pre}{tag}{k}"
        c = self.c[self.pl["ctrl"]["produce"]]
        spec = dict(image=IMAGE, port=None, command=["sh", "-c", "sleep 3600"], scale=0)
        c.deploy(App(app, **spec))
        c.deploy(App(app, env={"V": "2"}, **spec))
        c.apps.remove(app)
        self.step("cycle", tag=tag, k=k, app=app)

    def own_ids(self, types, above=0):
        self.ev.refresh()
        return [e["id"] for e in self.ev.own(self.pre) if e["type"] in types and e["id"] > above]

    # ---- the cases
    def phase_a(self):
        pl = self.pl
        name = P.wid(self.n, "a")
        h_lo = self.ev.refresh()
        d = self.deploy(pl["ctrl"]["deploy"], "a", 1, pl["fa"], "A")
        h_hi = self.ev.refresh()
        self.step("a.deployed", h_lo=h_lo, h_hi=h_hi, **d)
        self.cycle(1, "a")
        self.cycle(2, "a")
        target = max(self.own_ids(pl["fa"], h_hi))
        l1 = self.L("a", 1)
        self.wait("a.received", lambda: target in self.received_ids(l1))
        time.sleep(0.5)
        self.step("a.target", target=target, got=target in self.received_ids(l1))
        self.result["a"] = {"h_lo": h_lo, "h_hi": h_hi, "target": target, "deliveries": self.deliveries("a"), "get": self.raw_get(self.c["m1"], name),
                            "state": self.read_state(name)}

    def phase_x(self):
        name = P.wid(self.n, "a")
        c = self.c[self.pl["ctrl"]["observe"]]
        before = self.raw_get(c, name)
        out = {"before": before}
        try:
            Webhook(f"{self.pre}x", url=self.url("a", 1), events=[], secret=Secret(self.sname("A")))
            out["sdk"] = "accepted"
        except Exception as e:  # noqa: BLE001
            out["sdk"] = f"{type(e).__name__}: {str(e)[:160]}"

        def raw(spec):
            try:
                c._transport.request("POST", "/v3/deploy", {"resources": [{"kind": "webhook", "spec": spec}]})
                return "accepted"
            except Exception as e:  # noqa: BLE001
                return {"type": type(e).__name__, "status": getattr(e, "status", None), "code": getattr(e, "code", None),
                        "path": getattr(e, "path", None), "message": str(getattr(e, "message", e))[:200]}
        out["raw_new"] = raw({"id": f"{self.pre}x", "url": self.url("a", 1), "events": [], "secret": {"secret": self.sname("A")}})
        out["raw_edit"] = raw({"id": name, "url": self.url("a", 1), "events": [], "secret": {"secret": self.sname("A")}})
        out["listed_new"] = f"{self.pre}x" in [w.id for w in c.webhooks.list()]
        out["after"] = self.raw_get(c, name)
        self.step("x", **out)
        self.result["x"] = out

    def stuck_cursor(self, name, l1, since_ns):
        """c_stuck: R1 has answered 500 since `since_ns` and the stored cursor is the same single value in two reads 0.7 s apart."""
        def pred():
            if not any(r["status"] == 500 and r["t_in"] > since_ns for r in l1.snapshot() if r["t_in"]):
                return None
            s1 = self.read_state(name)
            time.sleep(0.7)
            s2 = self.read_state(name)
            v1, v2 = self.cursor_value(s1, name), self.cursor_value(s2, name)
            return {"cursor": v1, "s1": s1, "s2": s2} if v1 is not None and v1 == v2 and s1["agree"] and s2["agree"] else None
        return self.wait("b.stuck", pred, timeout=30, step=0.3)

    def phase_b(self):
        pl = self.pl
        name = P.wid(self.n, "b")
        l1, l2 = self.L("b", 1), self.L("b", 2)
        h_lo = self.ev.refresh()
        d = self.deploy(pl["ctrl"]["deploy"], "b", 1, pl["fb1"], "A")
        h_hi = self.ev.refresh()
        self.step("b.deployed", h_lo=h_lo, h_hi=h_hi, **d)
        self.cycle(1, "b")
        t1 = max(self.own_ids(pl["fb1"], h_hi))
        self.wait("b.first batch delivered", lambda: t1 in self.received_ids(l1) and (self.cursor_value(self.read_state(name), name) or 0) >= t1)
        l1.mode = "fail"
        t_fail = time.time_ns()
        self.step("b.fail-mode", t1=t1)
        self.cycle(2, "b")
        self.cycle(3, "b")
        s = self.stuck_cursor(name, l1, t_fail)
        if not s:
            self.result["b"] = {"stuck": None}
            return
        c_stuck = s["cursor"]
        delivs_before = self.deliveries("b")
        self.step("b.stuck", c_stuck=c_stuck)
        l2.close_gate()
        e = self.deploy(pl["ctrl"]["edit"], "b", 2, pl["fb2"], "B")
        st_after = self.read_state(name)
        l2.open_gate()
        self.step("b.edited", **e)
        obs = self.observe("b")
        target = None
        own = self.own_ids(pl["fb2"], c_stuck)
        if own:
            target = max(own)
            self.wait("b.r2 received", lambda: target in self.received_ids(l2))
        time.sleep(1.0)
        self.result["b"] = {"h_lo": h_lo, "h_hi": h_hi, "c_stuck": c_stuck, "stuck_state": {"s1": s["s1"], "s2": s["s2"]},
                            "deliveries_before_edit": delivs_before, "edit": e, "state_after_edit": st_after, "observe_after_edit": obs,
                            "target": target, "deliveries_end": self.deliveries("b"), "state_end": self.read_state(name)}

    def phase_u(self):
        pl = self.pl
        name = P.wid(self.n, "u")
        l1, l2 = self.L("u", 1), self.L("u", 2)
        answer = pl["u_mode"] == "answer"
        if answer:
            l1.arm_hold()
        else:
            l1.close_gate()
        h_lo = self.ev.refresh()
        d = self.deploy(pl["ctrl"]["deploy"], "u", 1, pl["fu1"], "A")
        h_hi = self.ev.refresh()
        self.step("u.deployed", h_lo=h_lo, h_hi=h_hi, mode=pl["u_mode"], **d)
        self.cycle(1, "u")
        held = self.wait("u.held", lambda: (l1.arrived if answer else l1.parked).is_set(), timeout=30)
        if not held:
            l1.release_hold() if answer else l1.open_gate()
            self.result["u"] = {"held": False}
            return
        t_held = time.time_ns()
        st1 = self.read_state(name)
        cl = {m: v for m, v in self.claims(st1, name).items()}
        e_id = next((r["event"] for v in cl.values() for r in v), None)
        c0 = self.cursor_value(st1, name)
        e_type = self.ev.type_of(e_id) if e_id is not None else None
        if e_type is None:
            l1.release_hold() if answer else l1.open_gate()
            self.result["u"] = {"held": True, "claim_missing": True, "state1": st1}
            return
        fu2 = P.fu2(self.n, e_type)
        self.step("u.held", e_id=e_id, e_type=e_type, c0=c0, fu2=fu2)
        l2.close_gate()
        ed = self.deploy(pl["ctrl"]["edit"], "u", 2, fu2, "B")
        st2 = self.read_state(name)
        t_release = time.time_ns()
        if answer:
            l1.release_hold()
        else:
            l1.open_gate()
        self.step("u.released", t_ns=t_release)
        time.sleep(1.5)
        v2 = next((r["version"] for r in st2["raw"]["m1"]["resource"] if r["name"] == name), None)
        st3 = self.read_state(name)
        t_poll = time.time()
        while time.time() - t_poll < 20 and not all(any(r["revision"] == v2 for r in st3["raw"][m]["claim"] if r["webhook"] == name) for m in P.CONTROLLERS):
            time.sleep(0.3)
            st3 = self.read_state(name)
        t_renewed = st3["t_end_ns"] if all(any(r["revision"] == v2 for r in st3["raw"][m]["claim"] if r["webhook"] == name) for m in P.CONTROLLERS) else None
        self.step("u.reauthorized", t_renewed_ns=t_renewed, ms_after_release=(t_renewed - t_release) // 1_000_000 if t_renewed else None)
        obs = self.observe("u")
        l2.open_gate()
        targets = {e_id} if e_type in fu2 else set()
        own = self.own_ids(fu2, c0)
        if own:
            targets.add(max(own))
        for t in sorted(targets):
            self.wait(f"u.r2 received {t}", lambda t=t: t in self.received_ids(l2))
        time.sleep(1.0)
        self.result["u"] = {"held": True, "mode": pl["u_mode"], "h_lo": h_lo, "h_hi": h_hi, "e_id": e_id, "e_type": e_type, "c0": c0, "fu2": fu2,
                            "t_held_ns": t_held, "t_release_ns": t_release, "state_held": st1, "edit": ed, "state_after_edit": st2,
                            "state_after_release": st3, "observe_after_release": obs, "targets": sorted(targets),
                            "deliveries_end": self.deliveries("u"), "state_end": self.read_state(name)}

    def phase_d(self):
        pl = self.pl
        name = P.wid(self.n, "d")
        l1, l2 = self.L("d", 1), self.L("d", 2)
        answer = pl["d_mode"] == "answer"
        if answer:
            l1.arm_hold()
        else:
            l1.close_gate()
        d = self.deploy(pl["ctrl"]["deploy"], "d", 1, pl["fd1"], "A")
        self.step("d.deployed", mode=pl["d_mode"], **d)
        self.cycle(1, "d")
        held = self.wait("d.held", lambda: (l1.arrived if answer else l1.parked).is_set(), timeout=30)
        if not held:
            l1.release_hold() if answer else l1.open_gate()
            self.result["d"] = {"held": False}
            return
        t_held = time.time_ns()
        st1 = self.read_state(name)
        e_id = next((r["event"] for v in self.claims(st1, name).values() for r in v), None)
        v1 = self.raw_get(self.c["m1"], name)
        rm = self.remove(pl["ctrl"]["remove"], "d")
        obs_rm = self.observe("d")
        deliv_after_rm = self.deliveries("d")
        st2 = self.read_state(name)
        l2.close_gate()
        rc = self.deploy(pl["ctrl"]["recreate"], "d", 2, pl["fd2"], "B")
        st3 = self.read_state(name)
        t_release = time.time_ns()
        if answer:
            l1.release_hold()
        else:
            l1.open_gate()
        self.step("d.released", t_ns=t_release, e_id=e_id)
        time.sleep(1.5)
        st4 = self.read_state(name)
        obs_rc = self.observe("d")
        h_new = self.cursor_value(st3, name)
        self.cycle(2, "d")
        l2.open_gate()
        own = self.own_ids(pl["fd2"], h_new or 0)
        target = max(own) if own else None
        if target:
            self.wait("d.r2 received", lambda: target in self.received_ids(l2))
        time.sleep(1.0)
        self.result["d"] = {"held": True, "mode": pl["d_mode"], "e_id": e_id, "version_before": v1.get("version") if v1 else None,
                            "t_held_ns": t_held, "t_release_ns": t_release, "state_held": st1, "remove": rm,
                            "observe_after_remove": obs_rm, "deliveries_after_remove": deliv_after_rm, "state_after_remove": st2,
                            "recreate": rc, "state_after_recreate": st3, "h_new": h_new, "state_after_release": st4,
                            "observe_after_release": obs_rc, "target": target, "deliveries_end": self.deliveries("d"),
                            "state_end": self.read_state(name)}

    def phase_z(self):
        out = {"late": {case: {"t_ns": time.time_ns(), "deliveries": self.deliveries(case)} for case in P.CASES}}
        out["late_state"] = self.read_state()
        for case in P.CASES:
            rm = self.remove(self.pl["ctrl"]["remove"], case)
            out[case] = {"remove": rm, "observe": self.observe(case)}
        time.sleep(1.0)
        out["state"] = self.read_state()
        self.result["z"] = out

    def run(self):
        for phase in (self.phase_a, self.phase_x, self.phase_b, self.phase_u, self.phase_d, self.phase_z):
            try:
                phase()
            except Exception as e:  # noqa: BLE001
                self.step("exception", phase=phase.__name__, error=f"{type(e).__name__}: {str(e)[:300]}")
        self.result["listeners"] = {f"{case}{route}": self.L(case, route).snapshot() for case in P.CASES for route in (1, 2)}
        for case in P.CASES:
            for route in (1, 2):
                self.L(case, route).close()
        for c in self.c.values():
            c.close()


def main():
    os.makedirs(OUT, exist_ok=True)
    ctx = make_ctx("/tmp/pki/srv.crt", "/tmp/pki/srv.key")
    admin = api("m1")
    leader_start = admin.status().leader_id
    events = Events(admin)
    flight = {"now": 0, "peak": 0, "log": []}
    lock = threading.Lock()
    seeds = {}

    def one(seed):
        sd = Seed(seed, ctx, events)
        seeds[seed] = sd
        for label in ("A", "B"):
            sd.c["m1"].secrets.set(sd.sname(label), sd.val[label])
        with lock:
            flight["now"] += 1
            flight["peak"] = max(flight["peak"], flight["now"])
            sd.result["start_ns"] = time.time_ns()
            flight["log"].append({"seed": seed, "start_ns": sd.result["start_ns"], "in_flight": flight["now"]})
        time.sleep(sd.pl["start"])
        sd.run()
        with lock:
            flight["now"] -= 1
            sd.result["end_ns"] = time.time_ns()
            flight["log"].append({"seed": seed, "end_ns": sd.result["end_ns"], "in_flight": flight["now"]})
        with open(os.path.join(OUT, f"seed-{seed:02d}.json"), "w", encoding="utf-8") as f:
            json.dump(sd.result, f)
        print(f"seed {seed} done", flush=True)

    t0 = time.time_ns()
    with ThreadPoolExecutor(P.IN_FLIGHT) as ex:
        list(ex.map(one, SEEDS))
    time.sleep(4)
    final = http_json(f"{STATE_URL}/state?prefix=c110-")
    events.refresh()
    with open(os.path.join(OUT, "final.json"), "w", encoding="utf-8") as f:
        json.dump({"leader_start": leader_start, "leader_end": admin.status().leader_id, "t0_ns": t0, "t_end_ns": time.time_ns(),
                   "flight": flight, "events": events.all(), "final_state": final}, f)
    print("all seeds done", flush=True)


main()
