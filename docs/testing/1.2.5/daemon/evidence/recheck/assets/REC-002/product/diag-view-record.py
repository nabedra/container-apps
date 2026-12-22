# Diagnosis of the failed "cached view body" checks of the product run (step 2): which fields of the
# view's `record` differ. Reads the view from the machines of the still-running cluster and the hashes
# of the earlier readings in results.json; it restores candidate old values and compares hashes.
import copy, hashlib, json, subprocess, sys
res = json.load(open(sys.argv[1]))
def digest(v): return hashlib.sha256(json.dumps(v, sort_keys=True, default=str).encode()).hexdigest()
for m in ("m1", "m2", "m3"):
    body = subprocess.run(["docker", "exec", f"nca-o7-{m}", "sh", "-c",
        "sqlite3 -cmd '.timeout 10000' -readonly /var/lib/nca/local.db 'select body from view'"], capture_output=True, text=True, check=True).stdout
    record = json.loads(body)["record"]
    before = res["snapshots"]["s2-before"]["machines"][m]["view"]["body_sha256_by_part"]["record"]
    after = res["snapshots"]["s2-after"]["machines"][m]["view"]["body_sha256_by_part"]["record"]
    print(m, "record keys", sorted(record), "changed_at now", record["changed_at"], "daemon_version now", record["info"]["daemon_version"])
    print(m, "  the record read now equals the one of the reading after step 2:", digest(record) == after)
    hits = []
    for at in range(0, record["changed_at"] + 1):
        old = copy.deepcopy(record); old["info"]["daemon_version"] = "1.2.5"; old["changed_at"] = at
        if digest(old) == before:
            hits.append(at)
    print(m, "  reading before step 2 = record now with daemon_version 1.2.5 and changed_at =", hits or "no value matches")
    log = res["snapshots"]["s2-before"]["machines"][m]["log"]
    print(m, "  log before step 2 ends at index", log[-1][0], "; after", res["snapshots"]["s2-after"]["machines"][m]["log"][-1][0])
