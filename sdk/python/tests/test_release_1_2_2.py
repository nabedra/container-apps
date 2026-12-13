"""PYV-008 (1.2.2): Python, ``nca ... --json`` and direct HTTP agree on the 1.2.2 declarations and their errors.

Two classes. ``TestLocal`` needs no cluster: the wire form and the ``to_dict()`` / ``resources_from_dict()`` round trip of
every new class, ``from nabedra_container_apps.aws import IAM`` and ``aws.infra`` without ``min_machines``. ``TestLive`` runs
against a real cluster and is skipped, with the names of the missing variables, when they are not set. Run from
``sdk/python``::

    set -a; . WORK/live.env; set +a      # written by scripts/live/pyv008.sh up
    PYTHONPATH=src python3 -m unittest tests.test_release_1_2_2 -v

Environment of the live tests (``scripts/live/pyv008.sh`` writes all of it):

- ``NCA_ENDPOINT`` and ``NCA_API_KEY``: the cluster and an admin key (also used, with the CA the key carries, for the
  direct HTTP requests, which go through ``http.client`` and not through the SDK).
- ``NCA_BIN`` and ``NCA_BIN_HOME``: the ``nca`` binary and a ``HOME`` that holds the CLI context ``live`` (``NCA_LIVE_CONTEXT``
  names another one).
- ``PYV008_PRIVATE_REF``: an image in a registry that wants a login; ``PYV008_REGISTRY_USER`` and ``PYV008_REGISTRY_PASSWORD``:
  its (made-up) credentials. ``PYV008_OPEN_REF``: an image in a registry without a login.

The three clients are the SDK (``Cluster``), the CLI (``nca --json``) and ``http.client``. A resource is read back by the
SDK getters, ``nca app get`` / ``nca machine-scale get`` and ``GET /v3/apps/{id}`` / ``GET /v3/machine-scale``. Every
comparison is of parsed JSON, never of text. Each assertion message names the sentence of the record it checks.
"""

from __future__ import annotations

import base64
import copy
import http.client
import json
import os
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from nabedra_container_apps import (
    App,
    Autoscale,
    Cluster,
    ContainerAppsError,
    Job,
    Login,
    MachineScale,
    NotFoundError,
    PrivateImage,
    Secret,
    ValidationError,
)
from nabedra_container_apps import aws
from nabedra_container_apps.aws import IAM

ENDPOINT = os.environ.get("NCA_ENDPOINT", "")
API_KEY = os.environ.get("NCA_API_KEY", "")
NCA_BIN = os.environ.get("NCA_BIN", "")
NCA_HOME = os.environ.get("NCA_BIN_HOME", "")
CONTEXT = os.environ.get("NCA_LIVE_CONTEXT", "live")
PRIVATE_REF = os.environ.get("PYV008_PRIVATE_REF", "")
OPEN_REF = os.environ.get("PYV008_OPEN_REF", "")
REGISTRY_USER = os.environ.get("PYV008_REGISTRY_USER", "")
REGISTRY_PASSWORD = os.environ.get("PYV008_REGISTRY_PASSWORD", "")

SECRET_NAME = "pyv008-registry-password"
PRIVATE_APP = "pyv008-private"
SLEEPY_APP = "pyv008-sleepy"
DOMAIN = "pyv008-sleepy.test"
COMMAND = ["httpd", "-f", "-p", "8080", "-h", "/tmp"]

S_DEPLOY = ("PYV-008 'deploy one batch holding a MachineScale, an app with a PrivateImage that uses Login and an app with "
            "Autoscale(min=0) and a route through Python, nca deploy and POST /v3/deploy: the three previews and the three "
            "read-backs of each resource are equal field by field'")
S_SCALE = "PYV-008 'machine-scale get returns equal objects through the three'"
S_ERRORS = ("PYV-008 'each of the five declarations gives the same error kind and path through the three; Python may refuse "
            "before sending, and its kind and path still match'")
S_ROUNDTRIP = "PYV-008 'to_dict() followed by resources_from_dict() returns equal objects for every new class'"
S_WIRE = "PYV-008 'MachineScale, PrivateImage, Login and IAM serialize to the wire form of docs/api/v3.md'"
S_IMPORT = "PYV-008 'from nabedra_container_apps.aws import IAM works, and aws.infra rejects min_machines'"
S_CONTROL = "PYV-008 'Control: a deliberately different field in one client's request makes the comparison fail'"


# ── comparison helpers ────────────────────────────────────────────────────────────────────────────────────────────────

def differences(first: Any, second: Any, at: str = "") -> list[str]:
    """Every path where two parsed JSON values differ (empty when they are equal field by field)."""
    if isinstance(first, dict) and isinstance(second, dict):
        found: list[str] = []
        for key in sorted(set(first) | set(second), key=str):
            where = f"{at}.{key}" if at else str(key)
            if key not in first:
                found.append(f"{where}: only in the second ({second[key]!r})")
            elif key not in second:
                found.append(f"{where}: only in the first ({first[key]!r})")
            else:
                found.extend(differences(first[key], second[key], where))
        return found
    if isinstance(first, list) and isinstance(second, list):
        if len(first) != len(second):
            return [f"{at}: {len(first)} items against {len(second)}"]
        found = []
        for index, (a, b) in enumerate(zip(first, second)):
            found.extend(differences(a, b, f"{at}[{index}]"))
        return found
    if isinstance(first, bool) or isinstance(second, bool):
        return [] if first is second else [f"{at}: {first!r} against {second!r}"]
    return [] if first == second else [f"{at}: {first!r} against {second!r}"]


def observe(label: str, value: Any) -> None:
    """One line of evidence on stderr (never a key, a password or a review token)."""
    print(f"OBS {label} {json.dumps(value, sort_keys=True, default=str)}", file=sys.stderr, flush=True)


# ── the wire form (docs/api/v3.md), written out and not derived from the SDK ────────────────────────────────────────────

def wire_scale(minimum: int = 1, maximum: int = 3) -> dict[str, Any]:
    return {"min": minimum, "max": maximum}


def _wire_app(app_id: str, image: Any, **fields: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "id": app_id, "image": image, "command": list(COMMAND), "env": {}, "reserved_cpu": 0.1, "max_cpu": None,
        "reserved_memory": 67108864, "max_memory": None, "files": {}, "stop_timeout": 30000, "labels": {}, "requires": {},
        "connects_to": [], "port": 8080, "health": None, "metrics_port": None, "routes": [], "volumes": {}, "scale": 1,
        "max_runtime": None,
    }
    spec.update(fields)
    return spec


def wire_private_app() -> dict[str, Any]:
    image = {"ref": PRIVATE_REF, "credentials": {"type": "login", "username": REGISTRY_USER, "password": {"secret": SECRET_NAME}}}
    return _wire_app(PRIVATE_APP, image, health="/")


def wire_sleepy_app() -> dict[str, Any]:
    scale = {"min": 0, "max": 3, "rules": [{"type": "cpu", "target": 70.0}], "scale_up_cooldown": 30000, "scale_down_cooldown": 300000}
    return _wire_app(SLEEPY_APP, OPEN_REF, routes=[{"domain": DOMAIN, "path": "/", "https": True}], scale=scale)


def wire_batch(scale: dict[str, Any] | None = None, private: dict[str, Any] | None = None,
               sleepy: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"resources": [
        {"kind": "machine_scale", "spec": scale or wire_scale()},
        {"kind": "app", "spec": private or wire_private_app()},
        {"kind": "app", "spec": sleepy or wire_sleepy_app()},
    ]}


def sdk_batch(max_machines: int = 3, sleepy_max: int = 3) -> tuple[Any, ...]:
    return (
        MachineScale(min=1, max=max_machines),
        App(PRIVATE_APP, image=PrivateImage(PRIVATE_REF, credentials=Login(username=REGISTRY_USER, password=Secret(SECRET_NAME))),
            command=COMMAND, port=8080, health="/", reserved_cpu=0.1, reserved_memory="64Mi"),
        App(SLEEPY_APP, image=OPEN_REF, command=COMMAND, port=8080, routes=[DOMAIN], scale=Autoscale(min=0, max=sleepy_max),
            reserved_cpu=0.1, reserved_memory="64Mi"),
    )


ECR = "123456789012.dkr.ecr.eu-west-1.amazonaws.com/web:3"


class TestLocal(unittest.TestCase):
    """The sentences that need no cluster."""

    def test_wire_forms_follow_docs_api_v3(self) -> None:
        self.assertEqual(MachineScale(min=2, max=20).to_dict(), {"min": 2, "max": 20}, S_WIRE)
        self.assertEqual(MachineScale(max=5).to_dict(), {"min": 0, "max": 5}, S_WIRE + ": min defaults to 0")
        self.assertEqual(
            PrivateImage("registry.example.com/acme/web:3",
                         credentials=Login(username="acme-bot", password=Secret("registry-password"))).to_dict(),
            {"ref": "registry.example.com/acme/web:3",
             "credentials": {"type": "login", "username": "acme-bot", "password": {"secret": "registry-password"}}},
            S_WIRE + ": PrivateImage with Login")
        self.assertEqual(
            PrivateImage(ECR, credentials=IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"), region="eu-west-1")).to_dict(),
            {"ref": ECR, "credentials": {"type": "aws_iam", "access_key": "AKIAEXAMPLE", "secret_key": {"secret": "aws-secret-key"},
                                         "region": "eu-west-1"}},
            S_WIRE + ": PrivateImage with IAM keys")
        # docs/api/v3.md: without keys `access_key` and `secret_key` are "omitted or null, and `region` stays optional".
        bare = PrivateImage(ECR, credentials=IAM()).to_dict()
        self.assertEqual(bare["ref"], ECR)
        self.assertEqual({key: value for key, value in bare["credentials"].items() if value is not None}, {"type": "aws_iam"},
                         S_WIRE + ": PrivateImage with IAM()")
        self.assertEqual(sorted(bare["credentials"]), ["access_key", "region", "secret_key", "type"])

    def test_to_dict_then_resources_from_dict_returns_equal_objects(self) -> None:
        declarations: dict[str, tuple[str, Any]] = {
            "MachineScale": ("machine_scale", MachineScale(min=2, max=20)),
            "MachineScale with the default min": ("machine_scale", MachineScale(max=7)),
            "PrivateImage with Login": ("app", App("a-login", image=PrivateImage(
                "registry.example.com/acme/web:3", credentials=Login(username="acme-bot", password=Secret("registry-password"))))),
            "PrivateImage with IAM keys": ("app", App("a-keys", image=PrivateImage(
                ECR, credentials=IAM(access_key="AKIAEXAMPLE", secret_key=Secret("aws-secret-key"), region="eu-west-1")))),
            "PrivateImage with IAM()": ("job", Job("j-role", image=PrivateImage(ECR, credentials=IAM()))),
        }
        for name, (kind, original) in declarations.items():
            with self.subTest(name):
                document = {"resources": [{"kind": kind, "spec": original.to_dict()}]}
                # through real JSON, so nothing survives that is not text
                decoded = Cluster.resources_from_dict(json.loads(json.dumps(document)))
                self.assertEqual(len(decoded), 1, S_ROUNDTRIP)
                self.assertIs(type(decoded[0]), type(original), S_ROUNDTRIP)
                self.assertEqual(decoded[0], original, f"{S_ROUNDTRIP}: {name} decodes to an unequal object")
                self.assertEqual(decoded[0].to_dict(), original.to_dict(), f"{S_ROUNDTRIP}: {name} serializes differently")
                image = getattr(original, "image", None)
                if isinstance(image, PrivateImage):
                    self.assertIsInstance(decoded[0].image, PrivateImage, S_ROUNDTRIP)
                    self.assertIs(type(decoded[0].image.credentials), type(image.credentials), S_ROUNDTRIP)
                    self.assertEqual(decoded[0].image.credentials, image.credentials, S_ROUNDTRIP)
        omitted = Cluster.resources_from_dict({"resources": [{"kind": "machine_scale", "spec": {"max": 5}}]})[0]
        self.assertEqual(omitted, MachineScale(min=0, max=5), S_ROUNDTRIP + ": a MachineScale without min decodes to min=0")
        batch = Cluster.resources_from_dict({"resources": [{"kind": kind, "spec": item.to_dict()} for kind, item in declarations.values()
                                                           if kind != "machine_scale" or item.min == 2]})
        self.assertEqual(batch, tuple(item for kind, item in declarations.values() if kind != "machine_scale" or item.min == 2),
                         S_ROUNDTRIP + ": one batch holding every new class")

    def test_aws_iam_import_and_infra_without_min_machines(self) -> None:
        namespace: dict[str, Any] = {}
        exec("from nabedra_container_apps.aws import IAM", namespace)  # noqa: S102 - the sentence is this statement
        self.assertIs(namespace["IAM"], IAM, S_IMPORT)
        subnets = {"eu-west-1a": "subnet-0abc123"}
        provider = aws.infra(image="registry.example.com/nca-machines:1", subnets=subnets, launch_template="lt-1")
        self.assertIn("capacity.needed", provider.on, S_IMPORT + ": control, infra() without the removed keywords works")
        for keyword in ("min_machines", "max_machines"):
            with self.subTest(keyword):
                with self.assertRaises(TypeError, msg=f"{S_IMPORT}: infra({keyword}=...) must be refused") as raised:
                    aws.infra(image="registry.example.com/nca-machines:1", subnets=subnets, launch_template="lt-1",
                              **{keyword: 2})
                self.assertIn(keyword, str(raised.exception))


# ── the live clients ────────────────────────────────────────────────────────────────────────────────────────────────────

class Http:
    """Direct HTTP: ``http.client`` with the CA that the API key carries and the key as bearer token."""

    def __init__(self, endpoint: str, key: str) -> None:
        meta = key.split(".")[1]
        authority = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["ca_certificate"]
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=authority if authority.startswith("-----BEGIN") else base64.b64decode(authority))
        parts = urlsplit(endpoint if "//" in endpoint else f"https://{endpoint}")
        self._host, self._port, self._context, self._key = parts.hostname, parts.port or 7400, context, key

    def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        connection = http.client.HTTPSConnection(self._host, self._port, context=self._context, timeout=120)
        try:
            data = None if body is None else json.dumps(body).encode()
            connection.request(method, path, body=data, headers={
                "Authorization": f"Bearer {self._key}", "Content-Type": "application/json", "X-NCA-API-Version": "3"})
            answer = connection.getresponse()
            raw = answer.read()
            return answer.status, (json.loads(raw) if raw else None)
        finally:
            connection.close()


class Cli:
    """The ``nca`` binary with ``--json`` against the context ``live``; the key is not in its environment."""

    def __init__(self, directory: str) -> None:
        self._directory = directory
        self._environment = {key: value for key, value in os.environ.items()
                             if key not in ("NCA_API_KEY", "NCA_ENDPOINT", "PYV008_REGISTRY_PASSWORD")}
        self._environment["HOME"] = NCA_HOME

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([NCA_BIN, "--context", CONTEXT, "--json", *arguments], capture_output=True, text=True,
                              timeout=180, env=self._environment, check=False)

    def json(self, *arguments: str) -> Any:
        done = self.run(*arguments)
        if done.returncode:
            raise AssertionError(f"nca {' '.join(arguments)} exited {done.returncode}: {done.stderr[-300:]}")
        return json.loads(done.stdout)

    def deploy_file(self, document: dict[str, Any], name: str) -> str:
        path = os.path.join(self._directory, f"{name}.json")
        with open(path, "w") as handle:
            json.dump(document, handle)
        return path

    def error(self, *arguments: str) -> dict[str, Any]:
        """The ``{"code", "message", "path"}`` the CLI prints on stderr when a command fails."""
        done = self.run(*arguments)
        if not done.returncode:
            raise AssertionError(f"nca {' '.join(arguments)} succeeded: {done.stdout[-300:]}")
        return json.loads(done.stderr.strip().splitlines()[-1])["error"]


def error_of(call: Callable[[], Any]) -> dict[str, Any] | None:
    """What the SDK raises for ``call``: its class, wire code, HTTP status (``None`` when it refused locally) and path."""
    try:
        call()
    except ContainerAppsError as error:
        return {"type": type(error).__name__, "code": error.code, "status": error.status, "path": error.path}
    return None


def normal_preview(preview: Any) -> dict[str, Any]:
    """The SDK ``Preview`` as the wire document, without the opaque ``review_token``."""
    return {
        "changes": [{"action": change.action, "kind": change.kind, "resource_id": change.resource_id, "diff": change.diff,
                     "requires_rollout": change.requires_rollout} for change in preview.changes],
        "resolved_images": preview.resolved_images,
    }


def normal_receipt(answer: Any) -> dict[str, Any]:
    """The part of a commit answer that does not depend on the order of the rounds (not ``id`` and ``revision``)."""
    return {
        "action": answer["action"], "kind": answer["kind"], "resource_id": answer["resource_id"],
        "changes": [{key: change[key] for key in ("action", "kind", "resource_id", "diff", "requires_rollout")}
                    for change in answer["changes"]],
    }


class TestLive(unittest.TestCase):
    cluster: Cluster
    http_client: Http
    cli: Cli
    directory: str

    @classmethod
    def setUpClass(cls) -> None:
        names = {"NCA_ENDPOINT": ENDPOINT, "NCA_API_KEY": API_KEY, "NCA_BIN": NCA_BIN, "NCA_BIN_HOME": NCA_HOME,
                 "PYV008_PRIVATE_REF": PRIVATE_REF, "PYV008_OPEN_REF": OPEN_REF, "PYV008_REGISTRY_USER": REGISTRY_USER,
                 "PYV008_REGISTRY_PASSWORD": REGISTRY_PASSWORD}
        missing = [name for name, value in names.items() if not value]
        if missing:
            raise unittest.SkipTest("the live PYV-008 tests need " + ", ".join(missing) + " (scripts/live/pyv008.sh up writes them)")
        cls.cluster = Cluster(ENDPOINT, api_key=API_KEY, timeout="60s")
        cls.http_client = Http(ENDPOINT, API_KEY)
        cls.directory = tempfile.mkdtemp(prefix="pyv008-")
        cls.cli = Cli(cls.directory)
        cls.reset()
        cls.cluster.secrets.set(SECRET_NAME, REGISTRY_PASSWORD)

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "cluster"):
            try:
                cls.reset()
                cls.cluster.secrets.remove(SECRET_NAME)
            finally:
                cls.cluster.close()

    @classmethod
    def reset(cls) -> None:
        """No MachineScale and none of the test's apps."""
        for app_id in (PRIVATE_APP, SLEEPY_APP):
            try:
                cls.cluster.apps.remove(app_id)
            except NotFoundError:
                pass
        cls.cluster.machine_scale.remove()
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            gone = all(cls.http_client.request("GET", f"/v3/apps/{app_id}")[0] == 404 for app_id in (PRIVATE_APP, SLEEPY_APP))
            if gone and cls.http_client.request("GET", "/v3/machine-scale")[0] == 404:
                return
            time.sleep(1)
        raise AssertionError("the apps and the machine scale of an earlier step are still there after 90 s")

    def assertAgree(self, first: Any, second: Any, message: str) -> None:
        found = differences(first, second)
        self.assertEqual(found, [], f"{message}: {len(found)} differing fields: {found[:6]}")

    # ── the three clients, one operation each ─────────────────────────────────────────────────────────────────────────

    def preview_python(self, objects: tuple[Any, ...]) -> tuple[dict[str, Any], Any]:
        preview = self.cluster.deploy(*objects, dry_run=True)
        return normal_preview(preview), preview

    def preview_cli(self, document: dict[str, Any], name: str) -> tuple[dict[str, Any], str]:
        answer = self.cli.json("deploy", "-f", self.cli.deploy_file(document, name), "--dry-run")
        token = answer.pop("review_token")
        return answer, token

    def preview_http(self, document: dict[str, Any]) -> tuple[dict[str, Any], str]:
        status, answer = self.http_client.request("POST", "/v3/deploy", dict(document, dry_run=True, refresh_images=False, adopt=[]))
        self.assertEqual(status, 200, f"preview over HTTP answered {status}: {answer}")
        token = answer.pop("review_token")
        return answer, token

    def read_python(self) -> dict[str, Any]:
        reads: dict[str, Any] = {PRIVATE_APP: self.cluster.apps.get(PRIVATE_APP).to_dict(), SLEEPY_APP: self.cluster.apps.get(SLEEPY_APP).to_dict()}
        status = self.cluster.machine_scale.get()
        return {"apps": reads, "machine_scale": {"min": status.min, "max": status.max}, "versions": {"machine_scale": status.version}}

    def read_cli(self) -> dict[str, Any]:
        apps = {app_id: self.cli.json("app", "get", app_id) for app_id in (PRIVATE_APP, SLEEPY_APP)}
        scale = self.cli.json("machine-scale", "get")
        versions = {app_id: spec.pop("version") for app_id, spec in apps.items()}
        versions["machine_scale"] = scale["version"]
        return {"apps": apps, "machine_scale": {"min": scale["min"], "max": scale["max"]}, "versions": versions}

    def read_http(self) -> dict[str, Any]:
        apps = {}
        for app_id in (PRIVATE_APP, SLEEPY_APP):
            status, spec = self.http_client.request("GET", f"/v3/apps/{app_id}")
            self.assertEqual(status, 200, f"GET /v3/apps/{app_id} answered {status}")
            apps[app_id] = spec
        status, scale = self.http_client.request("GET", "/v3/machine-scale")
        self.assertEqual(status, 200, f"GET /v3/machine-scale answered {status}")
        versions = {app_id: spec.pop("version") for app_id, spec in apps.items()}
        versions["machine_scale"] = scale["version"]
        return {"apps": apps, "machine_scale": {"min": scale["min"], "max": scale["max"]}, "versions": versions}

    # ── the first sentence: one batch through three clients ───────────────────────────────────────────────────────────

    def round_python(self) -> dict[str, Any]:
        preview, handle = self.preview_python(sdk_batch())
        receipt = self.cluster.deploy(handle)
        return {"preview": preview, "token": handle.review_token, "receipt": normal_receipt({
            "action": receipt.action, "kind": receipt.kind, "resource_id": receipt.resource_id,
            "changes": [{"action": c.action, "kind": c.kind, "resource_id": c.resource_id, "diff": c.diff,
                         "requires_rollout": c.requires_rollout} for c in receipt.changes]})}

    def round_cli(self) -> dict[str, Any]:
        document = wire_batch()
        preview, token = self.preview_cli(document, "batch")
        committed = self.cli.json("deploy", "-f", self.cli.deploy_file(document, "batch"), "--review-token", token)
        return {"preview": preview, "token": token, "receipt": normal_receipt(committed)}

    def round_http(self) -> dict[str, Any]:
        document = wire_batch()
        preview, token = self.preview_http(document)
        status, committed = self.http_client.request("POST", "/v3/deploy", dict(document, dry_run=False, refresh_images=False, adopt=[],
                                                                                 review_token=token))
        self.assertEqual(status, 200, f"commit over HTTP answered {status}: {committed}")
        return {"preview": preview, "token": token, "receipt": normal_receipt(committed)}

    def test_2_one_batch_through_python_cli_and_http(self) -> None:
        self.reset()
        # the objects Python sends serialize to the written-out wire form that the other two clients send
        sent_by_python = {"resources": [{"kind": kind, "spec": item.to_dict()} for kind, item in zip(
            ("machine_scale", "app", "app"), sdk_batch())]}
        rounds: dict[str, dict[str, Any]] = {}
        problems: list[str] = []
        for name, run in (("python", self.round_python), ("cli", self.round_cli), ("http", self.round_http)):
            try:
                rounds[name] = run()
                rounds[name]["reads"] = {"python": self.read_python(), "cli": self.read_cli(), "http": self.read_http()}
            except Exception as error:  # noqa: BLE001 - one client's failure must not hide what the others show
                problems.append(f"{name}: {type(error).__name__}: {str(error)[:400]}")
            finally:
                if name != "http":
                    self.reset()
        observe("rounds", {name: {"changes": [(c["action"], c["kind"], c["resource_id"]) for c in value["preview"]["changes"]],
                                  "resolved_images": value["preview"]["resolved_images"], "receipt_action": value["receipt"]["action"]}
                           for name, value in rounds.items()})
        self.assertAgree(sent_by_python, wire_batch(), S_WIRE + ": the batch Python sends against the batch written out from docs/api/v3.md")
        self.assertEqual(problems, [], f"{S_DEPLOY}: a client could not run its round")
        for name, value in rounds.items():
            self.assertTrue(isinstance(value["token"], str) and value["token"], f"{S_DEPLOY}: the {name} preview carries a review_token")
            self.assertEqual([c["kind"] for c in value["preview"]["changes"]], ["app", "app", "route", "machine_scale"],
                             f"{S_DEPLOY}: the {name} preview names the three declarations (and the route)")
            self.assertEqual(value["receipt"]["action"], "created", f"{S_DEPLOY}: the {name} commit created the batch")
            self.assertEqual(sorted(value["preview"]["resolved_images"]), [f"app/{PRIVATE_APP}", f"app/{SLEEPY_APP}"],
                             f"{S_DEPLOY}: the {name} preview resolved both images (the private one with Login)")
        # three previews equal field by field
        self.assertAgree(rounds["python"]["preview"], rounds["cli"]["preview"], f"{S_DEPLOY}: preview, Python against nca deploy --dry-run")
        self.assertAgree(rounds["python"]["preview"], rounds["http"]["preview"], f"{S_DEPLOY}: preview, Python against POST /v3/deploy")
        self.assertAgree(rounds["cli"]["preview"], rounds["http"]["preview"], f"{S_DEPLOY}: preview, nca deploy --dry-run against POST /v3/deploy")
        # the commits answered the same
        self.assertAgree(rounds["python"]["receipt"], rounds["cli"]["receipt"], f"{S_DEPLOY}: commit, Python against nca deploy")
        self.assertAgree(rounds["python"]["receipt"], rounds["http"]["receipt"], f"{S_DEPLOY}: commit, Python against POST /v3/deploy")
        # three read-backs of each resource: each round's own client, every reader of every round, and the declaration sent
        expected = {"apps": {PRIVATE_APP: wire_private_app(), SLEEPY_APP: wire_sleepy_app()}, "machine_scale": wire_scale()}
        for round_name, value in rounds.items():
            for reader, read in value["reads"].items():
                with self.subTest(round=round_name, reader=reader):
                    self.assertAgree({"apps": read["apps"], "machine_scale": read["machine_scale"]}, expected,
                                     f"{S_DEPLOY}: read back by {reader} after the {round_name} deploy, against the declaration sent")
            self.assertEqual(value["reads"]["cli"]["versions"], value["reads"]["http"]["versions"],
                             f"{S_DEPLOY}: the {round_name} round's resource versions through nca and HTTP")
            self.assertEqual(value["reads"]["python"]["versions"]["machine_scale"], value["reads"]["http"]["versions"]["machine_scale"],
                             f"{S_DEPLOY}: the {round_name} round's machine scale version through Python and HTTP")
        own = {name: {"apps": rounds[name]["reads"][name]["apps"], "machine_scale": rounds[name]["reads"][name]["machine_scale"]}
               for name in rounds}
        self.assertAgree(own["python"], own["cli"], f"{S_DEPLOY}: read-back, Python after its deploy against nca after its deploy")
        self.assertAgree(own["python"], own["http"], f"{S_DEPLOY}: read-back, Python after its deploy against HTTP after its deploy")

    # ── machine-scale get ─────────────────────────────────────────────────────────────────────────────────────────────

    def test_3_machine_scale_get_is_equal_through_the_three(self) -> None:
        self.reset()
        self.cluster.deploy(MachineScale(min=1, max=3))
        self.cluster.machines.invite(role="worker", expires_in="10m")  # one unused invite: a machine that is probably booting
        deadline = time.monotonic() + 30
        while self.http_client.request("GET", "/v3/machine-scale")[1].get("joining") != 1 and time.monotonic() < deadline:
            time.sleep(1)
        status = self.cluster.machine_scale.get()
        python = {"min": status.min, "max": status.max, "workers": status.workers, "joining": status.joining, "version": status.version}
        code, http_answer = self.http_client.request("GET", "/v3/machine-scale")
        self.assertEqual(code, 200)
        cli = self.cli.json("machine-scale", "get")
        observe("machine-scale get", {"python": python, "cli": cli, "http": http_answer})
        for field in ("min", "max", "workers", "joining"):
            for name, answer in (("Python", python), ("nca --json", cli), ("HTTP", http_answer)):
                self.assertIn(field, answer, f"{S_SCALE}: {name} returns {field}")
        self.assertAgree(python, http_answer, f"{S_SCALE}: cluster.machine_scale.get() against GET /v3/machine-scale")
        self.assertAgree(cli, http_answer, f"{S_SCALE}: nca machine-scale get --json against GET /v3/machine-scale")
        self.assertAgree(python, cli, f"{S_SCALE}: cluster.machine_scale.get() against nca machine-scale get --json")
        workers = [machine for machine in self.cluster.machines.list() if machine.role == "worker"]
        self.assertEqual(http_answer["workers"], len(workers), f"{S_SCALE}: workers is the number of workers the cluster lists")
        self.assertEqual((http_answer["min"], http_answer["max"]), (1, 3), f"{S_SCALE}: min and max are the declared bounds")
        self.assertEqual(http_answer["joining"], 1, f"{S_SCALE}: the one unused worker invite counts as joining")

    # ── the five errors ───────────────────────────────────────────────────────────────────────────────────────────────

    def error_cases(self) -> list[tuple[str, dict[str, Any], Callable[[], tuple[Any, ...]]]]:
        iam_keys = {"ref": ECR, "credentials": {"type": "aws_iam", "access_key": "AKIAEXAMPLE", "secret_key": "not-a-secret-reference",
                                               "region": "eu-west-1"}}
        login = {"ref": "registry.example.com/acme/web:3",
                 "credentials": {"type": "login", "username": "acme-bot", "password": "not-a-secret-reference"}}
        return [
            ("MachineScale(min=3, max=2)", {"resources": [{"kind": "machine_scale", "spec": {"min": 3, "max": 2}}]},
             lambda: (MachineScale(min=3, max=2),)),
            ("a literal secret_key", {"resources": [{"kind": "app", "spec": _wire_app("pyv008-a", iam_keys)}]},
             lambda: (App("pyv008-a", image=PrivateImage(ECR, credentials=IAM(
                 access_key="AKIAEXAMPLE", secret_key="not-a-secret-reference", region="eu-west-1"))),)),
            ("IAM on a host that is not ECR", {"resources": [{"kind": "app", "spec": _wire_app(
                "pyv008-a", {"ref": "ghcr.io/acme/web:1", "credentials": {"type": "aws_iam"}})}]},
             lambda: (App("pyv008-a", image=PrivateImage("ghcr.io/acme/web:1", credentials=IAM())),)),
            ("Autoscale(min=0) with neither a route nor an external total rule",
             {"resources": [{"kind": "app", "spec": _wire_app("pyv008-a", OPEN_REF, scale={
                 "min": 0, "max": 3, "rules": [{"type": "cpu", "target": 70.0}], "scale_up_cooldown": 30000,
                 "scale_down_cooldown": 300000})}]},
             lambda: (App("pyv008-a", image=OPEN_REF, scale=Autoscale(min=0, max=3)),)),
            ("an infrastructure job on capacity.needed without a MachineScale",
             {"resources": [{"kind": "job", "spec": {"id": "pyv008-provider", "image": OPEN_REF, "on": ["capacity.needed"],
                                                      "infrastructure": True}}]},
             lambda: (Job("pyv008-provider", image=OPEN_REF, on=["capacity.needed"], infrastructure=True),)),
            ("(extra) a literal registry password", {"resources": [{"kind": "app", "spec": _wire_app("pyv008-a", login)}]},
             lambda: (App("pyv008-a", image=PrivateImage("registry.example.com/acme/web:3", credentials=Login(
                 username="acme-bot", password="not-a-secret-reference"))),)),  # type: ignore[arg-type]
        ]

    def test_1_the_five_errors_agree(self) -> None:
        self.reset()
        before = self.cluster.status().revision
        table: dict[str, dict[str, Any]] = {}
        for index, (name, document, build) in enumerate(self.error_cases()):
            with self.subTest(name):
                # Python, constructors: refuses before anything is sent, with a path relative to the declaration
                constructed: list[tuple[Any, ...]] = []
                constructor = error_of(lambda: constructed.append(build()))
                # Python, the document decoder: the request-rooted path of docs/api/v3.md (the way PYV-004 compared paths)
                decoder = error_of(lambda: Cluster.resources_from_dict(copy.deepcopy(document)))
                # Python, deploy: only reaches the daemon when the constructors accepted the declaration
                deployed = None if constructor else error_of(lambda: self.cluster.deploy(*constructed[0]))
                status, answer = self.http_client.request("POST", "/v3/deploy", dict(document, dry_run=False, refresh_images=False, adopt=[]))
                http_error = {"status": status, "code": (answer or {}).get("error", {}).get("code"),
                              "path": (answer or {}).get("error", {}).get("path")}
                cli = self.cli.error("deploy", "-f", self.cli.deploy_file(document, f"error-{index}"))
                preview_status, preview = self.http_client.request("POST", "/v3/deploy", dict(document, dry_run=True, refresh_images=False,
                                                                                               adopt=[]))
                previewed = {"status": preview_status, "code": (preview or {}).get("error", {}).get("code"),
                             "path": (preview or {}).get("error", {}).get("path")}
                table[name] = {"python_constructor": constructor, "python_decoder": decoder, "python_deploy": deployed,
                               "http": http_error, "http_dry_run": previewed, "cli": {"code": cli["code"], "path": cli["path"]}}
                observe(f"error {name}", table[name])
                python = constructor or deployed
                self.assertIsNotNone(python, f"{S_ERRORS}: {name}: Python raised nothing")
                # same kind
                self.assertEqual(python["type"], "ValidationError", f"{S_ERRORS}: {name}: Python raises ValidationError")
                self.assertEqual((python["code"], http_error["code"], cli["code"]), ("invalid", "invalid", "invalid"),
                                 f"{S_ERRORS}: {name}: error kind through Python, HTTP and nca")
                self.assertEqual(http_error["status"], 400, f"{S_ERRORS}: {name}: HTTP status")
                self.assertEqual(previewed, http_error, f"{S_ERRORS}: {name}: the preview form answers as the commit form")
                # same path: the two daemon answers
                self.assertIsNotNone(http_error["path"], f"{S_ERRORS}: {name}: HTTP names a path")
                self.assertEqual(cli["path"], http_error["path"], f"{S_ERRORS}: {name}: path through nca and HTTP")
                # Python's path. A declaration refused while it is built has no position in a batch; docs/api/v3.md: "Paths are
                # relative to the declaration. Through POST /v3/deploy they are prefixed with the item".
                if constructor:
                    self.assertEqual(f"resources[0].{constructor['path']}", http_error["path"],
                                     f"{S_ERRORS}: {name}: Python's constructor path, with the item prefix, against HTTP")
                    self.assertIsNotNone(decoder, f"{S_ERRORS}: {name}: resources_from_dict refuses the same document")
                    self.assertEqual(decoder["path"], http_error["path"],
                                     f"{S_ERRORS}: {name}: Python's request-rooted path (resources_from_dict) against HTTP, exactly")
                else:
                    self.assertEqual(deployed["path"], http_error["path"], f"{S_ERRORS}: {name}: Python's path from the daemon against HTTP")
        observe("error table", table)
        self.assertEqual(self.cluster.status().revision, before, f"{S_ERRORS}: no refused declaration changed the cluster")

    # ── the control ───────────────────────────────────────────────────────────────────────────────────────────────────

    def test_4_control_a_different_field_makes_the_comparison_fail(self) -> None:
        self.reset()
        base, _ = self.preview_python(sdk_batch())
        same_http, _ = self.preview_http(wire_batch())
        same_cli, _ = self.preview_cli(wire_batch(), "control-same")
        self.assertAgree(base, same_http, f"{S_CONTROL}: baseline, the unchanged HTTP request agrees with Python")
        self.assertAgree(base, same_cli, f"{S_CONTROL}: baseline, the unchanged nca request agrees with Python")
        # HTTP asks for a different machine count, the CLI for a different app memory, Python for a different autoscale ceiling
        http_different, _ = self.preview_http(wire_batch(scale=wire_scale(1, 4)))
        cli_private = wire_private_app()
        cli_private["reserved_memory"] = 134217728
        cli_different, _ = self.preview_cli(wire_batch(private=cli_private), "control-different")
        python_different, _ = self.preview_python(sdk_batch(sleepy_max=5))
        for name, other, field in (("HTTP", http_different, "max"), ("nca", cli_different, "pod_spec.after.memory"),
                                   ("Python", python_different, "scale.after.max")):
            found = differences(base if name != "Python" else same_http, other)
            observe(f"control {name}", found)
            self.assertTrue(found, f"{S_CONTROL}: a different field in the {name} request left the comparison equal")
            self.assertTrue(any(field in line for line in found), f"{S_CONTROL}: the {name} difference names {field}: {found}")
        with self.assertRaises(AssertionError, msg=f"{S_CONTROL}: assertAgree accepted two different previews"):
            self.assertAgree(base, http_different, "control")


if __name__ == "__main__":
    unittest.main()
