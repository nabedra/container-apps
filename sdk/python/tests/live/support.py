"""Helpers of the live tests: configuration from the environment, a base case that cleans up after
itself, polling and an HTTP request through the ingress."""

from __future__ import annotations

import http.client
import os
import random
import time
import unittest
import uuid
from typing import Any, Callable

from nabedra_container_apps import App, Cluster, PodSpec, Route

__all__ = [
    "ENDPOINT", "API_KEY", "PREFIX", "ROUTE_HOSTS", "OTHER_ENDPOINTS", "IMAGE", "LiveCase",
    "http_get", "serve_spec", "serve_app", "wait_until",
]

ENDPOINT = os.environ.get("NCA_ENDPOINT", "")
API_KEY = os.environ.get("NCA_API_KEY", "")
PREFIX = os.environ.get("NCA_LIVE_PREFIX", "lt")
ROUTE_HOSTS = [h for h in os.environ.get("NCA_ROUTE_HOSTS", "").split(",") if h]
OTHER_ENDPOINTS = [h for h in os.environ.get("NCA_OTHER_ENDPOINTS", "").split(",") if h]
IMAGE = os.environ.get("NCA_LIVE_IMAGE", "busybox:stable")


def wait_until(check: Callable[[], Any], timeout: float, what: str, every: float = 1.0) -> Any:
    """Calls ``check`` until it returns something truthy; raises ``AssertionError`` after ``timeout``."""
    deadline = time.monotonic() + timeout
    last: Any = None
    while True:
        try:
            last = check()
        except AssertionError as error:
            last = error
        else:
            if last:
                return last
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout:g} s waiting for {what} (last: {last!r})")
        time.sleep(every)


def http_get(address: str, host: str, path: str = "/", timeout: float = 5.0) -> tuple[int, str]:
    """GET ``path`` from the ingress at ``address`` (port 80) for ``host``: ``(status, body)``;
    ``(0, reason)`` when nothing answers."""
    try:
        connection = http.client.HTTPConnection(address, 80, timeout=timeout)
        try:
            connection.request("GET", path, headers={"Host": host})
            response = connection.getresponse()
            return response.status, response.read().decode("utf-8", "replace")
        finally:
            connection.close()
    except (OSError, http.client.HTTPException) as error:
        return 0, f"{type(error).__name__}: {error}"


def serve_spec(text: str = "ok", *, startup: int = 0, env: dict[str, Any] | None = None,
               image: str = IMAGE, cpu: float = 0.05, memory: str = "32Mi") -> PodSpec:
    """A busybox httpd on 8080 that answers ``text`` (and ``$VER`` is part of the environment) on ``/``;
    ``startup`` seconds of delay before it listens, so a rollout takes a while."""
    delay = f"sleep {startup} && " if startup else ""
    command = (f"{delay}mkdir -p /www && echo '{text}' > /www/index.html && echo started-{text} && "
               "echo warn-line >&2 && exec httpd -f -p 8080 -h /www")
    return PodSpec(image, port=8080, cpu=cpu, memory=memory, health="/", env=env or {}, command=["sh", "-c", command])


def serve_app(app_id: str, text: str = "ok", *, scale: int = 1, host: str | None = None, **kw: Any) -> App:
    routes = [Route(host, https=False)] if host else []
    return App(app_id, pod_spec=serve_spec(text, **kw), scale=scale, routes=routes)


class LiveCase(unittest.TestCase):
    """Base case: one client per class, unique names per test, everything removed afterwards."""

    cluster: Cluster

    @classmethod
    def setUpClass(cls) -> None:
        if not ENDPOINT or not API_KEY:
            raise unittest.SkipTest("NCA_ENDPOINT and NCA_API_KEY are not set")
        cls.cluster = Cluster(ENDPOINT, api_key=API_KEY, timeout="30s")

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "cluster"):
            cls.cluster.close()

    def name(self, stem: str) -> str:
        """A DNS label unique to this test run, at most 40 characters."""
        label = f"{PREFIX}-{stem}-{uuid.uuid4().hex[:6]}"
        self.assertLessEqual(len(label), 63)
        return label

    def own_app(self, app_id: str) -> str:
        """Registers ``app_id`` for removal at the end of the test and returns it."""
        self.addCleanup(self._remove_app, app_id)
        return app_id

    def own_cron(self, cron_id: str) -> str:
        self.addCleanup(self._remove_cron, cron_id)
        return cron_id

    def own_secret(self, name: str) -> str:
        self.addCleanup(self._remove_secret, name)
        return name

    def _remove_app(self, app_id: str) -> None:
        try:
            self.cluster.apps.remove(app_id)
        except Exception:  # noqa: BLE001 - cleanup must not hide the failure of the test
            pass

    def _remove_cron(self, cron_id: str) -> None:
        try:
            for run in self.cluster.crons.runs.list(cron_id=cron_id, state="running"):
                self.cluster.crons.runs.cancel(run.id)
            self.cluster.crons.remove(cron_id)
        except Exception:  # noqa: BLE001
            pass

    def _remove_secret(self, name: str) -> None:
        try:
            self.cluster.secrets.remove(name)
        except Exception:  # noqa: BLE001
            pass

    def deploy_ready(self, *apps: App, timeout: str = "3m"):
        deployment = self.cluster.deploy(*apps)
        for app in apps:
            self.own_app(app.id)
        deployment.wait_ready(timeout=timeout)
        return deployment

    def ingress(self, host: str, needle: str, *, timeout: float = 60.0) -> str:
        """Waits until every ingress machine answers ``host`` with a body containing ``needle``."""
        if not ROUTE_HOSTS:
            self.skipTest("NCA_ROUTE_HOSTS is not set")

        def check() -> str:
            bodies = []
            for address in ROUTE_HOSTS:
                status, body = http_get(address, host)
                if status != 200 or needle not in body:
                    return ""
                bodies.append(body)
            return bodies[0]

        return wait_until(check, timeout, f"{host} to answer {needle!r} on every ingress machine")

    def revision(self) -> int:
        return self.cluster.status().revision

    def random_suffix(self) -> str:
        return f"{random.randrange(10**6):06d}"
