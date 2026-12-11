"""What the live tests need besides a cluster: the host-side control server, the verifying proxy, the
registry, the webhook receiver's store, the CLI. All of it comes from ``scripts/live/sdk/up.sh``
through environment variables (see ``scripts/live/sdk/up.sh`` for the list); a test that needs a piece
that is not there skips, it never passes without it."""

from __future__ import annotations

import base64
import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from nabedra_container_apps import Cluster

from .support import API_KEY, ENDPOINT, LiveCase

HOSTCTL = os.environ.get("NCA_LIVE_HOSTCTL", "")
HARNESS_DIR = os.environ.get("NCA_HARNESS_DIR", "")
PROXY_PKI = os.environ.get("NCA_PROXY_PKI", "")
REGISTRY = os.environ.get("NCA_LIVE_REGISTRY", "")
PRIVATE_REGISTRY = os.environ.get("NCA_LIVE_PRIVATE_REGISTRY", "")
MACHINE_IPS = [ip for ip in os.environ.get("NCA_MACHINE_IPS", "").split(",") if ip]
FULL = os.environ.get("NCA_FULL") == "1"  # decision 58c: the record's own counts only with NCA_FULL=1


def count(full: int, short: int) -> int:
    return full if FULL else short


def key_ca(key: str = API_KEY) -> str:
    meta = key.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["ca_certificate"]


def host_of(endpoint: str) -> str:
    return urlsplit(endpoint if "//" in endpoint else f"https://{endpoint}").hostname or ""


def machine_of(endpoint: str) -> str:
    """``m1``.. for the machine an endpoint (or an IP) belongs to."""
    host = host_of(endpoint)
    if host not in MACHINE_IPS:
        raise unittest.SkipTest(f"{host} is not one of NCA_MACHINE_IPS")
    return f"m{MACHINE_IPS.index(host) + 1}"


# ---- the host-side control server (fault command, daemon journal, nca on a machine) -------------------------------------------

def need_hostctl() -> None:
    if not HOSTCTL:
        raise unittest.SkipTest("NCA_LIVE_HOSTCTL is not set")


def hostctl(path: str) -> str:
    need_hostctl()
    with urllib.request.urlopen(HOSTCTL + path, timeout=180) as answer:
        return answer.read().decode()


def fault(action: str, target: str) -> None:
    """The fault command (``NCA_LIVE_FAULT_CMD``) in-process: stop, start, kill9, pause, unpause, container-stop,
    container-start, firewall-drop, firewall-undo."""
    need_hostctl()
    request = urllib.request.Request(HOSTCTL + "/fault", json.dumps({"action": action, "target": target}).encode(), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=300):
            return
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"fault {action} {target}: {error.read().decode()}") from None


def daemon_journal(machine: str, since_seconds: int = 600) -> str:
    return hostctl(f"/logs?machine={machine}&since={since_seconds}")


# ---- the verifying proxy ------------------------------------------------------------------------------------------------------

_tcpproxy: Any = None


def tcpproxy() -> Any:
    global _tcpproxy
    if _tcpproxy is None:
        if not HARNESS_DIR or not PROXY_PKI or not os.path.isdir(HARNESS_DIR):
            raise unittest.SkipTest("NCA_HARNESS_DIR and NCA_PROXY_PKI are not set")
        if HARNESS_DIR not in sys.path:
            sys.path.insert(0, HARNESS_DIR)
        import tcpproxy as module  # type: ignore[import-not-found]

        _tcpproxy = module
    return _tcpproxy


class ProxyCase(LiveCase):
    """A case whose clients can go through a counting, cutting and delaying proxy."""

    def through(self, upstream: str = ENDPOINT, *, key: str = API_KEY, timeout: str = "30s") -> tuple[Any, Cluster]:
        module = tcpproxy()
        parts = urlsplit(upstream)
        proxy = module.Proxy((parts.hostname, parts.port or 7400), pki_dir=PROXY_PKI, cluster_ca_pem=key_ca(key)).start()
        self.addCleanup(proxy.stop)
        client = Cluster(proxy.endpoint, api_key=module.forge_key(key, proxy.ca_pem), timeout=timeout)
        self.addCleanup(client.close)
        return proxy, client


# ---- the registry (plain and private entry), through its HTTP API --------------------------------------------------------------

MANIFEST_TYPES = ", ".join([
    "application/vnd.docker.distribution.manifest.v2+json", "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json", "application/vnd.oci.image.index.v1+json"])


def registry_request(method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    if not REGISTRY:
        raise unittest.SkipTest("NCA_LIVE_REGISTRY is not set")
    host, _, port = REGISTRY.partition(":")
    connection = http.client.HTTPConnection(host, int(port or 5000), timeout=30)
    try:
        connection.request(method, path, body, headers or {})
        answer = connection.getresponse()
        return answer.status, {k.lower(): v for k, v in answer.getheaders()}, answer.read()
    finally:
        connection.close()


def registry_digest(repo: str, tag: str) -> str:
    status, headers, _ = registry_request("HEAD", f"/v2/{repo}/manifests/{tag}", headers={"Accept": MANIFEST_TYPES})
    if status != 200:
        raise AssertionError(f"registry has no {repo}:{tag} ({status})")
    return headers["docker-content-digest"]


def registry_retag(repo: str, source: str, target: str) -> str:
    """Makes ``repo:target`` point at what ``repo:source`` is now; returns the digest."""
    status, headers, body = registry_request("GET", f"/v2/{repo}/manifests/{source}", headers={"Accept": MANIFEST_TYPES})
    if status != 200:
        raise AssertionError(f"registry has no {repo}:{source} ({status})")
    status, _, answer = registry_request("PUT", f"/v2/{repo}/manifests/{target}", body, {"Content-Type": headers["content-type"]})
    if status not in (200, 201):
        raise AssertionError(f"retag {repo}:{source} -> {target} failed: {status} {answer[:200]!r}")
    return registry_digest(repo, target)


# ---- the nca binary and the webhook receiver ---------------------------------------------------------------------------------------

def nca(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    binary, home = os.environ.get("NCA_BIN"), os.environ.get("NCA_BIN_HOME")
    if not binary or not home:
        raise unittest.SkipTest("NCA_BIN and NCA_BIN_HOME are not set")
    done = subprocess.run([binary, "--context", "live", "--json", *arguments], capture_output=True, text=True, timeout=180, env={**os.environ, "HOME": home})
    if check and done.returncode:
        raise AssertionError(f"nca {' '.join(arguments)} failed: {done.stderr[-400:]}")
    return done


def deliveries() -> list[dict[str, Any]]:
    """Every delivery the receiver has stored, oldest first."""
    store = os.environ.get("NCA_HOOK_STORE", "")
    if not store:
        raise unittest.SkipTest("NCA_HOOK_STORE is not set")
    try:
        with open(store) as handle:
            return [json.loads(line) for line in handle if line.strip()]
    except FileNotFoundError:
        return []


def wait_for(check: Any, timeout: float, what: str, every: float = 0.5) -> Any:
    end = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() >= end:
            raise AssertionError(f"timed out after {timeout:g} s waiting for {what}")
        time.sleep(every)


def first_event(stream: Any, seconds: float = 60.0) -> Any:
    """The next item of a watch, or an AssertionError after ``seconds`` (a test must never wait for ever)."""
    box: list[Any] = []

    def take() -> None:
        try:
            box.append(next(iter(stream)))
        except BaseException as error:  # noqa: BLE001
            box.append(error)

    thread = threading.Thread(target=take, daemon=True)
    thread.start()
    thread.join(seconds)
    if not box:
        raise AssertionError(f"no event within {seconds:g} s")
    if isinstance(box[0], BaseException):
        raise box[0]
    return box[0]
