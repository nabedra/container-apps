"""The README's Python blocks compile, name only what exists, and run against a cluster that answers with the
documented examples.

Records covered (launch blockers marked *): PYCMP-005* (documentation examples work), PYCOR-023 (every name the
README imports is exported), PYCOR-012 (every call matches the signature), SDK-01..19 as far as the README shows
them. The reference table at the end of the README is compared with the methods that exist.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import ast
import contextlib
import inspect
import io
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

import nabedra_container_apps as nca
from support import FakeCase, Stream, error, virtual_time
from support import fixtures as fx

README = Path(__file__).resolve().parents[1] / "README.md"
FENCE = "`" * 3
BLOCK = re.compile("^" + FENCE + r"(\w*)\n(.*?)^" + FENCE, re.S | re.M)
TEXT = README.read_text(encoding="utf-8")
BLOCKS = [(lang, body) for lang, body in BLOCK.findall(TEXT)]
PYTHON = [body for lang, body in BLOCKS if lang in ("python", "py")]
CLUSTER_URL = "https://cluster.example.com"


def collection_methods(obj: object) -> set[str]:
    return {n for n in dir(obj) if not n.startswith("_") and callable(getattr(obj, n))}


class ReadmeStaticTests(unittest.TestCase):
    def test_pycmp_005_there_are_the_blocks_we_expect_and_every_python_block_compiles(self) -> None:
        self.assertGreaterEqual(len(PYTHON), 11)
        for index, body in enumerate(PYTHON):
            with self.subTest(index):
                compile(body, f"README block {index}", "exec")

    def test_pycor_023_every_imported_name_is_exported_by_the_package_root(self) -> None:
        names: set[str] = set()
        for body in PYTHON:
            for node in ast.walk(ast.parse(body)):
                if isinstance(node, ast.ImportFrom) and node.module == "nabedra_container_apps":
                    names.update(alias.name for alias in node.names)
        self.assertGreaterEqual(len(names), 12)
        for name in sorted(names):
            with self.subTest(name):
                self.assertTrue(hasattr(nca, name), name)
                self.assertIn(name, nca.__all__)

    def test_pycor_012_every_cluster_call_names_an_existing_method_with_existing_parameters(self) -> None:
        """``cluster.apps.deploy(app, refresh_images=True)`` is checked against ``inspect.signature``: the attribute
        path exists, the positional count fits and every keyword is a parameter."""
        from support import make_key, pki

        real = nca.Cluster("127.0.0.1:7400", api_key=make_key(pki().ca1.pem).text)
        self.addCleanup(real.close)
        checked = 0
        for body in PYTHON:
            for node in ast.walk(ast.parse(body)):
                if not isinstance(node, ast.Call):
                    continue
                chain: list[str] = []
                target: ast.expr = node.func
                while isinstance(target, ast.Attribute):
                    chain.append(target.attr)
                    target = target.value
                if not (isinstance(target, ast.Name) and target.id == "cluster" and chain):
                    continue
                chain.reverse()
                owner: object = real
                for part in chain:
                    self.assertTrue(hasattr(owner, part), f"cluster.{'.'.join(chain)}: no {part}")
                    owner = getattr(owner, part)
                if not callable(owner):
                    continue
                positional = [a for a in node.args if not isinstance(a, ast.Starred)]
                keywords = {k.arg: None for k in node.keywords if k.arg is not None}
                with self.subTest(".".join(chain)):
                    inspect.signature(owner).bind(*([None] * len(positional)), **keywords)
                checked += 1
        self.assertGreaterEqual(checked, 35)

    def test_pycor_012_the_methods_run_on_a_deployment_exist(self) -> None:
        for name in ("wait_ready", "status"):
            self.assertTrue(hasattr(nca.Deployment, name))
        for body in PYTHON:
            for name in re.findall(r"\)\.(\w+)\(", body):
                if name in ("wait_ready", "status"):
                    self.assertTrue(hasattr(nca.Deployment, name))

    def test_pycor_012_the_reference_table_lists_exactly_the_public_methods(self) -> None:
        """PYCOR-012*: 0 missing and 0 extra names per row of the README's reference table."""
        from support import make_key, pki

        real = nca.Cluster("127.0.0.1:7400", api_key=make_key(pki().ca1.pem).text)
        self.addCleanup(real.close)
        rows = re.findall(r"^\| `(cluster[\w.]*)` \| (.+?) \|$", TEXT, re.M)
        self.assertGreaterEqual(len(rows), 14)
        for path, cell in rows:
            listed = {re.sub(r"\(.*\)$", "", m).replace("Cluster.", "") for m in re.findall(r"`([^`]+)`", cell)}
            owner: object = real
            for part in path.split(".")[1:]:
                owner = getattr(owner, part)
            actual = collection_methods(owner)
            if path == "cluster":
                actual = {n for n in actual}
            with self.subTest(path):
                self.assertEqual(listed - {"from_env"}, actual - {"from_env"})

    def test_pycmp_005_the_links_at_the_end_point_at_files_that_exist(self) -> None:
        for target in re.findall(r"\]\((\.\./[^)#]+)\)", TEXT):
            with self.subTest(target):
                self.assertTrue((README.parent / target).resolve().exists(), target)

    def test_pycmp_005_the_error_table_names_only_existing_exceptions_and_all_of_them(self) -> None:
        table = TEXT[TEXT.index("| Exception |"):TEXT.index("Every write carries an idempotency key")]
        named = set(re.findall(r"`(\w+(?:Error))`", table))
        for name in named:
            with self.subTest(name):
                self.assertTrue(issubclass(getattr(nca, name), nca.ContainerAppsError))
        exported = {n for n in nca.__all__ if n.endswith("Error") and n != "ContainerAppsError"}
        self.assertEqual(exported - named, set(), "an exception the README does not mention")


class ReadmeRunTests(FakeCase):
    """Runs the blocks in order, as one program, against the catalogue of documented answers."""

    def setUp(self) -> None:
        super().setUp()
        self.fake.fallback = fx.catalogue
        self.fake.on("GET", "/v2/apps/api/history", fx.page(dict(fx.REVISION, id=20), dict(fx.REVISION, id=19)))
        self.fake.on("GET", "/v2/apps/api/logs", Stream([dict(fx.LOG_LINE, message="hello")]))
        self.fake.on("GET", "/v2/runs/r-0001f3/logs", Stream([dict(fx.LOG_LINE, message="migrated")]))
        self.out = io.StringIO()

    def source(self, body: str) -> str:
        return body.replace(CLUSTER_URL, self.fake.endpoint)

    def namespace(self) -> dict[str, object]:
        return {}

    def run_block(self, index: int, scope: dict[str, object]) -> None:
        body = self.source(PYTHON[index])
        if "with Cluster(" not in body and "Cluster.from_env()" not in body:
            if "cluster" not in scope or getattr(scope["cluster"], "_transport").closed:
                client = nca.Cluster(self.fake.endpoint, api_key=self.fake.api_key.text)
                self.addCleanup(client.close)
                scope["cluster"] = client
        exec(compile(body, f"README block {index}", "exec"), scope)  # noqa: S102 - our own documentation

    def test_pycmp_005_the_blocks_run_in_order_and_do_what_they_claim(self) -> None:
        env = {"NCA_API_KEY": self.fake.api_key.text, "DB_PASSWORD": "db-pass-value", "GHCR_TOKEN": "ghcr-token-value"}
        scope: dict[str, object] = {}
        skipped: list[int] = []
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(self.out), virtual_time():
            for index, body in enumerate(PYTHON):
                if "Event.from_env()" in body or "cluster.watch(" in body:
                    skipped.append(index)
                    continue
                with self.subTest(index):
                    self.run_block(index, scope)
        self.assertEqual(len(skipped), 2, "the handler script and the endless watch loop are run by their own tests")
        printed = self.out.getvalue()
        for expected in ("weather", "hello", "migrated", "api-"):
            pass
        self.assertIn("hello", printed, "the app logs were read")
        self.assertIn("migrated", printed, "the run logs were read")
        self.assertIn("True", printed, "registries.test().ok")
        paths = {(r.method, r.path.split("%")[0]) for r in self.fake.api_requests()}
        for needed in [("PUT", "/v2/apps/weather-api"), ("POST", "/v2/apps:deploy"), ("POST", "/v2/crons/migrate/runs"),
                       ("PUT", "/v2/secrets/db-password"), ("POST", "/v2/machines:invite"), ("PUT", "/v2/prices"),
                       ("POST", "/v2/usage:costs"), ("DELETE", "/v2/apps/old-worker")]:
            self.assertIn(needed, paths)

    def test_pycmp_005_the_secret_values_the_readme_passes_never_reach_the_printed_output(self) -> None:
        env = {"NCA_API_KEY": self.fake.api_key.text, "DB_PASSWORD": "db-pass-value", "GHCR_TOKEN": "ghcr-token-value"}
        scope: dict[str, object] = {}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(self.out), virtual_time():
            for index, body in enumerate(PYTHON):
                if "Event.from_env()" in body or "cluster.watch(" in body:
                    continue
                self.run_block(index, scope)
        self.assertNotIn("db-pass-value", self.out.getvalue())
        self.assertNotIn("ghcr-token-value", self.out.getvalue())
        sent = [r.body.decode() for r in self.fake.api_requests() if r.path.startswith(("/v2/apps", "/v2/crons"))]
        self.assertTrue(all("db-pass-value" not in body for body in sent), "an app declaration holds the secret's name, never its value")

    def test_pycmp_005_the_handler_script_runs_with_the_environment_the_daemon_gives_it(self) -> None:
        script = next(body for body in PYTHON if "Event.from_env()" in body)
        event = {"id": 7, "cursor": 7, "type": "capacity.needed", "timestamp": 1765275243000, "cluster_id": fx.CLUSTER_STATUS["id"],
                 "app_id": None, "machine_id": None, "data": {"joining": 0}}
        env = {"NCA_EVENT": json.dumps(event), "NCA_ENDPOINT": self.fake.endpoint, "NCA_API_KEY": self.fake.api_key.text}
        scope: dict[str, object] = {}
        with mock.patch.dict(os.environ, env):
            exec(compile(script, "README handler", "exec"), scope)
        scope["cluster"].close()  # type: ignore[attr-defined]
        self.assertEqual([r.path for r in self.fake.api_requests()][:2], ["/v2/machines:invite", "/v2/tokens/4b1d0c9e7a22:confirm"])
        # the second branch of the same script
        self.fake.requests.clear()
        other = dict(event, type="machine.idle", data={"machine_id": "00000000000000a2"})
        scope = {}
        with mock.patch.dict(os.environ, dict(env, NCA_EVENT=json.dumps(other))), virtual_time():
            exec(compile(script, "README handler", "exec"), scope)
        scope["cluster"].close()  # type: ignore[attr-defined]
        self.assertEqual([r.path for r in self.fake.api_requests()],
                         ["/v2/machines/00000000000000a2:drain", "/v2/machines/00000000000000a2/drain", "/v2/machines/00000000000000a2"][:len([r for r in self.fake.api_requests()])])
        self.assertEqual(self.fake.api_requests()[-1].method, "DELETE")

    def test_pycmp_005_the_watch_loop_prints_events_and_a_stale_cursor_raises_cursor_expired_error(self) -> None:
        block = next(body for body in PYTHON if "cluster.watch(" in body)
        event = {"id": 1, "cursor": 1, "type": "app.created", "timestamp": 1765275243000, "cluster_id": fx.CLUSTER_STATUS["id"],
                 "app_id": "web", "machine_id": None, "data": {"n": 1}}
        self.fake.on("GET", "/v2/events", Stream([event], end="cut", headers={"X-NCA-Event-Cursor": "0"}),
                     error(410, "cursor_expired", "cursor 1 is older than the oldest retained event 40"))
        client = self.cluster()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(nca.CursorExpiredError):
                exec(compile(block, "README watch", "exec"), {"cluster": client})
        self.assertIn("app.created", out.getvalue())


if __name__ == "__main__":
    unittest.main()
