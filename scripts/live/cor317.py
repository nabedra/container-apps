"""cor317.py: the admin API side of blockers3.sh COR317 (COR-317 live). Never prints the key.

  cor317.py head ENDPOINT HDR                        the id of the newest committed event (0 when none)
  cor317.py count ENDPOINT HDR CURSOR TYPE           the number of committed events of TYPE after CURSOR
  cor317.py first ENDPOINT HDR CURSOR TYPE           the id and timestamp (ms) of the first event of TYPE after CURSOR
  cor317.py answer ENDPOINT HDR CURSOR OUT STOP      the volume handler of this test: answers every volume.* event
                                                     after CURSOR (create/attach -> :ready with a made-up external
                                                     id and no device, detach -> :detached, delete -> :deleted)
                                                     until the file STOP exists; one line per answer in OUT
  cor317.py progress ENDPOINT HDR BASE END           "done" once every expected run of an event in (BASE, END] ended
  cor317.py cpod ENDPOINT HDR BASE                   the pod name ("H-...") of infra's capacity.needed handler
  cor317.py check ENDPOINT HDR BASE END JOINED QUIET_END_MS DIR NMACH
                                                     reads the events in (BASE, END], the deliveries of infra,
                                                     infra2 and infra3 and each run's log, and compares them with
                                                     the webhook receiver's log, the watch log and the container
                                                     start/exit logs of the machines (files in DIR); prints "key value"
                                                     lines and writes DIR/runs.tsv (one line per run)

HDR is a file holding one "Authorization: Bearer ..." line. Any failure is a traceback on stderr and exit 1.
"""

import json
import os
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

APPS = ("infra", "infra2", "infra3")
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


class Api:
    def __init__(self, endpoint, hdr):
        self.endpoint = endpoint.rstrip("/")
        with open(hdr) as f:
            name, _, value = f.readline().strip().partition(": ")
        self.headers = {name: value}

    def call(self, method, path, body=None, raw=False, tries=5):
        data = None if body is None else json.dumps(body).encode()
        headers = dict(self.headers)
        if data is not None:
            headers["Content-Type"] = "application/json"
        last = None
        for i in range(tries):
            req = urllib.request.Request(self.endpoint + path, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, context=CTX, timeout=30) as r:
                    text = r.read().decode()
                return text if raw else json.loads(text)
            except urllib.error.HTTPError as e:
                if e.code < 500 and e.code != 429:
                    raise RuntimeError("%s %s: HTTP %d %s" % (method, path, e.code, e.read()[:300])) from None
                last = "HTTP %d" % e.code
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last = repr(e)
            time.sleep(1 + i)
        raise RuntimeError("%s %s failed %d times: %s" % (method, path, tries, last))

    def pages(self, path, params):
        out, token = [], None
        while True:
            q = dict(params)
            if token:
                q["page_token"] = token
            d = self.call("GET", path + "?" + urllib.parse.urlencode(q))
            out.extend(d.get("items", []))
            token = d.get("next_page_token")
            if not token:
                return out

    def events(self, cursor, types=None):
        q = {"cursor": cursor, "limit": 1000}
        if types:
            q["types"] = types
        return self.pages("/v2/events", q)


def cmd_head(api):
    evs = api.events(0)
    print(evs[-1]["id"] if evs else 0)


def cmd_count(api, cursor, ty):
    print(len(api.events(int(cursor), ty)))


def cmd_first(api, cursor, ty):
    evs = api.events(int(cursor), ty)
    if evs:
        print(evs[0]["id"], evs[0]["timestamp"])


def cmd_answer(api, cursor, out, stop):
    cursor = int(cursor)
    deadline = time.time() + 4 * 3600
    with open(out, "a", buffering=1) as f:
        while not os.path.exists(stop) and time.time() < deadline:
            try:
                evs = api.events(cursor, "volume.*")
            except Exception as e:  # noqa: BLE001 - logged and retried; the step checks the answer counts
                f.write("ERROR list %r\n" % (e,))
                time.sleep(2)
                continue
            for e in evs:
                cursor = max(cursor, e["id"])
                op = e["type"].split(".", 1)[1]
                vid = e["data"].get("volume_id")
                body, action = {}, {"create": "ready", "attach": "ready", "detach": "detached",
                                    "delete": "deleted", "resize": "resized"}.get(op)
                if op in ("create", "attach"):
                    body = {"external_id": "vol-c7-" + vid[2:], "nfs": None, "device": None}
                if not action or not vid:
                    f.write("%d %s %s skipped\n" % (e["id"], e["type"], vid))
                    continue
                try:
                    r = api.call("POST", "/v2/volumes/%s:%s" % (vid, action), body)
                    f.write("%d %s %s applied=%s\n" % (e["id"], e["type"], vid, r.get("applied")))
                except Exception as x:  # noqa: BLE001 - logged; the step counts the applied answers
                    f.write("ERROR %d %s %s %r\n" % (e["id"], e["type"], vid, x))
            time.sleep(1)


def expect(ty):
    """Which handler of each app should run once for an event of this type (absent: none)."""
    if ty == "volume.create":
        return {"infra": "A", "infra2": "D", "infra3": "E"}
    if ty.startswith("volume."):
        return {"infra": "B", "infra2": "D"}
    if ty == "capacity.needed":
        return {"infra": "C"}
    return {}


def wrong_events(events, runs):
    """The events whose runs differ from expect(): per event and app exactly one run, of the expected
    handler (its log tag), after one attempt; no run for an event without a matching handler.
    Returns {event id: reason} (id 0 collects runs of events outside the list)."""
    by = defaultdict(list)
    for r in runs:
        by[(r["event_id"], r["app"])].append(r)
    ids = {e["id"] for e in events}
    bad = {}
    for e in events:
        exp = expect(e["type"])
        for app in APPS:
            rs = by.get((e["id"], app), [])
            want = exp.get(app)
            if want is None:
                if rs:
                    bad[e["id"]] = "%s ran %s" % (app, ",".join(str(r["tag"]) for r in rs))
            elif len(rs) != 1 or rs[0]["tag"] != want or rs[0]["attempts"] != 1:
                bad[e["id"]] = "%s: want one run of %s, got %s" % (
                    app, want, ",".join("%s/%s" % (r["tag"], r["attempts"]) for r in rs) or "none")
    stray = [r for r in runs if r["event_id"] not in ids]
    if stray:
        bad[0] = "%d runs of events outside the list" % len(stray)
    return bad


def deliveries(api, app, base, end=None):
    return [d for d in api.pages("/v2/apps/%s/deliveries" % app, {"limit": 1000})
            if isinstance(d.get("event_id"), int) and d["event_id"] > base and (end is None or d["event_id"] <= end)]


def cmd_progress(api, base, end):
    base, end = int(base), int(end)
    events = [e for e in api.events(base) if e["id"] <= end]
    want = Counter(app for e in events for app in expect(e["type"]))
    parts, done = [], True
    for app in APPS:
        fin = sum(1 for d in deliveries(api, app, base, end) if d.get("state") != "pending")
        parts.append("%s=%d/%d" % (app, fin, want[app]))
        done = done and fin >= want[app]
    print("done" if done and events else "wait", " ".join(parts))


def cmd_cpod(api, base):
    """The pod name of infra's capacity.needed handler ("H-..."), from the first delivery of such an event."""
    base = int(base)
    cap = {e["id"] for e in api.events(base, "capacity.needed")}
    for d in deliveries(api, "infra", base):
        pid = d.get("pod_id") or ""
        if d["event_id"] in cap and pid.startswith("infra:") and ".hr-" in pid:
            print(pid.split(":", 1)[1].split(".hr-", 1)[0])
            return


def read_jsonl(path):
    out = []
    if os.path.exists(path):
        with open(path, errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
    return out


def cmd_check(api, base, end, joined, quiet_end, d, nmach):
    base, end, joined, quiet_end, nmach = int(base), int(end), int(joined), int(quiet_end), int(nmach)
    res = {}
    events = [e for e in api.events(base) if e["id"] <= end]
    byid = {e["id"]: e for e in events}
    tc = Counter(e["type"] for e in events)
    for k, t in (("create", "volume.create"), ("attach", "volume.attach"), ("detach", "volume.detach"),
                 ("delete", "volume.delete"), ("capacity", "capacity.needed"), ("joined", "machine.joined")):
        res["n_" + k] = tc.get(t, 0)
    res["n_volume"] = sum(n for t, n in tc.items() if t.startswith("volume."))
    res["n_events"] = len(events)
    # machines: "name id role ip" per line
    mach = {}
    with open(os.path.join(d, "machines.txt")) as f:
        for line in f:
            p = line.split()
            if len(p) == 4:
                mach[p[1]] = (p[0], p[2], p[3])
    if len(mach) != nmach or sum(role == "controller" for _, role, _ in mach.values()) != 3:
        raise ValueError(f"expected {nmach} distinct machines with 3 controllers")
    ip_name = {v[2]: v[0] for v in mach.values()}
    role_of = {v[0]: v[1] for v in mach.values()}
    # Track distinct Docker starts, including multiple starts of one container on one machine.
    started = defaultdict(list)
    exited = defaultdict(list)
    for name in role_of:
        p = os.path.join(d, "ctn-%s.log" % name)
        with open(p, errors="replace") as f:
            for line in f:
                x = line.split()
                if len(x) != 5 or not x[1].isdigit() or x[0] not in ("start", "die"):
                    raise ValueError(f"invalid Docker event received on {name}")
                action, stamp, container, alloc, exit_code = x
                if alloc.split("/", 1)[0] not in APPS:
                    continue
                if action == "start":
                    started[alloc.replace("/", ":")].append((name, container, int(stamp)))
                else:
                    exited[(name, container)].append((int(stamp), exit_code))
    starts = [s for rows in started.values() for s in rows]
    res["ctn_starts"] = len(starts)
    # runs
    runs = []
    for app in APPS:
        for dl in deliveries(api, app, base, end):
            eid = dl["event_id"]
            r = {"app": app, "event_id": eid, "state": dl.get("state"), "attempts": dl.get("attempts"),
                 "pod_id": dl.get("pod_id"), "tag": None, "endpoint": None, "event": None, "sdk": None,
                 "url_self": 0, "url_other": 0, "exit_code": None}
            if r["pod_id"]:
                text = api.call("GET", "/v2/apps/%s/logs?%s" % (app, urllib.parse.urlencode({"pod_id": r["pod_id"]})),
                                raw=True)
                for line in text.splitlines():
                    if not line.strip():
                        continue
                    msg = json.loads(line).get("message", "")
                    if msg.startswith("HANDLER-") and r["tag"] is None and len(msg) > 9 and msg[9] == " ":
                        r["tag"] = msg[8]
                        r["raw"] = msg
                        p = msg.split(" ", 2)
                        if len(p) == 3:
                            r["endpoint"] = p[1]
                            r["event"] = json.loads(p[2])
                    if msg.startswith("SDK-E "):
                        r["sdk"] = json.loads(msg.removeprefix("SDK-E "))
                    if "url:" in msg:
                        if "127.0.0.1" in msg.split("url:")[0]:
                            r["url_self"] += 1
                        else:
                            r["url_other"] += 1
            runs.append(r)
    res["runs"] = len(runs)
    tags = Counter(r["tag"] for r in runs)
    for t in "ABCDE":
        res["runs_" + t] = tags.get(t, 0)
    res["runs_untagged"] = tags.get(None, 0)
    # (2) per event id
    bad = wrong_events(events, runs)
    for k, t in (("create", "volume.create"), ("attach", "volume.attach"), ("detach", "volume.detach"),
                 ("capacity", "capacity.needed")):
        res["wrong_" + k] = sum(1 for i in bad if i and byid[i]["type"] == t)
    res["wrong_total"] = len(bad)
    res["wrong_ids"] = ",".join("%d:%s" % (i, bad[i].replace(" ", "_")) for i in sorted(bad))[:600] or "-"
    # D once per volume event, E once per volume.create
    res["vol_events_with_one_D"] = sum(
        1 for e in events if e["type"].startswith("volume.")
        and [r["tag"] for r in runs if r["event_id"] == e["id"] and r["app"] == "infra2"] == ["D"])
    # (3) machine.joined
    res["joined_runs"] = sum(1 for r in runs if r["event_id"] == joined)
    jts = byid[joined]["timestamp"] if joined in byid else None
    if jts is None:
        res["joined_ctns"] = ""
        res["joined_window_ms"] = ""
    else:
        res["joined_ctns"] = sum(1 for _, _, ts in starts if jts * 1000000 <= ts <= quiet_end * 1000000)
        res["joined_window_ms"] = quiet_end - jts
    res["joined_type"] = byid.get(joined, {}).get("type", "none")
    # (4) NCA_EVENT == webhook body == watch event
    hooks = defaultdict(list)
    for h in read_jsonl(os.path.join(d, "hooks.jsonl")):
        hooks[str(h.get("event_id"))].append(json.loads(h["body"]))
    watch = defaultdict(list)
    werr = 0
    for w in read_jsonl(os.path.join(d, "watch.jsonl")):
        if "error" in w:
            werr += 1
        else:
            watch[w["id"]].append(w)
    res["watch_errors"] = werr
    res["watch_events"] = len(watch)
    res["hook_requests"] = sum(len(v) for v in hooks.values())
    comparisons = defaultdict(list)
    for e in events:
        wanted = expect(e["type"])
        if not wanted:
            continue
        event_id = e["id"]
        rs = [r for r in runs if r["event_id"] == event_id]
        hb = hooks.get(str(event_id), [])
        we = watch.get(event_id, [])
        equal = bool(hb and we) and len(rs) == len(wanted) and all(
            body == e for body in [*hb, *we, *(r["event"] for r in rs)]
        )
        for r in rs:
            r["body_equal"] = equal
        comparisons[e["type"]].append(equal)
    for k, t in (("create", "volume.create"), ("attach", "volume.attach"),
                 ("detach", "volume.detach"), ("capacity", "capacity.needed")):
        values = comparisons[t]
        res["cmp_%s" % k] = "%d %d %d" % (len(values), sum(values), values.count(False))
    res["body_mismatches"] = sum(values.count(False) for values in comparisons.values())
    # (5) the machine of each run
    per = Counter()
    notfound = mism = 0
    for r in runs:
        ms = started.get(r["pod_id"] or "", [])
        if len(ms) != 1:
            notfound += 1
            r["machine"] = "?"
            continue
        r["machine"], container, stamp = ms[0]
        dies = exited[(r["machine"], container)]
        if len(dies) == 1 and dies[0][0] >= stamp:
            r["exit_code"] = dies[0][1]
        per[r["machine"]] += 1
        if r["endpoint"] is not None:
            host = r["endpoint"].split("//", 1)[-1].split(":", 1)[0]
            if ip_name.get(host) != r["machine"]:
                mism += 1
    res["machines"] = " ".join("%s=%d" % (m, per.get(m, 0)) for m in role_of)
    res["on_worker"] = sum(n for m, n in per.items() if role_of.get(m) != "controller")
    res["on_controller"] = sum(n for m, n in per.items() if role_of.get(m) == "controller")
    res["machine_unknown"] = notfound
    res["endpoint_mismatch"] = mism
    res["with_endpoint"] = sum(1 for r in runs if r["endpoint"] is not None)
    # (6) port and health: pod_c's listener
    cr = [r for r in runs if r["tag"] == "C"]
    res["c_runs"] = len(cr)
    res["c_with_self_request"] = sum(1 for r in cr if r["url_self"] >= 1)
    res["c_other_requests"] = sum(r["url_other"] for r in cr)
    res["c_delivered"] = sum(1 for r in cr if r["state"] == "delivered")
    # (7) delivery states
    st = Counter(r["state"] for r in runs)
    res["states"] = " ".join("%s=%d" % (k, st[k]) for k in sorted(st, key=str)) or "none"
    res["delivered"] = st.get("delivered", 0)
    res["zero_exit"] = sum(r["exit_code"] == "0" for r in runs)
    # The Python SDK handler parses its own event and lists the three controller ids.
    er = [r for r in runs if r["tag"] == "E"]
    res["e_runs"] = len(er)
    res["e_listed_all"] = sum(r["sdk"] == {"event_id": r["event_id"], "event_type": "volume.create",
                                          "machines": sorted(mach)} for r in er)
    with open(os.path.join(d, "runs.tsv"), "w") as f:
        f.write("event_id\ttype\tapp\ttag\tmachine\tstate\tattempts\tpod_id\texit_code\tbody_equal\n")
        for r in sorted(runs, key=lambda r: (r["event_id"], r["app"])):
            f.write("%d\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n" % (
                r["event_id"], byid.get(r["event_id"], {}).get("type", "?"), r["app"], r["tag"],
                r.get("machine", "?"), r["state"], r["attempts"], r["pod_id"],
                r["exit_code"], r.get("body_equal", False)))
    # the run log per event: the HANDLER line each run wrote (the event, the endpoint; no key)
    with open(os.path.join(d, "runs.jsonl"), "w") as f:
        for r in sorted(runs, key=lambda r: (r["event_id"], r["app"])):
            f.write(json.dumps({"event_id": r["event_id"], "type": byid.get(r["event_id"], {}).get("type"),
                                "app": r["app"], "machine": r.get("machine"), "state": r["state"],
                                "attempts": r["attempts"], "pod_id": r["pod_id"], "line": r.get("raw"),
                                "requests_self": r["url_self"], "requests_other": r["url_other"]}) + "\n")
    for k, v in res.items():
        print(k, v)


def main():
    cmd, endpoint, hdr = sys.argv[1], sys.argv[2], sys.argv[3]
    api = Api(endpoint, hdr)
    args = sys.argv[4:]
    {"head": cmd_head, "count": cmd_count, "first": cmd_first, "answer": cmd_answer, "progress": cmd_progress,
     "cpod": cmd_cpod, "check": cmd_check}[cmd](api, *args)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 - the traceback goes to stderr (the log), exit 1: never a silent pass
        traceback.print_exc()
        sys.exit(1)
