"""Keep the HTTP, deploy and status samples without client credentials or machine logs."""
import gzip
import json
from pathlib import Path
import sys

out = Path(sys.argv[1])
start = json.loads((out / "start.json").read_text())
machines = {row.split("\t")[1]: row.split("\t")[0] for row in (out / "machines.tsv").read_text().splitlines()}


def elapsed(row):
    return round(1000 * (row["mono"] - start["mono"]))


def rows(client):
    return sorted(map(json.loads, (out / f"{client}.jsonl").read_text().splitlines()), key=lambda x: x["mono"])


with gzip.open(out / "samples.tsv.gz", "wt", encoding="utf-8") as file:
    def emit(*values):
        print(*values, sep="\t", file=file)

    emit("client", "n", "ms_from_start", "ms", "http_status", "ok", "late_ms")
    for client in ("route", "pod"):
        for r in rows(client):
            emit(client, r["n"], elapsed(r), r["ms"], r["status"], int(r["ok"]), r["late_ms"])
    emit("client", "n", "ms_from_start", "deploy_ms", "deploy_ok", "ready_ms", "ready", "action", "app")
    for r in rows("deploy"):
        emit("deploy", r["n"], elapsed(r), r["deploy_ms"], int(r["deploy_ok"]), r.get("ready_ms"),
             int(r["ready"]), r.get("action"), r["app"])
    emit("client", "n", "ms_from_start", "ms", "ok", "state", "target", "machine/version/state")
    for r in rows("timeline"):
        if r["kind"] == "status":
            update = r.get("update", {})
            states = [f'{machines[m["machine_id"]]}/{m["version"]}/{m["state"]}' for m in update.get("machines", [])]
            emit("status", r["n"], elapsed(r), r["ms"], int(r["ok"]), update.get("state"),
                 update.get("target"), " ".join(sorted(states)))
