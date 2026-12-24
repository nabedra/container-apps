"""Token issuance and idempotent retry behavior for the SDK's API v3 tests."""

from __future__ import annotations

import copy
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
    def __init__(self, fake: Any) -> None:
        self.fake = fake
        fake.fallback = self.handle
        self.receipts: dict[str, tuple[tuple[str, str, bytes], int, Any]] = {}
        self.tokens: dict[str, dict[str, Any]] = {}
        self.effects: Counter[str] = Counter()
        self.replays = 0
        self._lose: list[_Lose] = []
        self._routes: list[tuple[str, re.Pattern[str], Callable[..., tuple[int, Any]]]] = []
        self._build_routes()

    # -- scripting -------------------------------------------------------------------------------
    def lose_answers(self, method: str, path_regex: str, count: int) -> None:
        """The next ``count`` answers to ``method`` requests whose path matches are lost after the
        daemon applied (or replayed) the write."""
        self._lose.append(_Lose(method.upper(), re.compile(path_regex), count))

    # -- routing ---------------------------------------------------------------------------------
    def _build_routes(self) -> None:
        r = self._routes.append
        add = lambda method, pattern, fn: r((method, re.compile(pattern), fn))  # noqa: E731
        add("POST", r"/v3/tokens", self._token_create)
        add("POST", r"/v3/machines:invite", self._invite)
        add("POST", r"/v3/tokens/([^/:]+):confirm", self._token_confirm)
        add("GET", r"/v3/tokens", self._token_list)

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
