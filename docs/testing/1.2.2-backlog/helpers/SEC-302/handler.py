"""SEC-302, the pod side (baked into the handler image as /handler.py, next to the SDK that builds the deploy body).

Environment: SEC302_CAPTURE (the receiver's plain HTTP endpoint inside the cluster's Docker network), SEC302_PROBE_IMAGE.

What it does, in order:
 1. GET <capture>/plan?type=<event type>  -> the mode of this attempt: ok | hold-ok | hold-fail | hang.
 2. No NCA_API_KEY in the environment (an ordinary job): the two read-scope calls without any key (SEC302_ENDPOINT, second attempt), then POST /nokey with the NCA_ names (never values) and their statuses, exit 0.
 3. POST /key with the key (the receiver keeps it in a file of the client container; the answer is the sequence number n).
 4. Two calls with its own key, raw HTTPS, the cluster CA taken from the key's own metadata:
      capacity.needed / machine.* / volume.*: POST /v3/machines:invite (worker), POST /v3/deploy (an app with scale 0).
      any other event with a key:             GET /v3/apps, POST /v3/machines:invite.
    The statuses and the first 200 bytes of each answer go to POST /status (JSON) and to stdout as `SEC302-STATUS ...`.
 5. By mode: hold-ok / hold-fail: poll GET /release?n=<n> every 0.3 s until "go", then exit 0 / 1; hang: sleep; ok: exit 0.
The key is never printed.
"""
import base64
import http.client
import json
import os
import socket
import ssl
import sys
import time
import urllib.parse
import urllib.request
import uuid

capture = os.environ["SEC302_CAPTURE"].rstrip("/")
event = json.loads(os.environ["NCA_EVENT"])
etype = str(event.get("type"))
print(f"SEC302-EVENT type={etype} id={event.get('id')}", flush=True)
print("SEC302-ENV " + " ".join(sorted(n for n in os.environ if n.startswith("NCA_"))), flush=True)


def cap(method, path, data=b"", headers=None, timeout=10):
    request = urllib.request.Request(capture + path, data=data if method == "POST" else None, method=method, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as answer:
        return answer.status, answer.read().decode()


try:
    mode = cap("GET", "/plan?type=" + urllib.parse.quote(etype))[1].strip()
    key = os.environ.get("NCA_API_KEY")
    if not key:
        unkeyed = []
        endpoint = os.environ.get("SEC302_ENDPOINT")
        if endpoint:  # the same two calls as with a key, without any Authorization header (the cluster CA is not known here: certificate not verified)
            host, _, port = endpoint.split("://", 1)[1].partition(":")
            insecure = ssl.create_default_context()
            insecure.check_hostname, insecure.verify_mode = False, ssl.CERT_NONE
            for method, path, body in (("GET", "/v3/apps", None),
                                       ("POST", "/v3/machines:invite", {"role": "worker", "labels": {}, "expires_in": 1800000, "max_uses": 1})):
                connection = http.client.HTTPSConnection(host, int(port or 7400), context=insecure, timeout=30)
                try:
                    headers = {"X-NCA-API-Version": "3"}
                    data = None
                    if body is not None:
                        data = json.dumps(body).encode()
                        headers["Content-Type"] = "application/json"
                        headers["Idempotency-Key"] = str(uuid.uuid4())
                    connection.request(method, path, body=data, headers=headers)
                    answer = connection.getresponse()
                    unkeyed.append({"method": method, "path": path, "status": answer.status, "body": answer.read().decode("utf-8", "replace")[:200]})
                finally:
                    connection.close()
        cap("POST", "/nokey", json.dumps({"type": etype, "event_id": event.get("id"), "env": sorted(n for n in os.environ if n.startswith("NCA_")), "unkeyed": unkeyed}).encode())
        print("SEC302-NOKEY", flush=True)
        sys.exit(0)
    _, number = cap("POST", "/key", key.encode(), {"X-Type": etype, "X-Event": str(event.get("id")), "X-Mode": mode, "X-Host": socket.gethostname()})
    n = int(number)
    endpoint = os.environ["NCA_ENDPOINT"]
    meta = key.split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    ca = meta["ca_certificate"].strip()
    if not ca.startswith("-----BEGIN"):
        ca = "-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(base64.b64decode(ca)).decode() + "-----END CERTIFICATE-----\n"
    context = ssl.create_default_context(cadata=ca)
    host, _, port = endpoint.split("://", 1)[1].partition(":")

    def call(method, path, body=None):
        connection = http.client.HTTPSConnection(host, int(port or 7400), context=context, timeout=30)
        try:
            headers = {"Authorization": "Bearer " + key, "X-NCA-API-Version": "3"}
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
                headers["Idempotency-Key"] = str(uuid.uuid4())
            connection.request(method, path, body=data, headers=headers)
            answer = connection.getresponse()
            text = answer.read().decode("utf-8", "replace")
            if answer.status >= 300:
                shown = text[:200]
            else:  # a 2xx answer of an invite carries the join token: only the names of its fields are reported
                try:
                    shown = "fields: " + ",".join(sorted(json.loads(text)))
                except (ValueError, TypeError):
                    shown = "(not JSON)"
            return {"method": method, "path": path, "status": answer.status, "body": shown}
        finally:
            connection.close()

    invite = ("POST", "/v3/machines:invite", {"role": "worker", "labels": {}, "expires_in": 1800000, "max_uses": 1})
    if etype.split(".")[0] in ("capacity", "machine", "volume"):
        from nabedra_container_apps import App

        spec = App("sec302-probe", image=os.environ["SEC302_PROBE_IMAGE"], command=["sleep", "3600"], port=None, scale=0, reserved_cpu=0.05, reserved_memory="16Mi").to_dict()
        calls = [invite, ("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}], "refresh_images": False, "dry_run": False, "adopt": []})]
    else:
        calls = [("GET", "/v3/apps", None), invite]
    results = [call(*c) for c in calls]
    cap("POST", "/status", json.dumps({"n": n, "type": etype, "event_id": event.get("id"), "mode": mode, "host": socket.gethostname(), "calls": results}).encode())
    print("SEC302-STATUS " + " ".join(f"{r['method']} {r['path']}={r['status']}" for r in results), flush=True)
    if mode in ("hold-ok", "hold-fail"):
        end = time.time() + 600
        while time.time() < end:
            if cap("GET", f"/release?n={n}")[1].strip() == "go":
                break
            time.sleep(0.3)
        print("SEC302-RELEASED", flush=True)
        sys.exit(0 if mode == "hold-ok" else 1)
    if mode == "hang":
        time.sleep(3600)
    sys.exit(0)
except SystemExit:
    raise
except Exception as error:  # noqa: BLE001
    print(f"SEC302-FAILED {type(error).__name__}: {str(error)[:120]}", flush=True)
    sys.exit(3)
