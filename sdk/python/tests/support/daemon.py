"""A small stateful model of the daemon behind a ``FakeCluster``.

It implements the rules of docs/api/v2.md that the collection tests rely on, nothing more:

- a cluster revision counter, ``If-Match`` compare-and-set, no-op detection of identical apps;
- ``PUT /v2/apps/{id}``, ``POST /v2/apps:deploy`` (atomic), remove, start, stop, restart, rollback,
  history, status, ``GET /v2/deployments/{id}`` by the section 10.2 rules;
- idempotency receipts (section 6.1): the same key and request returns the stored answer and applies
  nothing, another request under the same key is ``409``;
- secrets (``set`` / ``rotate``), cron runs (``trigger``), two-step tokens (create inactive, confirm,
  and ``invite``).

Every applied effect is counted in ``effects`` so a test can say "exactly one run exists". A test makes
answers get lost with ``lose_answers``: the write is applied (or replayed) and the connection is then
closed without an answer, the case "the daemon committed, the SDK never read the answer".
"""

from __future__ import annotations

import copy
import json
import re
import secrets as _secrets
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import unquote

from .fake_cluster import Drop, Reply, Request, error

__all__ = ["FakeDaemon"]


@dataclass
class _Lose:
    method: str
    pattern: re.Pattern[str]
    left: int


def _err(status: int, code: str, message: str, path: str | None = None) -> tuple[int, Any]:
    envelope: dict[str, Any] = {"code": code, "message": message, "request_id": "req_" + "0" * 32}
    if path:
        envelope["path"] = path
    return status, {"error": envelope}


class FakeDaemon:
    def __init__(self, fake: Any, *, revision: int = 10) -> None:
        self.fake = fake
        fake.fallback = self.handle
        self.revision = revision
        self.apps: dict[str, dict[str, Any]] = {}
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.deployments: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, tuple[tuple[str, str, bytes], int, Any]] = {}
        self.secrets: dict[str, dict[str, Any]] = {}
        self.runs: list[dict[str, Any]] = []
        self.crons: set[str] = set()
        self.tokens: dict[str, dict[str, Any]] = {}
        self.effects: Counter[str] = Counter()
        self.replays = 0
        self.polls = 0
        # How a new generation reports on the first polls: ``pending`` polls, then ``rolling_out``
        # polls, then ``ready``. ``hold`` keeps every status poll in one state.
        self.pending_polls = 0
        self.rolling_polls = 0
        self.hold: str | None = None
        self.failed: dict[tuple[str, int], str] = {}
        self._counter = 100
        self._lose: list[_Lose] = []
        self._routes: list[tuple[str, re.Pattern[str], Callable[..., tuple[int, Any]]]] = []
        self._build_routes()

    # -- scripting -------------------------------------------------------------------------------
    def lose_answers(self, method: str, path_regex: str, count: int) -> None:
        """The next ``count`` answers to ``method`` requests whose path matches are lost after the
        daemon applied (or replayed) the write."""
        self._lose.append(_Lose(method.upper(), re.compile(path_regex), count))

    def next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}{self._counter}"

    # -- routing ---------------------------------------------------------------------------------
    def _build_routes(self) -> None:
        r = self._routes.append
        add = lambda method, pattern, fn: r((method, re.compile(pattern), fn))  # noqa: E731
        add("GET", r"/v2/cluster/status", self._cluster_status)
        add("POST", r"/v2/apps:deploy", self._deploy_batch)
        add("PUT", r"/v2/apps/([^/:]+)", self._put_app)
        add("DELETE", r"/v2/apps/([^/:]+)", self._remove_app)
        add("POST", r"/v2/apps/([^/:]+):(start|stop)", self._start_stop)
        add("POST", r"/v2/apps/([^/:]+):restart", self._restart)
        add("POST", r"/v2/apps/([^/:]+):rollback", self._rollback)
        add("GET", r"/v2/apps/([^/:]+)/status", self._app_status)
        add("GET", r"/v2/apps/([^/:]+)/history", self._app_history)
        add("GET", r"/v2/apps/([^/:]+)", self._get_app)
        add("GET", r"/v2/deployments/([^/]+)", self._deployment_status)
        add("PUT", r"/v2/secrets/([^/:]+)", self._secret_set)
        add("POST", r"/v2/secrets/([^/:]+):rotate", self._secret_rotate)
        add("PUT", r"/v2/crons/([^/:]+)", self._put_cron)
        add("POST", r"/v2/crons/([^/:]+)/runs", self._trigger)
        add("GET", r"/v2/runs", self._list_runs)
        add("GET", r"/v2/runs/([^/:]+)", self._get_run)
        add("POST", r"/v2/tokens", self._token_create)
        add("POST", r"/v2/machines:invite", self._invite)
        add("POST", r"/v2/tokens/([^/:]+):confirm", self._token_confirm)
        add("GET", r"/v2/tokens", self._token_list)

    def handle(self, request: Request) -> Any:
        for method, pattern, fn in self._routes:
            if request.method != method:
                continue
            match = pattern.fullmatch(request.path)
            if match is None:
                continue
            args = [unquote(group) for group in match.groups()]
            if method == "GET":
                status, body = fn(request, *args)
                return Reply(status, body)
            return self._write(request, fn, args)
        return None

    # -- idempotency -----------------------------------------------------------------------------
    def _write(self, request: Request, fn: Callable[..., tuple[int, Any]], args: list[str]) -> Any:
        fingerprint = (request.method, request.target, request.body)
        key = request.key
        if key is not None and key in self.receipts:
            stored, status, body = self.receipts[key]
            if stored != fingerprint:
                return error(409, "conflict", "idempotency key reused for a different request")
            self.replays += 1
            return self._answer(request, status, copy.deepcopy(body))
        status, body = fn(request, *args)
        if key is not None and 200 <= status < 300:
            self.receipts[key] = (fingerprint, status, copy.deepcopy(body))
        return self._answer(request, status, body)

    def _answer(self, request: Request, status: int, body: Any) -> Any:
        for rule in self._lose:
            if rule.left > 0 and rule.method == request.method and rule.pattern.fullmatch(request.path):
                rule.left -= 1
                return Drop()
        return Reply(status, body)

    # -- helpers ---------------------------------------------------------------------------------
    def _cas(self, request: Request) -> tuple[int, Any] | None:
        want = request.headers.get("if-match")
        if want is not None and int(want.strip('"')) != self.revision:
            return _err(409, "conflict", f"expected revision {want} but the cluster is at {self.revision}")
        return None

    def _deployment(self, kind: str, resource: str, action: str, targets: dict[str, int], changes: list[Any]) -> dict[str, Any]:
        number = len(self.deployments) + 1000
        deployment_id = f"d-{number}"
        self.deployments[deployment_id] = {
            "kind": kind, "resource": resource, "targets": dict(targets), "polls": 0, "revision": self.revision,
        }
        return {
            "id": deployment_id, "kind": kind, "resource_id": resource,
            "app_id": resource if kind == "app" else None, "revision": self.revision, "action": action,
            "changes": changes,
        }

    @staticmethod
    def _change(action: str, app_id: str, rollout: bool) -> dict[str, Any]:
        return {"action": action, "kind": "app", "resource_id": app_id, "requires_rollout": rollout,
                "diff": {"pod_spec.image": {"before": None, "after": "x"}}}

    def _upsert(self, spec: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        """Applies one app; returns ``(action, change or None)`` without touching the revision."""
        app_id = spec["id"]
        current = self.apps.get(app_id)
        if current is not None and current["spec"] == spec:
            return "unchanged", None
        if current is None:
            self.apps[app_id] = {"spec": copy.deepcopy(spec), "generation": 1, "stopped": False, "revision": 0}
            return "created", self._change("create", app_id, True)
        current["spec"] = copy.deepcopy(spec)
        current["generation"] += 1
        return "updated", self._change("update", app_id, True)

    def _record(self, app_id: str) -> None:
        app = self.apps[app_id]
        app["revision"] = self.revision
        self.history.setdefault(app_id, []).insert(0, {
            "id": self.revision, "kind": "app", "resource_id": app_id, "created_at": 1765275243000,
            "spec": copy.deepcopy(app["spec"]), "resolved_images": {},
        })

    # -- apps ------------------------------------------------------------------------------------
    def _cluster_status(self, request: Request) -> tuple[int, Any]:
        return 200, {"id": "c", "name": "fake", "revision": self.revision, "leader_id": "00000000000000a1",
                     "voter_ids": ["00000000000000a1"], "quorum_available": True, "machine_count": 1,
                     "app_count": len(self.apps), "pod_count": 0}

    def _put_app(self, request: Request, app_id: str) -> tuple[int, Any]:
        conflict = self._cas(request)
        if conflict:
            return conflict
        spec = request.json()
        if spec.get("id") != app_id:
            return _err(400, "invalid", "id: must equal the path id", "id")
        action, change = self._upsert(spec)
        if change is not None:
            self.revision += 1
            self._record(app_id)
            self.effects["revision"] += 1
        targets = {app_id: self.apps[app_id]["generation"]}
        return 200, self._deployment("app", app_id, action, targets, [change] if change else [])

    def _deploy_batch(self, request: Request) -> tuple[int, Any]:
        conflict = self._cas(request)
        if conflict:
            return conflict
        specs = request.json().get("apps", [])
        if not specs:
            return _err(400, "invalid", "apps: pass at least one app", "apps")
        seen: set[str] = set()
        for index, spec in enumerate(specs):
            if spec["id"] in seen:
                return _err(400, "invalid", f"apps[{index}].id: duplicate", f"apps[{index}].id")
            seen.add(spec["id"])
            if spec.get("pod_spec") and "unpullable" in spec["pod_spec"]["image"]:
                return _err(400, "invalid", f"apps[{index}].pod_spec.image: not found", f"apps[{index}].pod_spec.image")
        outcomes = [self._upsert(spec) for spec in specs]
        changed = [spec["id"] for spec, (action, _) in zip(specs, outcomes) if action != "unchanged"]
        if changed:
            self.revision += 1
            self.effects["revision"] += 1
            for app_id in changed:
                self._record(app_id)
        actions = {action for action, _ in outcomes}
        action = "unchanged" if actions == {"unchanged"} else "created" if actions == {"created"} else "updated"
        targets = {spec["id"]: self.apps[spec["id"]]["generation"] for spec in specs}
        resource = ",".join(sorted(targets))
        changes = [change for _, change in outcomes if change is not None]
        return 200, self._deployment("batch", resource, action, targets, changes)

    def _remove_app(self, request: Request, app_id: str) -> tuple[int, Any]:
        conflict = self._cas(request)
        if conflict:
            return conflict
        if app_id not in self.apps:
            return 200, {"revision": self.revision, "removed": False}
        del self.apps[app_id]
        self.revision += 1
        self.effects["revision"] += 1
        return 200, {"revision": self.revision, "removed": True}

    def _start_stop(self, request: Request, app_id: str, verb: str) -> tuple[int, Any]:
        if app_id not in self.apps:
            return _err(404, "not_found", f"app {app_id} does not exist")
        self.apps[app_id]["stopped"] = verb == "stop"
        return 200, {}

    def _restart(self, request: Request, app_id: str) -> tuple[int, Any]:
        app = self.apps.get(app_id)
        if app is None:
            return _err(404, "not_found", f"app {app_id} does not exist")
        if app["stopped"]:
            return _err(409, "conflict", f"app {app_id} is stopped")
        app["generation"] += 1
        self.effects["rollout"] += 1
        return 200, self._deployment("app", app_id, "restarted", {app_id: app["generation"]}, [])

    def _rollback(self, request: Request, app_id: str) -> tuple[int, Any]:
        conflict = self._cas(request)
        if conflict:
            return conflict
        app = self.apps.get(app_id)
        if app is None:
            return _err(404, "not_found", f"app {app_id} does not exist")
        wanted = request.json().get("revision")
        entry = next((item for item in self.history.get(app_id, []) if item["id"] == wanted), None)
        if entry is None:
            return _err(404, "not_found", f"app {app_id} has no revision {wanted}")
        app["spec"] = copy.deepcopy(entry["spec"])
        app["generation"] += 1
        self.revision += 1
        self.effects["revision"] += 1
        self.effects["rollout"] += 1
        self._record(app_id)
        return 200, self._deployment("app", app_id, "updated", {app_id: app["generation"]},
                                     [self._change("update", app_id, True)])

    def _get_app(self, request: Request, app_id: str) -> tuple[int, Any]:
        app = self.apps.get(app_id)
        if app is None:
            return _err(404, "not_found", f"app {app_id} does not exist")
        return 200, copy.deepcopy(app["spec"])

    def _app_history(self, request: Request, app_id: str) -> tuple[int, Any]:
        if app_id not in self.apps:
            return _err(404, "not_found", f"app {app_id} does not exist")
        return 200, {"items": copy.deepcopy(self.history.get(app_id, [])), "next_page_token": None}

    def _app_status_doc(self, app_id: str, state: str, message: str | None = None) -> dict[str, Any]:
        app = self.apps[app_id]
        scale = app["spec"].get("scale")
        desired = scale if isinstance(scale, int) else 1
        ready = desired if state == "ready" else 0
        return {"app_id": app_id, "revision": app["revision"], "generation": app["generation"],
                "desired_pods": desired, "ready_pods": ready, "running_pods": desired if state != "pending" else 0,
                "pending_pods": desired if state == "pending" else 0, "stopped": app["stopped"], "state": state,
                "message": message}

    def _app_status(self, request: Request, app_id: str) -> tuple[int, Any]:
        if app_id not in self.apps:
            return _err(404, "not_found", f"app {app_id} does not exist")
        return 200, self._app_status_doc(app_id, "ready")

    # -- deployments -----------------------------------------------------------------------------
    def _target_state(self, deployment: dict[str, Any], app_id: str, generation: int) -> tuple[str, str | None]:
        app = self.apps.get(app_id)
        if app is None:
            return "superseded", "app was removed"
        if app["generation"] > generation:
            return "superseded", None
        if app["stopped"]:
            return "stopped", None
        reason = self.failed.get((app_id, generation))
        if reason is not None:
            return "failed", reason
        if self.hold is not None:
            return self.hold, None
        polls = deployment["polls"]
        if polls <= self.pending_polls:
            return "pending", None
        if polls <= self.pending_polls + self.rolling_polls:
            return "rolling_out", None
        return "ready", None

    def _deployment_status(self, request: Request, deployment_id: str) -> tuple[int, Any]:
        deployment = self.deployments.get(deployment_id)
        if deployment is None:
            return _err(404, "not_found", f"deployment {deployment_id} does not exist")
        self.polls += 1
        deployment["polls"] += 1
        states: dict[str, tuple[str, str | None]] = {
            app_id: self._target_state(deployment, app_id, generation)
            for app_id, generation in deployment["targets"].items()
        }
        order = ["failed", "superseded", "stopped"]
        names = [state for state, _ in states.values()]
        overall = next((s for s in order if s in names), None)
        if overall is None:
            overall = "ready" if all(s == "ready" for s in names) else (
                "rolling_out" if any(s in ("rolling_out", "ready") for s in names) else "pending")
        message = next((m for _, (s, m) in states.items() if s == overall and m), None)
        apps = [self._app_status_doc(app_id, state, msg) for app_id, (state, msg) in states.items()
                if app_id in self.apps and state != "superseded"]
        return 200, {"deployment_id": deployment_id, "revision": deployment["revision"], "state": overall,
                     "apps": apps, "message": message}

    # -- secrets, crons, tokens --------------------------------------------------------------------
    def _secret_set(self, request: Request, name: str) -> tuple[int, Any]:
        value = request.json()["value"]
        entry = self.secrets.get(name)
        if entry is None or entry["value"] != value:
            version = 1 if entry is None else entry["version"] + 1
            self.secrets[name] = {"value": value, "version": version}
            self.effects["secret_version"] += 1
        return 200, {"name": name, "version": self.secrets[name]["version"], "updated_at": 1765275243000}

    def _secret_rotate(self, request: Request, name: str) -> tuple[int, Any]:
        entry = self.secrets.get(name)
        if entry is None:
            return _err(404, "not_found", f"secret {name} does not exist")
        entry["value"] = request.json()["value"]
        entry["version"] += 1
        self.effects["secret_version"] += 1
        return 200, {"name": name, "version": entry["version"], "updated_at": 1765275243000}

    def _put_cron(self, request: Request, cron_id: str) -> tuple[int, Any]:
        new = cron_id not in self.crons
        self.crons.add(cron_id)
        if new:
            self.revision += 1
        return 200, self._deployment("cron", cron_id, "created" if new else "unchanged", {}, [])

    def _trigger(self, request: Request, cron_id: str) -> tuple[int, Any]:
        if cron_id not in self.crons:
            return _err(404, "not_found", f"cron {cron_id} does not exist")
        run = {"id": f"r-{len(self.runs) + 1:06x}", "cron_id": cron_id, "revision": self.revision, "attempt": 1,
               "state": "pending", "created_at": 1765275243000 + len(self.runs), "started_at": None,
               "finished_at": None, "exit_code": None, "message": None, "usage": None}
        self.runs.insert(0, run)
        self.effects["run"] += 1
        return 201, dict(run)

    def _list_runs(self, request: Request) -> tuple[int, Any]:
        cron = request.query.get("cron_id", [None])[0]
        items = [run for run in self.runs if cron is None or run["cron_id"] == cron]
        return 200, {"items": copy.deepcopy(items), "next_page_token": None}

    def _get_run(self, request: Request, run_id: str) -> tuple[int, Any]:
        run = next((r for r in self.runs if r["id"] == run_id), None)
        if run is None:
            return _err(404, "not_found", f"run {run_id} does not exist")
        return 200, dict(run)

    def _issue(self, request: Request, scope: str, join: bool) -> tuple[int, Any]:
        token_id = _secrets.token_hex(6)
        value = ("ncaj_" if join else "nca_v1.") + _secrets.token_hex(20)
        token = {"id": token_id, "scope": scope, "value": value, "active": False,
                 "bootstrap": f"#!/bin/sh\nnca join --token-stdin <<'EOF'\n{value}\nEOF\n" if join else None,
                 "expires_at": None, "uses_left": 1 if join else None}
        self.tokens[token_id] = token
        self.effects["token"] += 1
        return 201, {k: token[k] for k in ("id", "scope", "value", "bootstrap", "expires_at", "uses_left")}

    def _token_create(self, request: Request) -> tuple[int, Any]:
        scope = request.json()["scope"]
        return self._issue(request, scope, scope.startswith("join-"))

    def _invite(self, request: Request) -> tuple[int, Any]:
        role = request.json().get("role", "worker")
        return self._issue(request, f"join-as-{role}", True)

    def _token_confirm(self, request: Request, token_id: str) -> tuple[int, Any]:
        token = self.tokens.get(token_id)
        if token is None:
            return _err(404, "not_found", f"token {token_id} does not exist")
        token["active"] = True
        return 200, {"id": token_id, "active": True}

    def _token_list(self, request: Request) -> tuple[int, Any]:
        items = [{"id": t["id"], "scope": t["scope"], "value": None, "bootstrap": None,
                  "expires_at": t["expires_at"], "uses_left": t["uses_left"]}
                 for t in self.tokens.values() if t["active"]]
        return 200, {"items": items, "next_page_token": None}

    # -- views for tests -------------------------------------------------------------------------
    def active_tokens(self) -> list[dict[str, Any]]:
        return [t for t in self.tokens.values() if t["active"]]

    def dump(self) -> str:
        return json.dumps({"revision": self.revision, "apps": sorted(self.apps), "effects": dict(self.effects)})
