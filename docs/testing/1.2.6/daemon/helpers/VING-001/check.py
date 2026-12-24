"""Runs the set of VING-001 against each side at once, joins it with what the pods received, and judges.

check.py OUT CA SIDE=IP=CONTAINER ...      sides: ref (1.2.5), product, control
Exit 0 only if sentences (1) to (3) hold for the product and (1) fails for the control."""

import base64, copy, gzip, json, os, re, subprocess, sys, threading, time

import cases, wire

APPS = {"root": ("plain.test", b""), "api": ("path.test", b"/api"), "deep": ("path.test", b"/api/v2"), "special": ("path.test", b"/a.b")}


HERE = os.path.dirname(os.path.abspath(__file__))
FORWARDED = ("x-forwarded-for", "x-forwarded-proto", "x-forwarded-host")


def section7():
    """What section 7 of the plan names of the changes the reviewers asked for. What it does not name is a difference."""
    with open(HERE + "/../../../../../../plans/1.2.6/README.md") as f:
        text = f.read().split("\n## 7.", 1)[1].split("\n---", 1)[0]
    named = {}
    if re.search(r"(?i)underscore|X_Forwarded", text):
        named["underscore"] = True
    if re.search(r"(?i)\bh2c\b", text):
        named["h2c"] = True
    for clause in re.split(r"[.;|](?:\s|$)|, ", text):
        sizes = [int(n) << (10 if unit == "KiB" else 20) for n, unit in re.findall(r"(\d+) ?(KiB|MiB)", clause)]
        if sizes and re.search(r"(?i)\bheads?\b|\bheaders?\b", clause) and not re.search(r"(?i)target|answer|\bpod|trailer", clause):
            named["head"] = min(sizes)
    return named


NAMED = section7()


def head_size(case):
    if "headers" in case:
        return sum(len(k) + len(v) + 32 for k, v in case["headers"])
    data = case.get("data", b"")
    data = data if isinstance(data, bytes) else b"".join(p for p in data if isinstance(p, bytes))
    return len(data.split(b"\r\n\r\n", 1)[0])


def wanted(key):
    """ONLY=a,b,c keeps the requests whose `kind/id` holds one of them: for a smoke run, which judges nothing."""
    only = os.environ.get("ONLY")
    return not only or any(part in key for part in only.split(","))


def log(*text):
    print("%s" % time.strftime("%H:%M:%S"), *text, flush=True)


class Side:
    def __init__(self, name, ip, machine):
        self.name, self.ip, self.machine, self.events, self.cond, self.marks = name, ip, machine, {a: [] for a in APPS}, threading.Condition(), 0
        self.records, self.lost = {}, []
        listed = subprocess.run(["docker", "exec", machine, "docker", "ps", "--filter", "label=nca.alloc", "--format", '{{.ID}} {{.Label "nca.alloc"}}'],
                                capture_output=True, text=True, check=True).stdout.split("\n")
        ids = {alloc.split("/")[0]: cid for cid, alloc in (l.split() for l in listed if l)}
        for app in APPS:
            p = subprocess.Popen(["docker", "exec", machine, "docker", "logs", "-f", "--tail", "0", ids[app]], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            threading.Thread(target=self.follow, args=(app, p), daemon=True).start()
        time.sleep(1)

    def follow(self, app, process):
        for line in process.stdout:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            with self.cond:
                self.events[app].append(e)
                self.cond.notify_all()

    def mark(self):
        """A request to every pod; what each pod logged before its own belongs to the case before."""
        self.marks += 1
        tag = "__mark%d__" % self.marks
        for app, (host, path) in APPS.items():
            data = b"GET %s/%s HTTP/1.1\r\nHost: %s\r\n\r\n" % (path, tag.encode(), host.encode())
            for _ in range(3):
                try:
                    wire.exchange(self.ip, 80, {"id": "mark", "data": data, "wait": 5, "settle": 0}, False, None)
                except OSError:
                    time.sleep(1)
                with self.cond:
                    if self.cond.wait_for(lambda: self.find(app, tag) is not None, timeout=8):
                        break
            else:
                self.lost.append("%s %s" % (app, tag))
        return tag

    def find(self, app, tag):
        for i, e in enumerate(self.events[app]):
            if e["ev"] == "head" and tag.encode() in base64.b64decode(e["head"].get("b64", e["head"].get("start", ""))):
                return i
        return None

    def collect(self, tag):
        out = []
        with self.cond:
            for app in APPS:
                at = self.find(app, tag)
                mine = self.events[app] if at is None else self.events[app][:at]
                out += [e for e in mine if not self.is_mark(e)]
                if at is not None:
                    del self.events[app][: at + 1]  # the mark's own `req`, when it comes, has no head and is ignored
        return pod_view(out)

    def is_mark(self, e):
        """A mark, or a request of the time limits, which runs beside every case."""
        head = base64.b64decode(e["head"].get("b64", "")) if e["ev"] == "head" else b""
        return b"__mark" in head or b" /__t/" in head.split(b"\r\n")[0]


def pod_view(events):
    """The requests a pod got: head split into its parts, body decoded."""
    by = {}
    for e in events:
        if e["ev"] == "part":
            by[(e["app"], e["c"], e["n"], "part")] = {"app": e["app"], "partial": e["raw"].get("len", len(e["raw"].get("b64", "")))}
        elif e["ev"] == "head":
            entry = {"app": e["app"], "bad": e["bad"], "complete": False}
            if "b64" in e["head"]:
                lines = base64.b64decode(e["head"]["b64"])[:-4].split(b"\r\n")
                entry["line"] = lines[0].decode("latin1")
                entry["headers"] = [[k.decode("latin1"), v.strip(b" \t").decode("latin1")] for k, _, v in (l.partition(b":") for l in lines[1:])]
            else:
                entry["line"] = base64.b64decode(e["head"]["start"]).split(b"\r\n")[0].decode("latin1")
                entry["head_sha"], entry["head_len"] = e["head"]["sha"], e["head"]["len"]
            by[(e["app"], e["c"], e["n"])] = entry
        else:
            entry = by.get((e["app"], e["c"], e["n"]))
            if entry:
                entry.update({k: e[k] for k in ("framing", "len", "sha", "trailers", "complete", "refused", "badframe") if k in e})
    return list(by.values())


def run_case(side, case, kind, ca):
    key = "%s/%s" % (kind, case["id"])
    try:
        if kind == "h2":
            answer = wire.h2_exchange(side.ip, case, ca)
        else:
            tls = kind == "h1tls"
            answer = wire.exchange(side.ip, case.get("port", 443 if tls else 80), case, tls, ca)
    except Exception as e:  # a case that can't be sent is shown, never swallowed
        answer = {"responses": [], "error": type(e).__name__}
    time.sleep(0.1)
    tag = side.mark()
    pod = side.collect(tag)
    side.records[key] = {"answer": answer, "pod": pod}
    if case.get("pod_fail"):
        time.sleep(10.5)


def plan():
    out = []
    for kind in ("h1", "h1tls", "h2"):
        for c in cases.H2 if kind == "h2" else cases.H1:
            if kind == "h1" and c.get("only_tls"):
                continue
            if kind == "h1tls" and not c.get("only_tls") and c.get("tls") is False:
                continue
            out.append((kind, c))
    # the slow and failing ones last, so that a pod passed over touches nothing else
    return sorted(out, key=lambda x: bool(x[1].get("pod_fail")))


def run_side(side, ca, todo):
    paused = False
    for i, (kind, case) in enumerate(todo):
        if case.get("pod_fail") and not paused:
            time.sleep(10.5)
            paused = True
        run_case(side, case, kind, ca)
        if i % 100 == 0:
            log(side.name, i, "of", len(todo), "at", kind, case["id"])
    for name, sni, opts in wire.HANDSHAKES:
        side.records["handshake/" + name] = {"answer": wire.handshake(side.ip, sni, opts, ca), "pod": []}


def run_slow(side, ca):
    def one(case):
        try:
            answer = wire.exchange(side.ip, 80, case, False, ca)
        except Exception as e:
            answer = {"responses": [], "error": type(e).__name__}
        side.records["slow/" + case["id"]] = {"answer": answer, "pod": []}

    threads = [threading.Thread(target=one, args=(c,)) for c in cases.SLOW if wanted("slow/" + c["id"])]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


# --- judging ---

def normal_headers(headers, ip):
    out = [[k, "<date>" if k.lower() == "date" else v.replace(ip, "MACHINE")] for k, v in headers]
    # RFC 9110 5.3: the order of fields with different names says nothing; that of one name does.
    return sorted(out, key=lambda h: h[0].lower())


def normal(record, ip):
    r = copy.deepcopy(record)
    for x in r["answer"].get("responses", []) + r["answer"].get("interim", []):
        if "headers" in x:
            x["headers"] = normal_headers(x["headers"], ip)
        x.pop("reason", None)
        if x.get("refused"):
            x["refused"] = "refused"
    for p in r["pod"]:
        if "headers" in p:
            p["headers"] = normal_headers(p["headers"], ip)
    r["pod"].sort(key=lambda p: p["app"])  # each pod's own order; between pods there is none
    return r


def drop(headers, name, values):
    return [h for h in headers if not (h[0].lower() == name and h[1] in values)]


REFUSALS = {"broken": 400, "version": 505, "connect": 405, "longtarget": 414, "manyheaders": 431}
REFUSAL_LINE = "section 7: refused with that status (%d) and not forwarded"


def judge(key, case, ref, got):
    """Differences that section 7 of the plan does not allow: (sentence, what)."""
    kind = key.split("/")[0]
    ref, got = copy.deepcopy(ref), copy.deepcopy(got)
    allow = case.get("allow")
    out = []
    statuses = lambda side: [r.get("status") for r in side["answer"].get("responses", [])]
    # a client's forwarding headers are dropped, and no trailer may bring them or the framing back
    for p in got["pod"]:
        forged = [t for t in p.get("trailers", []) if t.partition(":")[0].strip().lower().replace("_", "-") in FORWARDED + ("host", "content-length", "transfer-encoding")]
        if forged:
            out.append((2, "a pod got trailers that only the ingress may say: %s" % short(forged)))
    # "bare line feeds" are refused: the request before the line feed is served, the one after it gets 400
    if allow == "lf_between" and statuses(got) == [200, 400] and got["pod"] == got["pod"][:1]:
        ref["answer"]["responses"], got["answer"]["responses"] = ref["answer"]["responses"][:1], got["answer"]["responses"][:1]
        ref["pod"] = ref["pod"][:1]
    if NAMED.get("head") and head_size(case) > NAMED["head"]:
        if statuses(got) != [431]:
            out.append((1, "want 431 (section 7: heads over %d), got %s" % (NAMED["head"], statuses(got))))
        if got["pod"]:
            out.append((2, "section 7 says refused, a pod got it"))
        return out
    if case.get("either") and set(statuses(ref) + statuses(got)) <= set(case["either"]):
        return out
    if refused_though_ref_forwarded(case, ref, got):
        return out
    if allow in REFUSALS:
        statuses = [r["status"] for r in got["answer"].get("responses", [])]
        want = REFUSALS[allow]
        if statuses != [want]:
            out.append((1, "want %d (section 7), got %s" % (want, statuses)))
        if reached(case, got):
            out.append((2, "section 7 says refused, a pod got it"))
        return out
    sent = case.get("data")
    blob = b"".join(p for p in ([sent] if isinstance(sent, bytes) else sent or []) if isinstance(p, bytes)).lower()
    client_ae = b"accept-encoding" in blob or any(k == b"accept-encoding" for k, _ in case.get("headers") or [])
    for side in (ref, got):
        answer = side["answer"]
        answers = answer.get("responses", [])
        for r in answers + answer.get("interim", []) + [x for a in answers for x in a.get("interim", [])]:
            if "headers" not in r:
                continue
            if side is ref:  # "Answers no longer carry Server: Caddy and Via"
                r["headers"] = drop(drop(r["headers"], "server", ["Caddy"]), "via", ["1.1 Caddy", "2.0 Caddy"])
                if kind != "h1":  # "No HTTP/3 ... Answers tell them to forget Caddy's old offer"
                    r["headers"] = drop(r["headers"], "alt-svc", ['h3=":443"; ma=2592000'])
            elif kind != "h1":
                r["headers"] = drop(r["headers"], "alt-svc", ["clear"])
    for p in ref["pod"]:  # "Requests to a pod no longer carry Via, or an Accept-Encoding: gzip that the client never sent"
        if "headers" in p:
            p["headers"] = drop(p["headers"], "via", ["1.1 Caddy", "2.0 Caddy"])
            if not client_ae:
                p["headers"] = drop(p["headers"], "accept-encoding", ["gzip"])
    if NAMED.get("underscore"):
        for p in ref["pod"]:
            if "headers" in p:
                p["headers"] = [h for h in p["headers"] if not ("_" in h[0] and h[0].lower().replace("_", "-") in FORWARDED)]
    if NAMED.get("h2c") and b"h2c" in blob:
        for p in ref["pod"] + got["pod"]:
            if "headers" in p:
                p["headers"] = [h for h in p["headers"] if not (h[0].lower() in ("upgrade", "http2-settings") or h[0].lower() == "connection" and "upgrade" in h[1].lower())]
        if 101 in statuses(ref) and 101 not in statuses(got) and not got["answer"].get("tunnel"):
            ref["answer"] = got["answer"]
    ra, ga = ref["answer"].get("responses", []), got["answer"].get("responses", [])
    if case.get("unframed"):
        for r in ra + ga:
            r["headers"] = [h for h in r.get("headers", []) if h[0].lower() not in ("content-length", "transfer-encoding")]
    if allow == "no_ct":  # "An answer without a Content-Type stays without one"
        for r, g in zip(ra, ga):
            if not any(k.lower() == "content-type" for k, _ in g.get("headers", [])):
                r["headers"] = [h for h in r.get("headers", []) if h[0].lower() != "content-type"]
    if allow == "early103":  # "103 Early Hints from a pod isn't passed on"
        ref["answer"]["interim"] = [r for r in ref["answer"].get("interim", []) if r["status"] != 103]
        for r in ra:
            r["interim"] = [x for x in r.get("interim", []) if x["status"] != 103]
    if allow == "resp_trailers" and kind != "h2":  # "Trailers of an answer reach an HTTP/1.1 client only if it asks for them"
        for r, g in zip(ra, ga):
            if not g.get("trailers"):
                r["trailers"] = []
    if allow == "req_trailers":  # "Trailers of a request are now passed on"
        for p in ref["pod"] + got["pod"]:  # the names they are announced with are a list: order and spaces say nothing
            for h in p.get("headers", []):
                if h[0].lower() == "trailer":
                    names = (n.strip().lower() for n in h[1].split(","))
                    h[1] = ",".join(sorted(n for n in names if n.replace("_", "-") not in FORWARDED))
        for r, g in zip(ref["pod"], got["pod"]):
            if not r.get("trailers"):
                g["trailers"] = r.get("trailers", [])
    for side in (ref, got):
        for x in side["answer"].get("responses", []):
            if not x.get("interim"):
                x.pop("interim", None)
        if not side["answer"].get("interim"):
            side["answer"].pop("interim", None)
    for name in ("responses", "interim", "tunnel", "streamed", "tls", "alpn", "certificate", "error"):
        a, b = ref["answer"].get(name), got["answer"].get(name)
        if a != b:
            out.append((1, describe(name, a, b)))
    if kind == "slow":
        a, b = ref["answer"].get("seconds", 0), got["answer"].get("seconds", 0)
        if abs(a - b) > max(5, a / 10) or ref["answer"].get("closed") != got["answer"].get("closed"):
            out.append((1, "after %ss closed=%s, ref after %ss closed=%s" % (b, got["answer"].get("closed"), a, ref["answer"].get("closed"))))
    if ref["pod"] != got["pod"]:
        out.append((2, describe("pod", ref["pod"], got["pod"])))
    return out


def describe(name, a, b):
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return "%s: %d in ref, %d here %s | %s" % (name, len(a), len(b), short(a), short(b))
        for x, y in zip(a, b):
            if isinstance(x, dict) and isinstance(y, dict):
                for k in sorted(set(x) | set(y)):
                    if x.get(k) != y.get(k):
                        if k == "headers":
                            p, q = [tuple(h) for h in x.get(k, [])], [tuple(h) for h in y.get(k, [])]
                            return "%s.headers: only ref %s, only here %s" % (name, short([h for h in p if h not in q]), short([h for h in q if h not in p]))
                        return "%s.%s: ref %s, here %s" % (name, k, short(x.get(k)), short(y.get(k)))
    return "%s: ref %s, here %s" % (name, short(a), short(b))


def short(x):
    text = json.dumps(x)
    return text if len(text) < 220 else text[:220] + "..."


def refused_though_ref_forwarded(case, ref, got):
    """The record: such a request never reaches a pod. 1.2.5 forwards it and section 7 may not name it: a refusal holds."""
    answers = got["answer"].get("responses", [])
    return bool(case.get("hostile") and case.get("allow") not in REFUSALS and reached(case, ref) and not reached(case, got)
                and all(r.get("status") in (0, 400, 414, 431, 501, 505) for r in answers))


def reached(case, record):
    """A pod got something of the request (with a fault only in the body: got it as complete)."""
    if case.get("hostile") == "body":
        return any(p.get("complete") for p in record["pod"])
    return bool(record["pod"])


def main():
    out, ca = sys.argv[1], sys.argv[2]
    specs = [a.split("=") for a in sys.argv[3:]]
    os.makedirs(out, exist_ok=True)
    sides = [Side(n, ip, m) for n, ip, m in specs]
    todo = plan()
    log("requests in the set: %d (h1 %d, over TLS %d, h2 %d), time limits %d, handshakes %d" % (
        len(todo), sum(k == "h1" for k, _ in todo), sum(k == "h1tls" for k, _ in todo), sum(k == "h2" for k, _ in todo), len(cases.SLOW), len(wire.HANDSHAKES)))
    todo = [(k, c) for k, c in todo if wanted(k + "/" + c["id"])]
    threads = [threading.Thread(target=run_side, args=(s, ca, todo)) for s in sides] + [threading.Thread(target=run_slow, args=(s, ca)) for s in sides]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    by = {s.name: s for s in sides}
    for s in sides:
        with gzip.open("%s/answers-%s.json.gz" % (out, s.name), "wt") as f:
            json.dump({k: normal(v, s.ip) for k, v in s.records.items()}, f, indent=0, sort_keys=True)
        if s.lost:
            log("NOTE", s.name, "markers that never reached a pod:", s.lost[:10], len(s.lost))
    sys.exit(verdict(out))


def verdict(out):
    """Judges the answers in `out`. Also run by itself: check.py --judge OUT."""
    load = lambda name: json.load(gzip.open("%s/answers-%s.json.gz" % (out, name), "rt"))
    print("NOTE section 7 names of the reviewers' changes: %s" % (NAMED or "none"))
    names = [n for n in ("ref", "product", "control") if os.path.exists("%s/answers-%s.json.gz" % (out, n))]
    cases_by = {("h2/" if "headers" in c else "h1/") + c["id"]: c for c in cases.H1 + cases.H2}
    case_of = lambda key: cases_by.get(("h2/" if key.startswith("h2/") else "h1/") + key.split("/", 1)[1], {"id": key})
    ref = load("ref")
    ok = "product" in names and "control" in names
    statuses = lambda record: [r.get("status") for r in record["answer"].get("responses", [])]
    for name in names[1:]:
        mine = load(name)
        diffs, hostile, raw = {1: [], 2: []}, [], []
        for key in sorted(ref):
            case = case_of(key)
            g = mine.get(key, {"answer": {"error": "not run"}, "pod": []})
            a, b = ref[key], g
            if {k: v for k, v in a["answer"].items() if k not in ("closed", "seconds", "settings")} != {k: v for k, v in b["answer"].items() if k not in ("closed", "seconds", "settings")} or a["pod"] != b["pod"]:
                raw.append(key)
            for sentence, what in judge(key, case, a, g):
                diffs[sentence].append("%s: %s" % (key, what))
            if case.get("hostile") and reached(case, g):
                hostile.append("%s: %s" % (key, short([p.get("line", p) for p in g["pod"]])))
        closed = [k for k in ref if ref[k]["answer"].get("closed") != mine.get(k, ref[k])["answer"].get("closed")]
        read = [k for k in ref if k in mine and refused_though_ref_forwarded(case_of(k), ref[k], mine[k])]
        print("NOTE %s: %d hostile requests refused that 1.2.5 forwards and section 7 does not name %s" % (name, len(read), read[:12]))
        by_ref_hostile = sum(bool(case_of(k).get("hostile") and reached(case_of(k), ref[k])) for k in ref)
        with open("%s/differences-%s.txt" % (out, name), "w") as f:
            f.write("\n".join(["(1) " + d for d in diffs[1]] + ["(2) " + d for d in diffs[2]] + ["(3) " + d for d in hostile] +
                              ["raw " + k for k in raw] + ["closed-differs " + k for k in closed]) + "\n")
        word = lambda n: "PASS" if not n else "FAIL"
        label = "" if name == "product" else "CONTROL "
        print("%s%s (1) answers: %d differences outside section 7, in %d requests" % (label, word(diffs[1]), len(diffs[1]), len(ref)))
        print("%s%s (2) what the pods got: %d differences outside section 7" % (label, word(diffs[2]), len(diffs[2])))
        print("%s%s (3) hostile requests that reached a pod: %d (through the 1.2.5 ingress: %d)" % (label, word(hostile), len(hostile), by_ref_hostile))
        print("NOTE %s: %d requests differ from ref before section 7 is applied; %d differ only in whether the connection was closed" % (name, len(raw), len(closed)))
        for d in (diffs[1] + diffs[2] + ["(3) " + h for h in hostile])[:60]:
            print("  ", name, d[:300])
        if name == "product":
            ok = ok and not (diffs[1] or diffs[2] or hostile)
        else:
            fails = [k for k in ref if "/path-" in k and k in mine and statuses(ref[k]) != statuses(mine[k])]
            print("CONTROL %s (1) with paths matched without the segment rule: %d path requests answer differently" % ("PASS" if fails else "FAIL", len(fails)))
            ok = ok and bool(fails)
    stored = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reference", "answers-ref.json.gz")
    if os.path.exists(stored):
        old, now = json.load(gzip.open(stored, "rt")), ref
        kept = lambda r: {x: y for x, y in r["answer"].items() if x not in ("seconds", "settings", "closed", "certificate")}  # a new certificate each run
        moved = [k for k in old if k in now and kept(old[k]) != kept(now[k])]
        print("NOTE 1.2.5 against its stored reference: %d of %d answers differ %s" % (len(moved), len(old), moved[:10]))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(verdict(sys.argv[2])) if sys.argv[1] == "--judge" else main()
