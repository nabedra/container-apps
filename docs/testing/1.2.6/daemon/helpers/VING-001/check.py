"""Runs the set of VING-001 against each side at once, joins it with what the pods received, and judges.

check.py OUT CA SIDE=IP=CONTAINER ...      sides: ref (1.2.5), product, control
Exit 0 only if sentences (1) to (3) hold for the product and (1) fails for the control."""

import base64, copy, gzip, json, os, re, subprocess, sys, threading, time

import cases, wire

APPS = {"root": ("plain.test", b""), "api": ("path.test", b"/api"), "deep": ("path.test", b"/api/v2"), "special": ("path.test", b"/a.b")}


HERE = os.path.dirname(os.path.abspath(__file__))
FORWARDED = ("x-forwarded-for", "x-forwarded-proto", "x-forwarded-host")
VIA = ["1.0 Caddy", "1.1 Caddy", "2.0 Caddy"]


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
    blob += b"".join(k + b": " + v + b"\r\n" for k, v in case.get("headers") or []).lower()
    client_ae = b"accept-encoding" in blob
    asked_gzip = [h for p in ref["pod"] for h in p.get("headers", []) if h[0].lower() == "accept-encoding" and h[1] == "gzip"]
    for side in (ref, got):
        answer = side["answer"]
        answers = answer.get("responses", [])
        for r in answers + answer.get("interim", []) + [x for a in answers for x in a.get("interim", [])]:
            if "headers" not in r:
                continue
            if side is ref:  # "Answers no longer carry Server: Caddy and Via"
                r["headers"] = drop(drop(r["headers"], "server", ["Caddy"]), "via", VIA)
                if kind != "h1":  # "No HTTP/3 ... Answers tell them to forget Caddy's old offer"
                    r["headers"] = drop(r["headers"], "alt-svc", ['h3=":443"; ma=2592000'])
            elif kind != "h1":
                r["headers"] = drop(r["headers"], "alt-svc", ["clear"])
    for p in ref["pod"]:  # "Requests to a pod no longer carry Via, or an Accept-Encoding: gzip that the client never sent"
        if "headers" in p:
            p["headers"] = drop(p["headers"], "via", VIA)
            if not client_ae:
                p["headers"] = drop(p["headers"], "accept-encoding", ["gzip"])
    ra, ga = ref["answer"].get("responses", []), got["answer"].get("responses", [])
    if b"__do=gzip" in blob and not client_ae and any(asked_gzip):
        for r in ra + ga:
            r["headers"] = [h for h in r.get("headers", []) if h[0].lower() not in ("content-length", "transfer-encoding")]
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


def request_bytes(case):
    data = case.get("data", b"")
    data = data if isinstance(data, bytes) else b"".join(p for p in data if isinstance(p, bytes))
    return (data + b"".join(k + b": " + v + b"\r\n" for k, v in case.get("headers") or [])).lower()


def second_table(key, case, ref, got):
    """Rewrites a case as the second table of section 7 (written after a trial of the finished ingress) would allow it,
    and names the rows used. It sorts the differences into groups; the verdict never looks at it (READINGS.md)."""
    kind, cid = key.split("/", 1)
    case, ref, got, rows = dict(case), copy.deepcopy(ref), copy.deepcopy(got), []
    blob = request_bytes(case)
    do = (re.findall(rb"__do=([a-z0-9]+)", blob) or [b""])[0].decode()
    status = lambda r: [x.get("status") for x in r["answer"].get("responses", [])]
    body = lambda r: [x.get("body", {}).get("text") for x in r["answer"].get("responses", [])]

    # what a row explains is emptied on both sides: a copy of one side would not survive what `judge` does to each
    def answer(row):
        ref["answer"], got["answer"] = {"responses": []}, {"responses": []}
        rows.append(row)

    def pods(row):
        ref["pod"], got["pod"] = [], []
        rows.append(row)

    def strip_pods(drop_it, row):
        hit = False
        for p in ref["pod"] + got["pod"]:
            if "headers" in p:
                kept = [h for h in p["headers"] if not drop_it(h)]
                hit, p["headers"] = hit or len(kept) != len(p["headers"]), kept
        if hit:
            rows.append(row)

    upgrade_header = lambda h: h[0].lower() in ("upgrade", "http2-settings") or h[0].lower() == "connection" and "upgrade" in h[1].lower()
    if (head_size(case) > 65536 or case.get("allow") == "longtarget") and status(got) and set(status(got)) <= {0, 431} and not got["pod"]:
        case.pop("allow", None)
        case.pop("hostile", None)
        answer("head over 64 KiB: 431")
        pods("head over 64 KiB: 431")
    if do == "bighdr" and int((re.findall(rb"n=(\d+)", blob) or [b"0"])[0]) > 250000 and status(got) == [502]:
        answer("pod's answer head over 256 KiB: 502")
    under = lambda h: "_" in h[0] and h[0].lower().replace("_", "-") in FORWARDED
    if any(under(h) for p in ref["pod"] for h in p.get("headers", [])):
        strip_pods(under, "underscore forwarding headers dropped")
    if b"h2c" in blob:
        strip_pods(upgrade_header, "Upgrade: h2c not passed on")
        if 101 in status(ref) and 101 not in status(got) and not got["answer"].get("tunnel"):
            answer("Upgrade: h2c not passed on")
    if b"upgrade:" in blob and (b"http/1.0" in blob or b"content-length" in blob or b"transfer-encoding" in blob) and 101 not in status(got):
        strip_pods(upgrade_header, "Upgrade ignored in HTTP/1.0 and with a body")
        if 101 in status(ref):
            answer("Upgrade ignored in HTTP/1.0 and with a body")
    if 101 in status(ref) and 101 in status(got):
        hop = {"keep-alive", "proxy-authenticate", "proxy-connection", "proxy-authorization", "te", "trailer", "x-hop"}
        for r in ref["answer"]["responses"]:
            if r.get("status") == 101:
                r["headers"] = [h for h in r["headers"] if h[0].lower() not in hop]
                rows.append("headers of one connection removed from a WebSocket's answer")
    if (cid in ("abs-userinfo", "authority-get") or kind == "h2" and cid == "x-authority-userinfo") and set(status(got)) <= {0, 400} and not got["pod"]:
        answer("user@host and host:port targets: 400")
        pods("user@host and host:port targets: 400")
    if cid == "http09" and kind == "h1tls" and not status(got):
        answer("over TLS an HTTP/0.9 line gets no answer")
    if cid in ("garbage", "garbage-nul", "http09") and set(status(ref)) <= {0} and set(status(got)) <= {0, 400} and not got["pod"]:
        answer("unreadable first line: 400 at once")
    if cid in ("chunk-ext-space", "chunk-ext-10k") and status(got) == [200]:
        answer("chunk extensions accepted")
        pods("chunk extensions accepted")
    if cid in ("chunk-ext-200k", "trailer-bad", "trailer-huge") and status(got) == [400] and not any(p.get("complete") for p in got["pod"]):
        answer("bad or huge chunk line and trailers: 400")
        pods("bad or huge chunk line and trailers: 400")
    if b"100-continue" in blob or do == "c100":
        def hundreds(r):
            a = r["answer"]
            return sum(x["status"] == 100 for x in a.get("interim", [])) or sum(x["status"] == 100 for f in a.get("responses", []) for x in f.get("interim", []))
        if hundreds(got) <= 1 and hundreds(got) != hundreds(ref):
            for r in (ref, got):
                for holder in [r["answer"]] + r["answer"].get("responses", []):
                    if "interim" in holder:
                        holder["interim"] = [x for x in holder["interim"] if x["status"] != 100]
                        if not holder["interim"]:
                            del holder["interim"]
            rows.append("100 Continue once")
    if len(got["pod"]) == 1 and len(ref["pod"]) > 1 and ref["pod"][0].get("line", "").startswith("GET "):
        ref["pod"] = ref["pod"][:1]
        rows.append("a GET is not sent again")
    if do in ("short", "badchunk") and status(got) == [200]:
        answer("pod breaks off its answer: what came is passed on")
    if cid == "pod-s101" and status(got) == [502]:
        answer("unasked 101: 502")
    if (case.get("phases_end") == "halfclose" or b"halfclose" in repr(case.get("data")).encode()) and set(status(got)) <= {0} \
            and status(ref) == [200] and ref["answer"]["responses"][0].get("body", {}).get("len") == 0:
        answer("closed sending side: no answer")
    if (b"content-length" in blob or b"transfer-encoding" in blob or case.get("body")) and (do == "refuse" or set(status(got)) - {101, 200}):
        ours = lambda r: any(h[0].lower() == "connection" and h[1].lower() == "close" for h in r.get("headers", []))
        for r, g in zip(ref["answer"].get("responses", []), got["answer"].get("responses", [])):
            if ours(g) and not ours(r):
                g["headers"] = [h for h in g["headers"] if not (h[0].lower() == "connection" and h[1].lower() == "close")]
                rows.append("early answer says Connection: close")
    if status(got) == [503] and body(got) == ["app is stopped\n"] or status(got) == [503] and body(got) == ["app is stopped"]:
        if status(ref) == [503]:
            answer("a stopped app says so")
    if kind == "h2" and cid.startswith("x-") and set(status(got)) == {0} and status(ref) and min(status(ref)) >= 400 and not got["pod"] \
            and str(got["answer"]["responses"][0].get("refused", "")).startswith(("RST", "refused")):
        answer("broken HTTP/2 request: reset without a text")
    if cid == "t-nothing-sent" and got["answer"].get("closed") and 50 <= got["answer"].get("seconds", 0) <= 75:
        answer("a silent connection is closed after 60 s")
    if cid == "h2c-preface" and set(status(got)) <= {0}:
        answer("HTTP/2 without TLS: other settings")
    return case, ref, got, sorted(set(rows))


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
    names = [n for n in ("ref", "product", "control") if os.path.exists("%s/answers-%s.json.gz" % (out, n))]
    cases_by = {("h2/" if "headers" in c else "h1/") + c["id"]: c for c in cases.H1 + cases.H2}
    case_of = lambda key: cases_by.get(("h2/" if key.startswith("h2/") else "h1/") + key.split("/", 1)[1], {"id": key})
    ref = load("ref")
    ok = "product" in names and "control" in names
    statuses = lambda record: [r.get("status") for r in record["answer"].get("responses", [])]
    for name in names[1:]:
        mine = load(name)
        diffs, hostile, raw = {1: [], 2: []}, [], []
        second, nowhere, first = {1: {}, 2: {}}, {1: {}, 2: {}}, {1: [], 2: []}
        for key in sorted(ref):
            case = case_of(key)
            g = mine.get(key, {"answer": {"error": "not run"}, "pod": []})
            a, b = ref[key], g
            if {k: v for k, v in a["answer"].items() if k not in ("closed", "seconds", "settings")} != {k: v for k, v in b["answer"].items() if k not in ("closed", "seconds", "settings")} or a["pod"] != b["pod"]:
                raw.append(key)
            found = judge(key, case, a, g)
            for sentence, what in found:
                diffs[sentence].append("%s: %s" % (key, what))
            differs = {1: {k: v for k, v in a["answer"].items() if k not in ("closed", "seconds", "settings")} != {k: v for k, v in b["answer"].items() if k not in ("closed", "seconds", "settings")},
                       2: a["pod"] != b["pod"]}
            for sentence in (1, 2):
                if differs[sentence] and sentence not in [s for s, _ in found]:
                    first[sentence].append(key)
            if found:
                case2, ref2, got2, rows = second_table(key, case, a, g)
                left = judge(key, case2, ref2, got2)
                for sentence in {s for s, _ in found}:
                    if rows and sentence not in [s for s, _ in left]:
                        second[sentence][key] = rows
                    else:
                        nowhere[sentence][key] = [w for s, w in left if s == sentence] or [w for s, w in found if s == sentence]
            if case.get("hostile") and reached(case, g):
                hostile.append("%s: %s" % (key, short([p.get("line", p) for p in g["pod"]])))
        closed = [k for k in ref if ref[k]["answer"].get("closed") != mine.get(k, ref[k])["answer"].get("closed")]
        read = [k for k in ref if k in mine and refused_though_ref_forwarded(case_of(k), ref[k], mine[k])]
        print("NOTE %s: %d hostile requests refused that 1.2.5 forwards and section 7 does not name %s" % (name, len(read), read))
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
        for h in hostile:
            print("  ", name, "(3)", h[:600])
        if name == "product":
            for sentence in (1, 2):
                print("GROUPS (%d): %d requests differ and are allowed (first table or a reading); %d named only in the second table; %d named nowhere"
                      % (sentence, len(first[sentence]), len(second[sentence]), len(nowhere[sentence])))
                by_row = {}
                for k, rows in second[sentence].items():
                    by_row.setdefault(" + ".join(rows), []).append(k)
                for row, keys in sorted(by_row.items()):
                    print("  (%d) second table, %s: %s" % (sentence, row, " ".join(keys)))
                print("  (%d) named nowhere: %s" % (sentence, " ".join(nowhere[sentence]) or "none"))
                for k, what in nowhere[sentence].items():
                    print("     (%d) %s: %s" % (sentence, k, " | ".join(what)[:420]))
            with open("%s/groups.json" % out, "w") as f:
                json.dump({"first": first, "second": second, "nowhere": nowhere}, f, indent=0, sort_keys=True)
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
