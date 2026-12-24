"""What VING-002 asks of the cluster through its API. Runs in the client container; one JSON line per action.

    driver.py setup | served | routes | rollouts | certs
"""
import base64
import hashlib
import http.client
import json
import os
import socket
import ssl
import sys
import time

from nabedra_container_apps import App, Route
from nabedra_container_apps._key import ApiKey

CONTROLLERS = os.environ["CONTROLLERS"].split()
INGRESS = os.environ["INGRESS"]
IMAGE = os.environ["POD_IMAGE"]
PKI = os.environ.get("PKI", "/tmp/pki")
# The row's counts; a smoke run asks for fewer.
ROUTES, ROLLOUTS, CERTS = (int(os.environ.get(name, default))
                           for name, default in (("ROUTES", 60), ("ROLLOUTS", 10), ("CERTS", 10)))

with open("/tmp/api_key") as file:
    KEY = ApiKey.parse(file.read().strip())


def say(what, ok, **more):
    print(json.dumps({"t": int(time.time() * 1000), "what": what, "ok": bool(ok), **more}), flush=True)


def call(method, path, body=None):
    """One API request, to whichever controller answers. A retry here is the check's own, not the load's."""
    payload = None if body is None else json.dumps(body).encode()
    headers = {"X-NCA-API-Version": "3", "Authorization": "Bearer " + KEY.bearer()}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    failure = None
    for attempt in range(20):
        connection = http.client.HTTPSConnection(CONTROLLERS[attempt % len(CONTROLLERS)], 7400,
                                                 timeout=30, context=KEY.tls_context())
        try:
            connection.request(method, path, body=payload, headers=headers)
            answer = connection.getresponse()
            text = answer.read()
            if answer.status < 500:
                return answer.status, json.loads(text or b"null")
            failure = f"{answer.status} {text[:200]!r}"
        except OSError as error:
            failure = str(error)
        finally:
            connection.close()
        time.sleep(1)
    raise RuntimeError(f"{method} {path}: {failure}")


def app(name, domains, scale, stamp="0"):
    routes = [Route(domain, https=https) for domain, https in domains]
    return {"kind": "app", "spec": App(name, image=IMAGE, port=8080, scale=scale, health="/health",
                                       env={"STAMP": stamp}, routes=routes, reserved_cpu=0.05,
                                       reserved_memory="64Mi", max_memory="512Mi", stop_timeout="15s").to_dict()}


def web(stamp="0"):
    return app("web", [("app.test", True), ("plain.test", False)], 3, stamp)


def extra(*more):
    return app("extra", [("extra.test", False)] + [(domain, False) for domain in more], 1)


def deploy(*resources):
    status, answer = call("POST", "/v3/deploy", {"resources": list(resources)})
    if status >= 300:
        raise RuntimeError(f"deploy: {status} {json.dumps(answer)[:400]}")
    return answer


def ready(deployment, limit=240):
    end = time.monotonic() + limit
    while True:
        status, answer = call("GET", f"/v3/deployments/{deployment['id']}")
        state = (answer or {}).get("state")
        if state in ("ready", "failed", "superseded") or time.monotonic() > end:
            return state
        time.sleep(1)


def status_of(domain):
    connection = http.client.HTTPConnection(INGRESS, 80, timeout=5)
    try:
        connection.request("GET", "/", headers={"Host": domain})
        answer = connection.getresponse()
        answer.read()
        return answer.status
    except OSError:
        return None
    finally:
        connection.close()


def served_certificate(domain):
    context = ssl.create_default_context(cafile=f"{PKI}/ca.crt")
    try:
        with socket.create_connection((INGRESS, 443), timeout=5) as plain:
            with context.wrap_socket(plain, server_hostname=domain) as tls:
                return hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()
    except OSError:
        return None


def until(condition, limit, pause=0.2):
    end = time.monotonic() + limit
    while True:
        if condition():
            return True
        if time.monotonic() > end:
            return False
        time.sleep(pause)


def upload(name):
    files = []
    for part in (f"{name}.crt", f"{name}.key", "int.crt"):
        with open(f"{PKI}/{part}", "rb") as file:
            files.append(base64.b64encode(file.read()).decode())
    status, answer = call("POST", "/v3/certificates", {"files": files})
    return status, answer


def fingerprint(name):
    with open(f"{PKI}/{name}.crt") as file:
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert(file.read())).hexdigest()


def setup():
    for name in ("app0", "ws"):
        status, answer = upload(name)
        say("certificate", status < 300, name=name, status=status, answer=str(answer)[:200])
    answer = deploy(web(), app("ws", [("ws.test", True), ("wsplain.test", False)], 2), extra())
    say("apps", ready(answer) == "ready")


def served():
    """The four domains of the load answer. A wait longer than a proxy's configuration load."""
    ok = until(lambda: all(status_of(d) == 200 for d in ("plain.test", "wsplain.test", "extra.test"))
               and served_certificate("app.test") == fingerprint("app0")
               and served_certificate("ws.test") == fingerprint("ws"), 120, 1)
    say("served", ok)
    if not ok:
        sys.exit(1)


def routes():
    for i in range(1, ROUTES + 1):
        domain = f"r{i}.test"
        for verb, resource, wanted in (("add", extra(domain), 200), ("remove", extra(), 404)):
            start = time.monotonic()
            try:
                deploy(resource)
                ok = until(lambda: status_of(domain) == wanted, 60)
            except RuntimeError as error:
                say(f"route-{verb}", False, i=i, error=str(error))
                continue
            say(f"route-{verb}", ok, i=i, ms=int((time.monotonic() - start) * 1000))
            time.sleep(0.5)


def rollouts():
    for i in range(1, ROLLOUTS + 1):
        start = time.monotonic()
        try:
            state = ready(deploy(web(str(i))))
        except RuntimeError as error:
            state = str(error)
        say("rollout", state == "ready", i=i, state=state, ms=int((time.monotonic() - start) * 1000))
        time.sleep(3)


def certs():
    for i in range(1, CERTS + 1):
        name = f"app{i}"
        status, answer = upload(name)
        wanted = fingerprint(name)
        ok = status < 300 and until(lambda: served_certificate("app.test") == wanted, 60)
        say("certificate-served", ok, i=i, status=status)
        time.sleep(3)


{"setup": setup, "served": served, "routes": routes, "rollouts": rollouts, "certs": certs}[sys.argv[1]]()
