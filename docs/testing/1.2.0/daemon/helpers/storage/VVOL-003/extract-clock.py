#!/usr/bin/env python3
"""Validate the volume fixture logs and retain the structured, credential-free trace."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re


CONTROLS = {
    "match-volume": "late detach must leave current delete untouched",
    "drop-receipt": "terminal callback replay must return original outcome",
}


def load(path):
    log = path.read_text(encoding="utf-8")
    records = []
    for line in log.splitlines():
        if '{"case":' not in line:
            continue
        record = json.loads(line[line.index('{"case":'):])
        if isinstance(record, dict) and {"case", "clock_ms", "data"} <= record.keys():
            records.append(record)
    return log, records


def baseline(path):
    log, records = load(path)
    assert "test result: ok. 1 passed; 0 failed" in log
    counts = Counter(record["case"] for record in records)
    assert counts["natural publications across failover"] == 5
    assert counts["terminal replay after discarded HTTP reply"] == 6
    assert counts["identical replays leave state unchanged"] == 6
    assert counts["failure did not republish"] == 3
    assert counts["seeded order across leader loss"] == 20
    assert counts["designated job responder scope"] == counts["fixture complete"] == 1
    seeds = [record["data"]["seed"] for record in records
             if record["case"] == "seeded order across leader loss"]
    assert seeds == list(range(1, 21)), seeds
    binary = re.search(r"Running tests/v3_volume_callbacks\.rs \((.+)\)", log)
    assert binary, "Cargo did not identify the integration executable"
    with Path(binary[1]).open("rb") as stream:
        sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    return [{"case": "test executable", "sha256": sha256}, *records]


def negative(path, name):
    log, records = load(path)
    assert "test result: FAILED. 0 passed; 1 failed" in log, name
    assert CONTROLS[name] in log, f"{name} did not reach its intended assertion"
    markers = [record for record in records if record["case"] == "negative control injected"]
    assert len(markers) == 1
    if name == "drop-receipt":
        markers.append(next(record for record in records
                            if record["case"] == "terminal replay after discarded HTTP reply"))
        assert markers[-1]["data"]["receipt_persisted"] is False
        assert markers[-1]["data"]["http_statuses"] == [409] * 5
    else:
        assert re.search(r"left: Snapshot \{\s+inventory: None", log), "late detach did not advance delete"
        markers.append({"case": "volume disappeared after the remapped callback"})
    return [*markers, {"case": "negative control rejected", "control": name,
                        "assertion": CONTROLS[name]}]


def write(path, records):
    payload = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records)
    assert not re.search(r"(?:nca_v1|ncaj_|nca_tok_|Bearer\s|Authorization)", payload, re.I)
    path.write_text(payload, encoding="utf-8")
    print(f"{path.name}: {len(records)} records")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("match_volume", type=Path)
    parser.add_argument("drop_receipt", type=Path)
    args = parser.parse_args()
    assets = (Path(__file__).resolve().parents[3] / "evidence" / "storage" / "assets" / "VVOL-003")
    positive = baseline(args.baseline)
    controls = negative(args.match_volume, "match-volume") + negative(args.drop_receipt, "drop-receipt")
    write(assets / "clocked-replays.jsonl", positive)
    write(assets / "clocked-controls.jsonl", controls)


if __name__ == "__main__":
    main()
