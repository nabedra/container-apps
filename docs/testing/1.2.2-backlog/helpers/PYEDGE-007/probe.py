#!/usr/bin/env python3
"""The live daemon's own answers to raw POST /v3/deploy bodies, without the SDK's checks in between.

Run on the WSL host (needs LIVE_PREFIX and LIVE_SUBNET_PREFIX): python3 probe.py IMAGE OUT.json
Cases: the four entry sizes (the two accepted ones as dry_run previews, so that nothing is deployed), a label value
holding each class of control character, and NUL in an env value, a command item and a label value. The scripted
check replays the answers of the two refused sizes. The API key is read from the live work directory and is never printed.
"""
import http.client
import json
import ssl
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))
import corpus  # noqa: E402
import live  # noqa: E402
import endpoint  # noqa: E402

nca = endpoint.use_sdk()
IMAGE, OUT = sys.argv[1], sys.argv[2]
HOST = live.ip_of("m1")


def post(body):
    ctx = ssl.create_default_context(cadata=live.ca_pem())
    conn = http.client.HTTPSConnection(HOST, live.ADMIN_PORT, context=ctx, timeout=120)
    payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    conn.request("POST", "/v3/deploy", payload, {
        "Authorization": "Bearer " + live.api_key(), "X-NCA-API-Version": "3",
        "Content-Type": "application/json; charset=utf-8", "Idempotency-Key": uuid.uuid4().hex})
    response = conn.getresponse()
    data = response.read()
    conn.close()
    try:
        parsed = json.loads(data)
    except ValueError:
        parsed = {"unparsed_bytes": len(data)}
    return {"status": response.status, "request_id": response.getheader("X-Request-Id"),
            "content_type": response.getheader("Content-Type"), "body": parsed, "body_bytes": len(data),
            "request_bytes": len(payload)}


def spec(**fields):
    app = nca.App("edge007-probe", image=IMAGE, port=None, reserved_cpu=0.1, reserved_memory="64Mi",
                  max_memory="256Mi", stop_timeout="1s")
    out = app.to_dict()
    out.update(fields)
    return out


def body(spec_dict, dry_run=False):
    return {"resources": [{"kind": "app", "spec": spec_dict}], "refresh_images": False, "dry_run": dry_run, "adopt": []}


def short(answer):
    """Keeps a preview small: its changes and review token are not needed."""
    if answer["status"] < 300:
        data = answer["body"]
        answer["body"] = {"keys": sorted(data), "changes": [(c["action"], c["kind"], c["resource_id"]) for c in data.get("changes", [])]}
    return answer


results = []
for size in corpus.SIZES:
    value = corpus.value_for_entry("BIG", size)
    dry = size <= corpus.LIMIT
    answer = short(post(body(spec(env={"BIG": value}), dry_run=dry)))
    answer.update(case=f"env entry {size} bytes", entry_bytes=size, dry_run=dry, name="BIG")
    results.append(answer)
    print(size, "dry_run" if dry else "commit", answer["status"], json.dumps(answer["body"], ensure_ascii=True)[:300], flush=True)

controls = {"tab": "a\tb", "newline": "a\nb", "NEL U+0085": "a\u0085b", "DEL": "a\x7fb", "ESC": "a\x1bb",
            "NUL": "a\x00b"}
for name, text in controls.items():
    for field, make in (("label", lambda t: spec(labels={"edge": t})),
                        ("env", lambda t: spec(env={"E": t})),
                        ("command", lambda t: spec(command=["python3", t]))):
        answer = short(post(body(make(text), dry_run=True)))  # previews: nothing is deployed whatever the answer
        answer.update(case=f"{field} holding {name}", field=field, sample=name)
        results.append(answer)
        print(field, name, answer["status"], json.dumps(answer["body"], ensure_ascii=True)[:200], flush=True)

# a label value of 255 and 256 characters, and one holding U+2028 (not a control character), as previews
for name, text in (("255 characters", "\u00e9" * 255), ("256 characters", "\u00e9" * 256), ("U+2028", "a\u2028b")):
    answer = short(post(body(spec(labels={"edge": text}), dry_run=True)))
    answer.update(case=f"label {name}", field="label", sample=name)
    results.append(answer)
    print("label", name, answer["status"], json.dumps(answer["body"], ensure_ascii=True)[:200], flush=True)

Path(OUT).write_text(json.dumps(results, indent=1, ensure_ascii=True) + "\n")
