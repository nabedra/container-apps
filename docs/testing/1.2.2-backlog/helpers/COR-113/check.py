#!/usr/bin/env python3
"""COR-113 judge: reads the raw data run.py collected and checks each sentence of the criteria.

    check.py OUTDIR            exit 0 when every required check holds, 1 otherwise; writes OUTDIR/results.json

The checks are fixed here before any run. Required checks are the sentences of the record
(1: webhook created and listed on machine 2; 2: stopping, started, ready from machine 2 in that order after
`nca stop` and `nca start`; 3: 0 events from machine 3 for 60 s after its start; 4: not listed on machine 1,
listed on machine 2) plus, from the brief, each machine's own webhook receiving only its own events and the
webhook surviving its machine's restart. Timings are reported, not judged.
"""

import base64
import json
import re
import sys
from pathlib import Path

OUT = Path(sys.argv[1])
EVENTS = {"daemon.started", "daemon.ready", "daemon.stopping"}
ORDER = ["daemon.stopping", "daemon.started", "daemon.ready"]
MID = {"m2": "0000000000000002", "m3": "0000000000000003"}
IP_END = {"m2": ".12", "m3": ".13"}
NAME = {"m2": "cor113-m2", "m3": "cor113-m3"}

timeline = [json.loads(line) for line in (OUT / "timeline.jsonl").read_text().splitlines() if line.strip()]
cli = {}
for p in sorted((OUT / "cli").glob("[0-9]*.json")):
    row = json.loads(p.read_text())
    cli[(row["label"], row["machine"])] = row
rows = [json.loads(line) for line in (OUT / "deliveries.jsonl").read_text().splitlines() if line.strip()]
log = {}
for m in ("m2", "m3"):
    items = json.loads((OUT / f"events-{m}.json").read_text())["items"]
    log[m] = {e["id"]: e for e in items}


def mark(name: str, **want) -> dict:
    for t in timeline:
        if t["mark"] == name and all(t.get(k) == v for k, v in want.items()):
            return t
    raise KeyError(name)


def snap(label: str) -> int:
    return mark("snapshot", label=label)["t_ms"]


def parse(row: dict) -> dict:
    body = base64.b64decode(row["body_b64"])
    try:
        arr = json.loads(body)
    except ValueError:
        arr = None
    ev = arr[0] if isinstance(arr, list) and len(arr) == 1 and isinstance(arr[0], dict) else {}
    hdr = {k.lower(): v for k, v in row["headers"]}
    return {
        "arrived_ms": row["received_at_ms"], "path": row["path"], "ip": row["client_ip"],
        "array_len": len(arr) if isinstance(arr, list) else None,
        "type": ev.get("type"), "seq": ev.get("seq"), "id": ev.get("id"), "cursor": ev.get("cursor"),
        "ts": ev.get("ts"), "timestamp": ev.get("timestamp"), "data": ev.get("data"),
        "machine": (ev.get("data") or {}).get("machine"),
        "sig_ok": row["signature"]["ok"], "sig_present": row["signature"]["present"],
        "sig_t_ms": row["signature"]["t_ms"], "event_id_header": hdr.get("x-nca-event-id"),
        "content_type": hdr.get("content-type"), "user_agent": hdr.get("user-agent"),
    }


D = [parse(r) for r in rows]


def window(lo: int, hi: int) -> list[dict]:
    return [d for d in D if lo < d["arrived_ms"] <= hi]


def names_of(label: str, machine: str, kind: str) -> list[str] | None:
    r = cli.get((f"{label}-{kind}", machine))
    if r is None or r["rc"] != 0:
        return None
    try:
        v = json.loads(r["stdout"])
    except ValueError:
        return None
    items = v["items"] if isinstance(v, dict) else v
    return [i.get("name") or i.get("id") for i in items]


checks = []


def add(cid: str, sentence: str, ok: bool, detail, required: bool = True) -> None:
    checks.append({"id": cid, "required": required, "ok": bool(ok), "sentence": sentence, "detail": detail})


def own_events(win: list[dict], who: str, count: int = 3) -> tuple[bool, dict]:
    """Exactly `count` deliveries, all on the machine's path, in the order stopping, started, ready."""
    mine = [d for d in win if d["path"] == f"/{who}"]
    types = [d["type"] for d in sorted(mine, key=lambda d: d["arrived_ms"])]
    seqs = [d["seq"] for d in sorted(mine, key=lambda d: d["arrived_ms"])]
    detail = {
        "deliveries_in_window": len(win), "on_path": len(mine), "arrival_order_types": types, "seqs": seqs,
        "machines_in_data": sorted({str(d["machine"]) for d in mine}), "source_ips": sorted({d["ip"] for d in mine}),
        "signatures_ok": [d["sig_ok"] for d in mine], "event_id_header_equals_seq": [d["event_id_header"] == str(d["seq"]) for d in mine],
        "array_lengths": [d["array_len"] for d in mine],
    }
    ok = len(win) == count and len(mine) == count and types == ORDER
    ok = ok and seqs == list(range(seqs[0], seqs[0] + count))
    ok = ok and all(d["machine"] == MID[who] for d in mine) and all(d["ip"].endswith(IP_END[who]) for d in mine)
    ok = ok and all(d["sig_ok"] for d in mine) and all(d["event_id_header"] == str(d["seq"]) for d in mine)
    ok = ok and all(d["array_len"] == 1 for d in mine)
    return ok, detail


def timing(win: list[dict], who: str, tag: str) -> dict:
    stop_b, stop_e = mark(f"{tag}.stop_begin")["t_ms"], mark(f"{tag}.stop_end")["t_ms"]
    start_b, start_e = mark(f"{tag}.start_begin")["t_ms"], mark(f"{tag}.start_end")["t_ms"]
    up = mark(f"{tag}.socket_up")["t_ms"]
    out = {"stop_begin_to_stop_end_ms": stop_e - stop_b, "start_begin_to_socket_up_ms": up - start_b}
    for d in sorted((x for x in win if x["path"] == f"/{who}"), key=lambda x: x["arrived_ms"]):
        out[d["type"]] = {
            "seq": d["seq"], "event_ts_minus_stop_begin_ms": d["ts"] - stop_b, "arrived_minus_stop_begin_ms": d["arrived_ms"] - stop_b,
            "arrived_minus_stop_end_ms": d["arrived_ms"] - stop_e, "arrived_minus_start_begin_ms": d["arrived_ms"] - start_b,
            "arrived_minus_socket_up_ms": d["arrived_ms"] - up, "arrived_minus_event_ts_ms": d["arrived_ms"] - d["ts"],
            "arrived_before_daemon_exit": d["arrived_ms"] <= stop_e,
        }
    return out


# 1. created on machine 2 and listed there
c = cli[("create-cor113-m2", "m2")]
l1 = names_of("L1-created", "m2", "local-webhook-list")
add("C1", "nca local-webhook create on machine 2 succeeds and the machine's own list shows the webhook", c["rc"] == 0 and l1 is not None and NAME["m2"] in l1,
    {"create_rc": c["rc"], "create_stdout": c["stdout"][:300], "local_list_m2": l1})

# 2. the record's central sentence
t_create = mark("create", machine="m2")["t_ms"]
wA2 = window(t_create, snap("A2.end"))
ok, detail = own_events(wA2, "m2")
detail["timing"] = timing(wA2, "m2", "A2")
detail["while_down_snapshot"] = mark("snapshot", label="A2.while_down")["deliveries"]
detail["after_create_snapshot"] = mark("snapshot", label="A1.after_create")["deliveries"]
add("C2", "the receiver gets daemon.stopping, daemon.started, daemon.ready from machine 2 in that order after nca stop and nca start", ok, detail)

# 3. nothing from machine 3 for 60 s after its start
wA3 = window(snap("A2.end"), snap("A3.end"))
up3 = mark("A3.socket_up")["t_ms"]
detail = {"deliveries_in_window": len(wA3), "seconds_between_socket_up_and_snapshot": (snap("A3.end") - up3) / 1000,
          "from_machine_3": [d for d in D if d["machine"] == MID["m3"] and d["arrived_ms"] <= snap("A3.end")].__len__(),
          "from_source_ip_13": len([d for d in wA3 if d["ip"].endswith(".13")])}
add("C3", "0 events from machine 3 (machine 3 stopped and started, 60 s watched after its start)",
    len(wA3) == 0 and detail["from_machine_3"] == 0 and detail["seconds_between_socket_up_and_snapshot"] >= 60, detail)

# 4. lists
ok4a, ok4b, ok4c, d4 = True, True, True, {}
for label in ("L1-created", "L2-after-m2", "L3-after-m3", "L4-m3-created", "L5-end"):
    n = {(m, k): names_of(label, m, k) for m in ("m1", "m2", "m3") for k in ("local-webhook-list", "webhook-list")}
    d4[label] = {f"{m} {k}": v for (m, k), v in n.items()}
    ok4a &= all(n[("m1", k)] is not None and NAME["m2"] not in n[("m1", k)] and NAME["m3"] not in n[("m1", k)] for k in ("local-webhook-list", "webhook-list"))
    ok4b &= n[("m2", "local-webhook-list")] is not None and NAME["m2"] in n[("m2", "local-webhook-list")]
    ok4c &= n[("m3", "local-webhook-list")] is not None and NAME["m2"] not in n[("m3", "local-webhook-list")]
add("C4a", "the list on machine 1 (daemon-local list and cluster `nca webhook list`) does not show either daemon webhook, at 5 points of the run", ok4a, d4)
add("C4b", "the daemon-local list on machine 2 shows its webhook at every point, before and after each restart of machine 2", ok4b, d4)
add("C4c", "the daemon-local list on machine 3 never shows machine 2's webhook", ok4c, d4)

# 5. machine 3 with its own webhook
t_m3 = mark("create", machine="m3")["t_ms"]
wB1 = window(snap("A3.end"), snap("B1.end"))
ok, detail = own_events(wB1, "m3")
detail["timing"] = timing(wB1, "m3", "B1")
add("C5", "with its own daemon webhook, machine 3's restart delivers its stopping, started, ready in order and nothing reaches machine 2's hook", ok, detail)
wB2 = window(snap("B1.end"), snap("B2.end"))
ok, detail = own_events(wB2, "m2")
detail["timing"] = timing(wB2, "m2", "B2")
add("C6", "machine 2's second restart delivers 3 more events to machine 2's hook and none to machine 3's", ok, detail)
l5 = {m: names_of("L5-end", m, "local-webhook-list") for m in ("m1", "m2", "m3")}
add("C7", "both daemon webhooks are still listed by their own machine after their machine restarted", l5["m2"] == [NAME["m2"]] and l5["m3"] == [NAME["m3"]], l5)

# 8. what was delivered is what the machine's own log holds
bad = []
for d in D:
    who = d["path"].lstrip("/")
    e = log.get(who, {}).get(d["id"])
    if e is None or e["type"] != d["type"] or e["timestamp"] != d["ts"] or e["timestamp"] != d["timestamp"] or e["data"] != d["data"] or d["cursor"] != d["seq"] or d["seq"] != d["id"]:
        bad.append({"path": d["path"], "id": d["id"], "log": e})
add("C8", "every delivered event equals the entry of the same id in the log of the machine it came from (type, time, data)", not bad and len(D) > 0, {"deliveries": len(D), "mismatches": bad})
add("C9", "every delivery is on a known path and carries a valid signature", all(d["sig_ok"] and d["path"] in ("/m2", "/m3") for d in D), {"deliveries": len(D), "unsigned_or_wrong": [d["path"] for d in D if not d["sig_ok"]]})
add("I1", "informational: arrival order and the events' own times", True, [
    {"arrived_ms": d["arrived_ms"], "path": d["path"], "ip": d["ip"], "type": d["type"], "seq": d["seq"], "event_ts_ms": d["ts"], "lag_ms": d["arrived_ms"] - d["ts"]}
    for d in sorted(D, key=lambda x: x["arrived_ms"])], required=False)

res = {"checks": checks, "deliveries": len(D), "all_required_ok": all(c["ok"] for c in checks if c["required"])}
(OUT / "results.json").write_text(json.dumps(res, indent=1))
for c in checks:
    print(("PASS " if c["ok"] else "FAIL ") + c["id"] + ("" if c["required"] else " (info)") + "  " + c["sentence"])
print("ALL REQUIRED OK" if res["all_required_ok"] else "REQUIRED CHECK FAILED")
sys.exit(0 if res["all_required_ok"] else 1)
