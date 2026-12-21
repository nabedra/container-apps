"""The README's Python blocks compile and name only what exists.

Records covered (launch blockers marked *): PYCMP-005* (documentation examples work), PYCOR-023 (every name the
README imports is exported), PYCOR-012 (every call matches the signature), SDK-01..19 as far as the README shows
them.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import ast
import inspect
import re
import unittest
from pathlib import Path

import nabedra_container_apps as nca

README = Path(__file__).resolve().parents[1] / "README.md"
FENCE = "`" * 3
BLOCK = re.compile("^" + FENCE + r"(\w*)\n(.*?)^" + FENCE, re.S | re.M)
TEXT = README.read_text(encoding="utf-8")
BLOCKS = [(lang, body) for lang, body in BLOCK.findall(TEXT)]
PYTHON = [body for lang, body in BLOCKS if lang in ("python", "py")]


class ReadmeStaticTests(unittest.TestCase):
    def test_pycmp_005_there_are_the_blocks_we_expect_and_every_python_block_compiles(self) -> None:
        self.assertGreaterEqual(len(PYTHON), 10)
        for index, body in enumerate(PYTHON):
            with self.subTest(index):
                compile(body, f"README block {index}", "exec")

    def test_pycor_023_every_imported_name_is_exported_by_the_package_root(self) -> None:
        names: set[str] = set()
        for body in PYTHON:
            for node in ast.walk(ast.parse(body)):
                if isinstance(node, ast.ImportFrom) and node.module == "nabedra_container_apps":
                    names.update(alias.name for alias in node.names)
        self.assertGreaterEqual(len(names), 10)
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
        self.assertGreaterEqual(checked, 18)

    def test_pycor_012_the_methods_run_on_a_deployment_exist(self) -> None:
        for name in ("wait_ready", "status"):
            self.assertTrue(hasattr(nca.Deployment, name))
        for body in PYTHON:
            for name in re.findall(r"\)\.(\w+)\(", body):
                if name in ("wait_ready", "status"):
                    self.assertTrue(hasattr(nca.Deployment, name))

    def test_pycmp_005_the_links_at_the_end_point_at_files_that_exist(self) -> None:
        for target in re.findall(r"\]\((\.\./[^)#]+)\)", TEXT):
            with self.subTest(target):
                self.assertTrue((README.parent / target).resolve().exists(), target)


if __name__ == "__main__":
    unittest.main()
