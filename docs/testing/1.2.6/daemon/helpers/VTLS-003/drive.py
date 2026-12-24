#!/usr/bin/env python3
"""VTLS-003: make each cause, record what the cluster says, fix the cause. judge.py decides.

    drive.py product|control OUTDIR      run.sh has formed the cluster and started the fixtures

Every wait has a number from the record or the product, named where it is used.
"""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import steady  # noqa: E402

KIND, OUT = sys.argv[1], os.path.abspath(sys.argv[2])
PREFIX = os.environ["FIX_PREFIX"]
SUBNET = os.environ["FIX_SUBNET"]
ACME_SH = os.path.join(HERE, "..", "shared", "acme", "fixture.sh")
ACME_WORK = os.environ["ACME_WORK"]
RX = os.environ["VTLS_RX"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
ROOT_PEM = os.path.join(ACME_WORK, "issuer-root.pem")
IPS = {f"m{n}": f"{SUBNET}.{10 + n}" for n in (1, 2, 3)}
OUTSIDE = os.environ["VTLS_OUTSIDE_IP"]  # a web server that is no machine of the cluster, at a public address
NOBODY = f"{SUBNET}.49"  # nothing answers here
HOLDER = "vtls-holder"
WINDOW = 60  # s, the record's "within 60 s of the deploy"
LEDGER_MINUTES = float(os.environ.get("VTLS_LEDGER_MINUTES", "71"))  # the record counts 70
# How long to go on probing when no next_try is shown, and past a shown one, to say how late it was.
NO_NEXT_TRY = float(os.environ.get("VTLS_NO_NEXT_TRY", "420"))  # the first retry is after 5 min (plan)
LATE = 150
# A smoke run (aws.sh) makes some causes only, and does not wait for the next try of some.
CAUSES = os.environ.get("VTLS_CAUSES", "a,b,c,e,f,g,d").split(",")
NO_RECOVER = os.environ.get("VTLS_NO_RECOVER", "").split(",")

record = {"kind": KIND, "causes": {}, "events": [], "env": {}}


def note(text):
    print(f"{time.strftime('%H:%M:%S', time.gmtime())} {text}", flush=True)


def run(args, data=None, timeout=120):
    try:
        done = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    return done.returncode, done.stdout, done.stderr


def mx(machine, *args, data=None, timeout=120):
    return run(["docker", "exec", "-i", f"{PREFIX}-{machine}", *args], data, timeout)


def nca(*args, data=None, timeout=60):
    return mx("m1", "nca", *args, data=data, timeout=timeout)


def nca_json(*args):
    code, out, _ = nca("--json", *args)
    try:
        return json.loads(out) if code == 0 else None
    except ValueError:
        return None


def acme(function, *args):
    code, out, err = run(["bash", "-c", '. "$0"; "$@"', ACME_SH, function, *args], timeout=120)
    if code != 0 and function != "acme_trust_caddy":
        raise SystemExit(f"fixture: {function} {' '.join(args)} failed: {err[-300:]}")
    return code, out


def dns(name, *values, kind="A"):
    acme("acme_dns", name, kind, *values)


def deploy(*resources):
    code, out, err = nca("--json", "deploy", "-f", "-", data=json.dumps({"resources": list(resources)}))
    if code != 0:
        note(f"deploy refused: {err.strip()[:300]}")
    return code == 0


def app(ident, domain):
    return {"kind": "app", "spec": {
        "id": ident, "image": IMAGE, "routes": [domain], "reserved_cpu": 0.05, "reserved_memory": 33554432,
        "command": ["sh", "-c", "mkdir -p /w && echo ok >/w/index.html && exec httpd -f -p 8080 -h /w"]}}


def probe(domain, address):
    """One verified HTTPS request: (True, serial) or (False, why)."""
    try:
        status, _, serial = steady.request(address, 443, domain, steady.context_for(ROOT_PEM))
        return (True, serial) if status == 200 else (False, f"status {status}")
    except Exception as error:  # noqa: BLE001 - a record of what a visitor saw
        return False, f"{type(error).__name__}: {str(error)[:160]}"


def walk(node, domain):
    """The first object in a JSON answer that is about `domain` and has a reason."""
    if isinstance(node, dict):
        about = [node.get(k) for k in ("domain", "domains", "route", "routes", "name")]
        if "reason" in node and any(domain in str(a) for a in about if a):
            return node
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            found = walk(item, domain)
            if found:
                return found
    return None


def sample(ident, domain):
    status = nca_json("app", "status", ident) or {}
    mine = next((c for c in status.get("certificates") or []
                 if str(c.get("route", "")).split("/")[0] == domain), {})
    listed = walk(nca_json("cert", "list"), domain) or {}
    _, text, _ = nca("app", "status", ident)
    _, table, _ = nca("cert", "list")
    return {"t": round(time.time(), 3), "status_reason": mine.get("reason"), "status_state": mine.get("state"),
            "status_next_try": mine.get("next_try"), "list_reason": listed.get("reason"),
            "status_text": [line.strip()[:400] for line in text.splitlines() if domain in line or "reason" in line],
            "list_text": [line.strip()[:400] for line in table.splitlines() if domain in line]}


def watch(case, seconds):
    """Samples every 3 s until `seconds` after the deploy."""
    until = case["deployed_at"] + seconds
    while True:
        case["samples"].append(sample(case["app"], case["domain"]))
        if time.time() >= until:
            return
        time.sleep(3)


def start(letter, domain, address, **more):
    ident = f"t-{letter}"
    case = {"domain": domain, "app": ident, "address": address, "samples": [], **more}
    record["causes"][letter] = case
    case["deployed"] = deploy(app(ident, domain))
    case["deployed_at"] = round(time.time(), 3)
    record.setdefault("first_deploy", case["deployed_at"])
    note(f"({letter}) {domain} deployed: {case['deployed']}")
    return case


def recover(letter, case, address):
    """After the fix: probe until a valid certificate is served or the record's time is well over."""
    if KIND == "control" or letter in NO_RECOVER:
        return  # the control row is only about the reason
    case["fixed_at"] = round(time.time(), 3)
    latest = sample(case["app"], case["domain"])
    case["samples"].append(latest)
    case["shown_next_try"] = latest.get("status_next_try")
    if letter in ("c", "e", "f", "g"):
        shown = case["shown_next_try"]
        until = max(shown / 1000, case["fixed_at"]) + 60 + LATE if shown else case["fixed_at"] + NO_NEXT_TRY
    else:
        until = case["fixed_at"] + 60 + LATE
    note(f"({letter}) fixed; next_try shown {case['shown_next_try']}; probing for {until - time.time():.0f} s")
    wait_https(case, address, until)


def wait_https(case, address, until):
    last = 0.0
    while True:
        ok, what = probe(case["domain"], address)
        if ok:
            case["https_ok_at"], case["serial"] = round(time.time(), 3), what
            note(f"    {case['domain']}: valid certificate")
            return True
        case["https_error"] = what
        if time.time() >= until:
            note(f"    {case['domain']}: none; {what}")
            return False
        if time.time() - last > 20:  # what is shown while waiting, so a changed next_try is on record
            case["samples"].append(sample(case["app"], case["domain"]))
            last = time.time()
        time.sleep(2)


# ── the causes ──────────────────────────────────────────────────────────────────────────────────

def cause_a():
    case = start("a", "a.nca.test", IPS["m1"])  # no record at all
    watch(case, WINDOW + 3)
    dns(case["domain"], IPS["m1"])
    recover("a", case, IPS["m1"])


def cause_b():
    dns("b.nca.test", OUTSIDE)
    case = start("b", "b.nca.test", OUTSIDE)
    watch(case, WINDOW + 3)
    dns(case["domain"], IPS["m1"])
    recover("b", case, IPS["m1"])


def cause_c():
    for port in ("80", "443"):
        acme("acme_close_port", f"{PREFIX}-m2", port)
    dns("c.nca.test", IPS["m2"])
    case = start("c", "c.nca.test", IPS["m2"])
    watch(case, WINDOW + 3)
    for port in ("80", "443"):
        acme("acme_open_port", f"{PREFIX}-m2", port)
    recover("c", case, IPS["m2"])


def cause_e():
    dns("e.nca.test", IPS["m1"])
    dns("e.nca.test", '0 issue "another-authority.example"', kind="CAA")
    acme("acme_caa", "e.nca.test")
    case = start("e", "e.nca.test", IPS["m1"])
    watch(case, WINDOW + 3)
    acme("acme_clear", "e.nca.test")
    acme("acme_dns", "e.nca.test", "CAA")
    recover("e", case, IPS["m1"])


def cause_f():
    # A registered domain of its own: a limit on it makes every waiting name below it wait too.
    acme("acme_zone", "limited.test")
    dns("f.limited.test", IPS["m1"])
    acme("acme_ratelimit", "f.limited.test", "240")
    case = start("f", "f.limited.test", IPS["m1"], registered_domain="limited.test")
    watch(case, WINDOW + 3)
    acme("acme_clear", "f.limited.test")
    recover("f", case, IPS["m1"])


def cause_g():
    dns("g.nca.test", IPS["m1"])
    acme("acme_down")
    case = start("g", "g.nca.test", IPS["m1"])
    watch(case, WINDOW + 3)
    acme("acme_up")
    recover("g", case, IPS["m1"])


def holder(port, on):
    unit = f"{HOLDER}-{port}"
    if on:
        # openssl under a name of its own: it holds the port, and the machine can name it.
        mx("m3", "sh", "-c", f"cp /usr/bin/openssl /usr/local/bin/{HOLDER}")
        code, _, err = mx("m3", "systemd-run", "--unit", unit, f"/usr/local/bin/{HOLDER}",
                          "s_server", "-accept", str(port), "-nocert", "-www", "-quiet")
        time.sleep(2)
        _, table, _ = mx("m3", "ss", "-lntp", f"sport = :{port}")
        note(f"    holder on m3 port {port}: exit {code}, holds it: {HOLDER in table} {err.strip()[:120]}")
        record["env"].setdefault("holder_held", []).append([port, HOLDER in table])
    else:
        mx("m3", "systemctl", "stop", unit)


def ingress(on):
    ident = record["env"]["machines"]["m3"]["id"]
    code, _, err = nca("--json", "machine", "label", ident, "ingress=true" if on else "ingress-")
    if code != 0:
        note(f"label ingress on m3 refused: {err.strip()[:200]}")


def holds_port(port):
    _, table, _ = mx("m3", "ss", "-lntp", f"sport = :{port}")
    return [line for line in table.splitlines()[1:] if line.strip()]


def cause_d():
    ident = record["env"]["machines"]["m3"]["id"]
    # Only port 80 taken, from before the machine takes the ingress role.
    holder(80, True)
    ingress(True)
    until = time.time() + 45  # the daemon tries a taken port again every 15 s (design): three rounds
    while time.time() < until and not holds_port(443):
        time.sleep(3)
    note(f"    m3 listens on 443: {bool(holds_port(443))}")
    dns("d1.nca.test", IPS["m3"])
    first = start("d1", "d1.nca.test", IPS["m3"], machine_id=ident)
    wait_https(first, IPS["m3"], first["deployed_at"] + 90)
    until = time.time() + 30  # the machine reports what is wrong with its ingress when it next looks at it
    while True:
        said = []
        for label, args in (("machine get", ("nca", "--json", "machine", "get", ident)),
                            ("machines", ("nca", "machines")),
                            ("journal", ("journalctl", "-u", "nca*", "--no-pager", "-n", "3000"))):
            _, out, _ = mx("m1" if label != "journal" else "m3", *args)
            lines = [line.strip()[:300] for line in out.splitlines() if HOLDER in line]
            if lines:
                said.append(f"{label}: {lines[-1]}")
        if said or time.time() > until:
            break
        time.sleep(3)
    first["ingress_note"] = (nca_json("machine", "get", ident) or {}).get("ingress_note")
    first["machine_names_program"], first["machine_said"] = bool(said), "; ".join(said) or "nothing"
    # Both taken: give the role up, take 443 too, take the role again.
    ingress(False)
    until = time.time() + 60
    while time.time() < until and any(HOLDER not in line for line in holds_port(443)):
        time.sleep(3)
    holder(443, True)
    ingress(True)
    time.sleep(20)  # one round of the daemon's 15 s
    dns("d.nca.test", IPS["m3"])
    case = start("d", "d.nca.test", IPS["m3"], machine_id=ident)
    watch(case, WINDOW + 3)
    for port in (80, 443):
        holder(port, False)
    recover("d", case, IPS["m3"])


# ── the whole run ───────────────────────────────────────────────────────────────────────────────

def churn(stop):
    """Extra to the domain that is left alone: a record that keeps changing between two wrong
    answers asks for one try after another, and the limit has to hold then too."""
    values, n = [NOBODY, OUTSIDE], 0
    while not stop.wait(240):
        dns("churn.nca.test", values[n % 2])
        n += 1


def proves_receiver():
    """A signed test delivery arrives before any cause: a broken receiver must not read as a missing event."""
    until = time.time() + 60
    while time.time() < until:
        nca("webhook", "test", "vtls3")
        time.sleep(3)
        got = [json.loads(line) for line in open(f"{RX}/events.jsonl")] if os.path.exists(f"{RX}/events.jsonl") else []
        if any(d.get("signature_ok") for d in got):
            note("the event receiver got a signed test delivery")
            return
    raise SystemExit("the event receiver got no signed delivery in 60 s")


def setup():
    machines = {}
    for item in (nca_json("machines") or {}).get("items", []):
        address = str(item.get("address", "")).rsplit(":", 1)[0]
        name = next((m for m, ip in IPS.items() if ip == address), None)
        if name:
            machines[name] = {"id": item["id"], "ip": address}
    if len(machines) != 3:
        raise SystemExit(f"the cluster has {len(machines)} of 3 machines")
    code, out = run(["curl", "-sf", "-m", "10", "--cacert", f"{ACME_WORK}/ca.pem", "--resolve",
                     f"pebble:14000:{os.environ['ACME_GATE_IP']}", "https://pebble:14000/dir"])[:2]
    meta = json.loads(out).get("meta", {}) if code == 0 else {}
    record["env"].update(machines=machines, authority="pebble", outside_ip=OUTSIDE, holder_name=HOLDER,
                         caa_identities=meta.get("caaIdentities") or ["pebble"],
                         version=nca("version")[1].strip())
    note(f"cluster of 3: {record['env']['version']}; directory caaIdentities {meta.get('caaIdentities')}")
    code, _, err = nca("secret", "set", "vtls3-key", "--value-stdin", data=open(f"{RX}/secret").read().strip())
    webhook = {"kind": "webhook", "spec": {"id": "vtls3", "url": f"https://{SUBNET}.46:8443/",
                                           "events": ["certificate.*"], "secret": {"secret": "vtls3-key"}}}
    if code != 0 or not deploy(webhook):
        raise SystemExit(f"no webhook: {err.strip()[:200]}")
    proves_receiver()
    # The second app, with its certificate before any cause is made.
    dns("ok.nca.test", IPS["m1"])
    ok = start("ok", "ok.nca.test", IPS["m1"])
    record.pop("first_deploy")
    if KIND == "control" or os.environ.get("VTLS_OLD"):
        # 1.2.5 has no setting: its Caddy asks Let's Encrypt's name, which here is the fixture.
        for machine in ("m1", "m2"):
            for _ in range(20):
                if acme("acme_trust_caddy", f"{PREFIX}-{machine}")[0] == 0:
                    break
                time.sleep(3)
    if not wait_https(ok, IPS["m1"], time.time() + 180):
        note("the second app has no certificate; S will say so")


def steady_summary(path):
    lines = [json.loads(line) for line in open(path)] if os.path.exists(path) else []
    lines.sort(key=lambda e: e["t"])
    if not lines:
        return {}
    failed = [e for e in lines if not e["ok"]]
    gaps = [b["t"] - a["t"] for a, b in zip(lines, lines[1:])]
    return {"total": len(lines), "failed": len(failed), "first": lines[0]["t"], "last": lines[-1]["t"],
            "max_gap": round(max(gaps, default=0), 3), "slowest_ms": max(e["ms"] for e in lines),
            "serials": sorted({e["serial"] for e in lines if e.get("serial")}),
            "tls_failed": sum(str(e.get("error", "")).startswith(("SSL", "CertificateError")) for e in failed),
            "errors": sorted({e.get("error") or f"status {e.get('status')}" for e in failed})[:5]}


def finish(visitors):
    record["last_event"] = round(time.time(), 3)
    if visitors:
        visitors.send_signal(signal.SIGTERM)
        visitors.wait(30)
    record["steady"] = steady_summary(f"{OUT}/steady.jsonl")
    if os.path.exists(f"{RX}/events.jsonl"):
        record["events"] = [json.loads(line) for line in open(f"{RX}/events.jsonl")]
    record["api_events"] = (nca_json("events", "--types", "certificate.failed", "--limit", "1000") or {}).get("items")
    code, out = run(["bash", "-c", '. "$0"; acme_log --json', ACME_SH], timeout=120)[:2]
    record["authority_log_ok"] = code == 0
    if code == 0:
        log = json.loads(out)
        with open(f"{OUT}/authority.json", "w") as file:
            file.write(out)
        record["authority_failures"] = [{"domain": d, "t": v["t"]} for d, seen in log["domains"].items()
                                        for v in seen["validations"] if not v["ok"]]
    for machine in IPS:  # the product's own lines about certificates and ports, nothing else
        _, out, _ = mx(machine, "journalctl", "-u", "nca*", "--no-pager", "-o", "short-iso")
        keep = [x[:500] for x in out.splitlines() if re.search(r"(?i)certificat|acme|port |holder", x)]
        with open(f"{OUT}/{machine}.certificates.log", "w") as file:
            file.write("\n".join(keep[-2000:]) + "\n")
    with open(f"{OUT}/record.json", "w") as file:
        json.dump(record, file, indent=1)
    for letter, case in record["causes"].items():
        found = {k: next((s[k] for s in case.get("samples") or [] if s.get(k)), None)
                 for k in ("status_reason", "status_next_try", "list_reason", "list_text")}
        note(f"seen ({letter}): " + json.dumps(found)[:900]
             + (f" ingress_note={case['ingress_note']!r}" if "ingress_note" in case else ""))
    for delivery in record["events"]:
        if str((delivery.get("event") or {}).get("type")).startswith("certificate."):
            note(f"seen event: signed={delivery.get('signature_ok')} {json.dumps(delivery['event'])[:600]}")


def main():
    os.makedirs(OUT, exist_ok=True)
    setup()
    visitors = subprocess.Popen([sys.executable, "-I", f"{HERE}/steady.py", "--address", IPS["m1"], "--domain",
                                 "ok.nca.test", "--root", ROOT_PEM, "--out", f"{OUT}/steady.jsonl"])
    stop = threading.Event()
    try:
        time.sleep(2)  # the visitors are there before the first deploy of a cause
        stuck = None
        if KIND == "product":
            dns("stuck.nca.test", OUTSIDE)
            stuck = start("ledger", "stuck.nca.test", OUTSIDE)
            dns("churn.nca.test", OUTSIDE)
            start("churn", "churn.nca.test", OUTSIDE)
            threading.Thread(target=churn, args=(stop,), daemon=True).start()
        causes = {"a": cause_a, "b": cause_b, "c": cause_c}
        if KIND == "product":
            causes.update(e=cause_e, f=cause_f, g=cause_g, d=cause_d)
        for cause in [causes[letter] for letter in CAUSES if letter in causes]:
            try:
                cause()
            except Exception as error:  # noqa: BLE001 - one cause that breaks leaves the others
                note(f"{cause.__name__} broke: {type(error).__name__}: {error}")
        if stuck:
            end = stuck["deployed_at"] + LEDGER_MINUTES * 60
            note(f"waiting {max(0, end - time.time()):.0f} s: one domain is left failing for {LEDGER_MINUTES} min")
            while time.time() < end:
                stuck["samples"].append(sample(stuck["app"], stuck["domain"]))
                time.sleep(min(300, max(1, end - time.time())))
            stuck["observed_until"] = round(time.time(), 3)
            stuck["samples"].append(sample(stuck["app"], stuck["domain"]))
    finally:
        stop.set()
        finish(visitors)


if __name__ == "__main__":
    main()
