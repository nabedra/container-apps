#!/usr/bin/env python3
"""COR-310 fixture (f), diagnosis after the counted runs: the same seeds and checks without the precheck that offered
the image to an amd64 machine first. See f_expectations.md, "Diagnosis".

    python3 f_diagnose.py --out DIR

One cluster: the image as the counted runs pushed it (`c47r2:arm`, an OCI manifest) for seeds 1 to 3, then the same
config and layers as a Docker schema 2 manifest (`c47r2:arm-s2`) for seeds 1 to 20.
"""
import argparse
import gzip
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "COR-047"))
import f_check as F  # noqa: E402
import images  # noqa: E402

C = F.C
PLAN = [("arm", range(1, 4)), ("arm-s2", range(1, 21))]


def registry_base():
    port = images.sh("docker", "port", f"{C.live.PREFIX}-registry", "5000/tcp").split()[0]
    return f"http://{port}"


def push_schema2():
    base = registry_base()
    raw, _, _ = images.get_manifest(base, "arm")
    doc = json.loads(raw)
    doc["mediaType"] = images.DOCKER_MANIFEST
    doc["config"]["mediaType"] = "application/vnd.docker.container.image.v1+json"
    for layer in doc["layers"]:
        layer["mediaType"] = "application/vnd.docker.image.rootfs.diff.tar.gzip"
    doc.pop("annotations", None)
    images.put_manifest(base, "arm-s2", json.dumps(doc, separators=(",", ":")).encode(), images.DOCKER_MANIFEST)


def registry_answer(tag):
    """What a controller's Docker answers the daemon about the image's platforms."""
    out = C.live.mx("m1", "curl", "-s", "--unix-socket", "/var/run/docker.sock",
                    f"http://localhost/distribution/{C.live.SUBNET}.29:5000/live/c47r2:{tag}/json")
    d = json.loads(out)
    return {"media_type": d["Descriptor"]["mediaType"], "digest": d["Descriptor"]["digest"],
            "platforms": d.get("Platforms")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    C.OUT = Path(args.out)
    C.OUT.mkdir(parents=True, exist_ok=True)
    C.uptime("start")
    C.set_zones(F.ZONES)
    C.init()
    C.join("m2", "controller")
    C.join("m3", "controller")
    for m in F.AMD:
        C.join(m, "worker")
    endpoint = f"https://{C.live.ip_of('m1')}:7400"
    C.CLIENT = F.Cluster(endpoint, api_key=C.live.api_key())
    C.wait_members(F.ZONES)
    C.label_all()
    status = C.wait_for("three voters", lambda: (lambda s: len(s["voter_ids"]) == 3 and s)(
        C.nca("m1", "cluster", "status")), 120, 1.0)
    C.META["voters"] = sorted(C.NAMES.get(i, str(i)) for i in status["voter_ids"])
    push_schema2()
    answers = {tag: registry_answer(tag) for tag, _ in PLAN}
    for tag, answer in answers.items():
        C.say(f"registry answer for c47r2:{tag}: {json.dumps(answer)}")
    C.SAMPLER = C.Sampler(F.Cluster(endpoint, api_key=C.live.api_key()))
    C.SAMPLER.start()
    rows = []
    try:
        for tag, seeds in PLAN:
            F.ARM_IMG = f"{C.live.SUBNET}.29:5000/live/c47r2:{tag}"
            for seed in seeds:
                try:
                    rows.append({"form": tag, **F.run_seed(seed)})
                    with open(C.OUT / "seeds.jsonl", "a") as f:
                        f.write(json.dumps(rows[-1]) + "\n")
                except Exception as error:  # noqa: BLE001 - recorded, the seed counts as not holding
                    C.say(f"form {tag} seed {seed}: ERROR {error!r}"[:600])
                    C.META["errors"].append({"form": tag, "seed": seed, "error": repr(error)[:600]})
                    if len(C.META["errors"]) > 2:
                        raise
    finally:
        C.uptime("end")
        C.SAMPLER.close()
        C.poll_events()
        with gzip.open(C.OUT / "events.jsonl.gz", "wt") as f:
            for event in C.idle_events():
                f.write(json.dumps({**event, "machine": C.NAMES.get(event["data"]["machine_id"], "?")}) + "\n")
        refusals = {m: C.live.mx(m, "sh", "-c", "journalctl -u nca --no-pager | grep -c 'image platform' || true").strip()
                    for m in F.AMD}
        C.META.update(samples=C.SAMPLER.count, registry_answers=answers, refusals_on_amd64_workers=refusals)
        (C.OUT / "meta.json").write_text(json.dumps(C.META, indent=1))
        lines = [f"registry answer c47r2:{t}: {a['media_type']} platforms {a['platforms']}" for t, a in answers.items()]
        good = True
        for tag, seeds in PLAN:
            for name in F.CHECKS:
                n = sum(bool(r["checks"][name]) for r in rows if r["form"] == tag)
                holds = n == len(seeds)
                good = good and holds
                lines.append(f"form {tag} CHECK {name}: {n} of {len(seeds)} seeds: {'HOLDS' if holds else 'DOES NOT HOLD'}")
        lines.append(f"refusals in the journals of the amd64 workers: {refusals}; samples {C.SAMPLER.count}; election "
                     f"retries {len(C.META['retries'])}; errors {len(C.META['errors'])}")
        (C.OUT / "checks.txt").write_text("\n".join(lines) + "\n")
        print("\n".join(lines), flush=True)
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
