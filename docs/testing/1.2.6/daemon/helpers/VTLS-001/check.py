#!/usr/bin/env python3
"""VTLS-001 against a cluster that run.sh has built. One line per sentence; EXPECTED.md says what counts.

Usage: check.py OUT [full|smoke]. The environment run.sh sets: FIX_PREFIX, FIX_SUBNET, API_KEY_FILE, APP_IMAGE, CLIENT_IMAGE,
ACME_GATE_IP, ACME_PEBBLE_IP, ACME_WORK, ACME_PREFIX, REPO. Standard library only."""
import http.client, json, os, socket, ssl, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
ACME = os.path.join(HERE, "..", "shared", "acme")
sys.path.insert(0, ACME)
import acmelog  # noqa: E402

E = os.environ
OUT = sys.argv[1]
SUBNET, PREFIX = E["FIX_SUBNET"], E["FIX_PREFIX"]
GATE, PEBBLE, WORK = E["ACME_GATE_IP"], E["ACME_PEBBLE_IP"], E["ACME_WORK"]
MACHINES = {"m%d" % i: "%s.%d" % (SUBNET, 10 + i) for i in (1, 2, 3)}
D1, D2, D3, ALL, FIFTH, LATE = ("%s.nca.test" % n for n in ("d1", "d2", "d3", "all", "five", "late"))
FIRST = [D1, D2, D3, ALL]
BOUND = {"1": 30, "3": 60, "5": 60}   # seconds, from the row
WATCH = 45                            # how much longer a probe goes on after its bound, to say how late it was
ABSENT = 90                           # (5): the route stands this long without a record; the product looks every 30 s
SETTLE = 45                           # after (1): a late second order would show by then
results, notes = {}, []


def stamp():
    return time.strftime("%H:%M:%S", time.gmtime()) + ".%03d" % (time.time() % 1 * 1000)


def say(text):
    print("%s %s" % (stamp(), text), flush=True)


def verdict(sentence, word, text):
    results[sentence] = word
    say("%s (%s) %s" % (word, sentence, text))


def sh(*cmd, check=True, timeout=240):
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and done.returncode:
        raise RuntimeError("%s: exit %d: %s" % (" ".join(cmd[:4]), done.returncode, (done.stderr or done.stdout)[-600:]))
    return done.stdout


def gate(path, body):
    c = http.client.HTTPConnection(GATE, 8055, timeout=10)
    c.request("POST", path, json.dumps(body))
    r = c.getresponse()
    r.read()
    assert r.status == 200
    c.close()


def point(domain, machines):
    gate("/dns", {"name": domain, "type": "A", "values": [MACHINES[m] for m in machines]})
    say("DNS: %s A %s" % (domain, " ".join(machines)))


def authority():
    """The authority's log, read fresh."""
    c = http.client.HTTPConnection(GATE, 8055, timeout=10)
    c.request("GET", "/log")
    events = c.getresponse().read()
    c.close()
    with open(os.path.join(WORK, "events.jsonl"), "wb") as f:
        f.write(events)
    with open(os.path.join(WORK, "pebble.log"), "w") as f:
        subprocess.run(["docker", "logs", "-t", E["ACME_PREFIX"] + "-pebble"], stdout=f, stderr=subprocess.STDOUT,
                       check=True, timeout=60)
    log = acmelog.read(os.path.join(WORK, "events.jsonl"), os.path.join(WORK, "pebble.log"))
    counts = [int(line.split("There are now ")[1].split()[0]) for line in open(os.path.join(WORK, "pebble.log"))
              if "There are now " in line and " accounts in memory" in line]
    log["pebble_accounts"] = max(counts, default=0)
    return log


def finalized(log, domain):
    return len(log["domains"].get(domain, {}).get("finalized", []))


def https_get(domain, ip):
    """(status, serial) over TLS that trusts Pebble's issuing root and nothing else."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(os.path.join(WORK, "issuer-root.pem"))
    with socket.create_connection((ip, 443), timeout=2) as raw, ctx.wrap_socket(raw, server_hostname=domain) as s:
        s.settimeout(3)
        s.sendall(("GET / HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n" % domain).encode())
        line = s.makefile("rb").readline().split()
        return int(line[1]), s.getpeercert()["serialNumber"]


class Probe:
    """One client per (domain, machine) that asks until the first 200."""

    def __init__(self, domains):
        self.first, self.last_error, self.stop = {}, {}, threading.Event()
        self.pairs = [(d, m) for d in domains for m in MACHINES]
        self.threads = [threading.Thread(target=self.one, args=p, daemon=True) for p in self.pairs]
        for t in self.threads:
            t.start()

    def one(self, domain, machine):
        while not self.stop.is_set():
            try:
                status, serial = https_get(domain, MACHINES[machine])
                if status == 200:
                    self.first[(domain, machine)] = (time.time(), serial)
                    say("200 %s on %s, serial %s" % (domain, machine, serial))
                    return
                self.last_error[(domain, machine)] = "status %d" % status
            except (OSError, ValueError, IndexError) as e:
                self.last_error[(domain, machine)] = "%s: %s" % (type(e).__name__, str(e)[:120])
            self.stop.wait(0.5)

    def until(self, start, bound):
        """Wait for every pair, at most bound + WATCH after `start`."""
        while time.time() < start + bound + WATCH and len(self.first) < len(self.pairs):
            time.sleep(0.2)
        self.stop.set()
        for t in self.threads:
            t.join(10)

    def judge(self, start, bound, domains):
        """(true, text): every pair within the bound, and one serial per domain across the machines."""
        ok, parts = True, []
        for d in domains:
            got = {m: self.first[(d, m)] for m in MACHINES if (d, m) in self.first}
            late = [m for m in MACHINES if m not in got or got[m][0] - start > bound]
            serials = sorted({s for _, s in got.values()})
            ok = ok and not late and len(serials) == 1
            parts.append("%s: %d/3 in %ds (%s), %d serial(s)" % (
                d, 3 - len(late), bound,
                " ".join("%s=%s" % (m, "%.1fs" % (got[m][0] - start) if m in got else "never") for m in MACHINES),
                len(serials)))
            for m in late:
                if (d, m) not in self.first:
                    notes.append("last error %s on %s: %s" % (d, m, self.last_error.get((d, m))))
        return ok, "; ".join(parts)


def deploy(domains):
    out = sh("docker", "run", "--rm", "--network", PREFIX + "-net", "--user", "%d:%d" % (os.getuid(), os.getgid()),
             "-v", E["REPO"] + "/sdk/python:/sdk:ro", "-v", HERE + ":/check:ro", "-v", E["API_KEY_FILE"] + ":/key:ro",
             "-e", "PYTHONPATH=/sdk/src", "-e", "PYTHONDONTWRITEBYTECODE=1", E["CLIENT_IMAGE"],
             "python", "/check/deploy.py", "https://%s:7400" % MACHINES["m1"], E["APP_IMAGE"], *domains)
    answered = float(out.split("ANSWERED ")[1].split()[0])
    say("deploy answered %.3f with routes %s" % (answered, " ".join(domains)))
    return answered


def redirect(domain, ip):
    c = http.client.HTTPConnection(ip, 80, timeout=5)
    try:
        c.request("GET", "/", headers={"Host": domain})
        r = c.getresponse()
        return r.status, r.getheader("Location")
    finally:
        c.close()


def firewall(action, port):
    for m in MACHINES:
        sh("docker", "exec", "%s-%s" % (PREFIX, m), "iptables", "-t", "raw", action, "PREROUTING", "-p", "tcp",
           "-s", PEBBLE, "--dport", str(port), "-j", "DROP")
    say("%s: port %d of every machine %s to Pebble" % (action, port, "closed" if action == "-I" else "open again"))


def dropped():
    total = 0
    for m in MACHINES:
        out = sh("docker", "exec", "%s-%s" % (PREFIX, m), "iptables", "-t", "raw", "-L", "PREROUTING", "-v", "-n", "-x")
        total += sum(int(line.split()[0]) for line in out.splitlines() if "DROP" in line and PEBBLE in line)
    return total


def main():
    before = authority()
    if before["accounts"] or before["pebble_accounts"] or before["domains"]:
        verdict("0", "FAIL", "state before the deploy: %d accounts, orders for %s" % (
            before["pebble_accounts"], sorted(before["domains"])))
    else:
        verdict("0", "PASS", "before the first deploy: 0 accounts and 0 orders at the authority, 3 new machines")
    point(D1, ["m1"])
    point(D2, ["m2"])
    point(D3, ["m3"])
    point(ALL, ["m1", "m2", "m3"])
    point(FIFTH, ["m1", "m2", "m3"])

    # (1) the probes run before the deploy answers, so that no time of theirs is missed.
    probe = Probe(FIRST)
    start = deploy(FIRST)
    probe.until(start, BOUND["1"])
    ok, text = probe.judge(start, BOUND["1"], FIRST)
    verdict("1", "PASS" if ok else "FAIL", text)
    say("waiting %d s for orders that come late" % SETTLE)
    time.sleep(SETTLE)
    log = authority()
    say("authority after (1): accounts %d, finalized %s" % (
        log["pebble_accounts"], {d: finalized(log, d) for d in FIRST}))
    early = (log["pebble_accounts"], {d: finalized(log, d) for d in FIRST})

    # (3) port 80 closed to the authority on all three machines.
    firewall("-I", 80)
    try:
        probe = Probe([FIFTH])
        start = deploy(FIRST + [FIFTH])
        probe.until(start, BOUND["3"])
        served, text = probe.judge(start, BOUND["3"], [FIFTH])
        log = authority()
        checks = log["domains"].get(FIFTH, {}).get("validations", [])
        by = {(v["type"], v["ok"]) for v in checks}
        alpn = ("tls-alpn-01", True) in by
        http80 = ("http-01", True) in by
        text += "; validations %s; packets from Pebble to port 80 dropped: %d" % (
            [(v["type"], "valid" if v["ok"] else "invalid") for v in checks], dropped())
        verdict("3", "PASS" if served and alpn and not http80 else "FAIL", text)
    finally:
        firewall("-D", 80)

    # (4) every domain that has a certificate by now, on every machine.
    answers, wrong = [], []
    for d in FIRST + [FIFTH]:
        for m, ip in MACHINES.items():
            try:
                status, location = redirect(d, ip)
            except (OSError, http.client.HTTPException) as e:
                status, location = None, type(e).__name__
            answers.append(status)
            if status != 308 or not (location or "").startswith("https://%s/" % d):
                wrong.append("%s on %s: %s %s" % (d, m, status, location))
    verdict("4", "FAIL" if wrong else "PASS", "%d of %d answers 308 to https://<domain>/%s" % (
        len(answers) - len(wrong), len(answers), "" if not wrong else "; " + "; ".join(wrong[:6])))

    # (5) a route for a name without a record, then the record.
    deploy(FIRST + [FIFTH, LATE])
    found = subprocess.run(["docker", "exec", PREFIX + "-m1", "getent", "hosts", LATE], capture_output=True,
                           timeout=30).returncode == 0
    say("the route of %s stands without a record for %d s (m1 resolves it: %s)" % (LATE, ABSENT, found))
    time.sleep(ABSENT)
    asked = len(authority()["domains"].get(LATE, {}).get("orders", []))
    probe = Probe([LATE])
    time.sleep(3)
    early_served = len(probe.first)
    start = time.time()
    point(LATE, ["m1", "m2", "m3"])
    probe.until(start, BOUND["5"])
    served, text = probe.judge(start, BOUND["5"], [LATE])
    if early_served:
        served, text = False, "served before the record existed; " + text
    verdict("5", "PASS" if served else "FAIL", "%s; orders while there was no record: %d" % (text, asked))

    # (2) at the end, so that it covers everything the cluster did.
    log = authority()
    counts = {d: finalized(log, d) for d in FIRST + [FIFTH, LATE]}
    orders = {d: len(log["domains"].get(d, {}).get("orders", [])) for d in counts}
    ok = (log["pebble_accounts"] == 1 and all(counts[d] == 1 for d in FIRST)
          and all(n <= 1 for n in counts.values()))  # whether five and late got one at all is (3) and (5)
    verdict("2", "PASS" if ok else "FAIL", "Pebble's log: %d account(s); finalized orders %s; all orders %s; "
            "after (1) alone: %d account(s), %s" % (log["pebble_accounts"], counts, orders, early[0], early[1]))


def found(name, value):
    """The smoke run: whether the observation found its field. What the field says is not judged."""
    ok = value not in (None, "", [], {}, 0, False)
    results[name] = "FOUND" if ok else "MISSING"
    say("%s %s: %s" % (results[name], name, value))


def smoke(version):
    """One small pass over every observation with names of its own. It is no part of the record."""
    one, two, none = ("%s.nca.test" % n for n in ("smoke", "smoke-closed", "smoke-absent"))
    before = authority()
    say("before any deploy: %d accounts, orders for %s" % (before["pebble_accounts"], sorted(before["domains"])))
    point(one, ["m2"])
    point(two, ["m1", "m2", "m3"])
    probe = Probe([one])
    start = deploy([one])
    probe.until(start, 60)
    say("first 200s: %s; last errors %s" % (
        {m: "%.1fs serial %s" % (t - start, s) for (_, m), (t, s) in probe.first.items()},
        {m: e for (_, m), e in probe.last_error.items() if (one, m) not in probe.first}))
    found("https-200-and-serial", sorted(m for _, m in probe.first))
    time.sleep(10)
    log = authority()
    found("pebble-accounts", log["pebble_accounts"])
    found("finalized-order", finalized(log, one))
    found("validation-with-port", [(v["type"], v["port"], v["ok"]) for v in
                                   log["domains"].get(one, {}).get("validations", [])])
    if version == "control":
        return
    answers = {}
    for m, ip in MACHINES.items():
        try:
            answers[m] = redirect(one, ip)
        except (OSError, http.client.HTTPException) as e:
            answers[m] = (None, type(e).__name__)
    found("redirect-status-and-location", answers)
    firewall("-I", 80)
    try:
        probe = Probe([two])
        start = deploy([one, two])
        probe.until(start, 60)
        say("with port 80 closed, first 200s: %s" % {m: "%.1fs" % (t - start) for (_, m), (t, _) in probe.first.items()})
        time.sleep(5)
        log = authority()
        found("dropped-packets", dropped())
        found("tls-alpn-validation", [(v["type"], v["ok"]) for v in
                                      log["domains"].get(two, {}).get("validations", [])])
    finally:
        firewall("-D", 80)
    say("a name without a record resolves on m1: %s" % (subprocess.run(
        ["docker", "exec", PREFIX + "-m1", "getent", "hosts", none], capture_output=True, timeout=30).returncode == 0))
    found("record-resolves-on-m1", sh("docker", "exec", PREFIX + "-m1", "getent", "hosts", one, check=False).strip())
    found("cert-list", " | ".join(sh("docker", "exec", PREFIX + "-m1", "nca", "cert", "list", check=False)
                                  .split("\n"))[:600])


if __name__ == "__main__" and sys.argv[2:3] == ["smoke"]:
    try:
        smoke("control" if E.get("SMOKE_OF") == "control" else "product")
    except Exception as e:
        results["smoke"] = "MISSING"
        say("the smoke run broke: %s: %s" % (type(e).__name__, str(e)[:800]))
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(results, f, sort_keys=True)
    subprocess.run([sys.executable, "-I", os.path.join(ACME, "acmelog.py"), os.path.join(WORK, "events.jsonl"),
                    os.path.join(WORK, "pebble.log")], timeout=60)
    sys.exit(0 if all(v == "FOUND" for v in results.values()) else 1)

if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # what broke is no answer about the product
        say("the check broke: %s: %s" % (type(e).__name__, str(e)[:800]))
    for s in ("0", "1", "2", "3", "4", "5"):
        if s not in results:
            verdict(s, "NOT OBSERVED", "the check did not get there")
    for n in notes[:30]:
        say("note: " + n)
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(results, f, sort_keys=True)
    try:
        subprocess.run([sys.executable, "-I", os.path.join(ACME, "acmelog.py"), os.path.join(WORK, "events.jsonl"),
                        os.path.join(WORK, "pebble.log")], timeout=60)
    except (OSError, subprocess.SubprocessError):
        pass
    sys.exit(0 if all(v == "PASS" for v in results.values()) else 1)
