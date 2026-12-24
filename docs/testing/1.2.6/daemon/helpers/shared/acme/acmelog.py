#!/usr/bin/env python3
"""The authority's log per domain: accounts, orders, finalized orders, validations. `--json` for scripts.

Usage: acmelog.py EVENTS.jsonl PEBBLE.log [--json]. PEBBLE.log is `docker logs -t` or `docker logs`."""
import datetime, json, re, sys

PORT = {"http-01": 80, "tls-alpn-01": 443}
STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z ")
ISSUED = re.compile(r'Issued certificate serial (\w+) for order (\S+)')
CHECKED = re.compile(r'authz \S+ set (VALID|INVALID) by (?:completed )?challenge (\S+)')


def clock(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]


def stamp(line):
    m = STAMP.match(line)
    if not m:
        return None
    base = datetime.datetime.strptime(m[1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    return base.timestamp() + float(m[2] or 0)


def read(events_path, pebble_path):
    accounts, domains, challenges, orders = [], {}, {}, {}

    def of(name):
        return domains.setdefault(name, {"accounts": [], "orders": [], "finalized": [], "validations": [],
                                         "refused": [], "certificates": [], "ari": [], "errors": []})

    for line in open(events_path):
        e = json.loads(line)
        kind, name = e["kind"], e.get("domain")
        if kind == "account_new":
            accounts.append({"t": e["t"], "account": e["account"]})
        if not name:
            continue
        d = of(name)
        if kind == "order":
            oid = e["order"].rsplit("/", 1)[-1]
            orders[oid] = name
            d["orders"].append({"t": e["t"], "order": oid, "account": e["account"], "replaces": e.get("replaces")})
            if e["account"] not in d["accounts"]:
                d["accounts"].append(e["account"])
        elif kind == "challenge_asked" and e.get("chall"):
            challenges[e["chall"]] = (name, e["type"], e["t"])
        elif kind == "validation":  # made by the gate (caa)
            d["validations"].append({"t": e["t"], "type": e["type"], "port": PORT.get(e["type"]),
                                     "ok": e["ok"], "error": e.get("error")})
        elif kind == "order_refused":
            d["refused"].append({"t": e["t"], "error": e["error"], "retry_after": e.get("retry_after")})
        elif kind == "certificate":
            d["certificates"].append({"t": e["t"], "serial": e["serial"]})
        elif kind == "ari":
            d["ari"].append({"t": e["t"], "serial": e["serial"], "status": e["status"], "window": e["window"]})
        elif kind in ("authz_invalid", "error"):
            d["errors"].append({"t": e["t"], "type": e.get("type"), "detail": e.get("detail")})
    for line in open(pebble_path, errors="replace"):
        m = ISSUED.search(line)
        if m and m[2] in orders:
            of(orders[m[2]])["finalized"].append({"t": stamp(line), "order": m[2], "serial": m[1]})
        m = CHECKED.search(line)
        if m and m[2] in challenges:
            name, ctype, asked = challenges[m[2]]
            of(name)["validations"].append({"t": stamp(line) or asked, "type": ctype, "port": PORT.get(ctype),
                                            "ok": m[1] == "VALID", "error": None})
    for d in domains.values():
        d["validations"].sort(key=lambda v: v["t"])
    return {"accounts": accounts, "domains": domains}


def main():
    log = read(sys.argv[1], sys.argv[2])
    if "--json" in sys.argv[3:]:
        return print(json.dumps(log, indent=1, sort_keys=True))
    print("accounts created: %d" % len(log["accounts"]))
    for a in log["accounts"]:
        print("  %s %s" % (clock(a["t"]), a["account"]))
    for name, d in sorted(log["domains"].items()):
        passed = sum(v["ok"] for v in d["validations"])
        print("%s: %d orders, %d finalized, validations %d passed %d failed, %d refused" % (
            name, len(d["orders"]), len(d["finalized"]), passed, len(d["validations"]) - passed, len(d["refused"])))
        for o in d["orders"]:
            print("  %s order %s account %s%s" % (clock(o["t"]), o["order"][:8], o["account"][:8],
                                                  " replaces " + o["replaces"] if o["replaces"] else ""))
        for v in d["validations"]:
            print("  %s %s port %s %s %s" % (clock(v["t"]), v["type"], v["port"], "VALID" if v["ok"] else "INVALID",
                                             v["error"] or ""))
        for f in d["finalized"]:
            print("  %s issued serial %s" % (clock(f["t"] or 0), f["serial"]))
        for e in d["errors"][-3:]:
            print("  %s error %s %s" % (clock(e["t"]), e["type"], (e["detail"] or "")[:160]))


if __name__ == "__main__":
    main()
