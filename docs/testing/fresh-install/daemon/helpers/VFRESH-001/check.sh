#!/usr/bin/env bash
# Run from a clean Linux clone. The source inspection covers this baseline.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
git rev-parse HEAD
python3 --version
rustc --version
cargo --version
(
    cd daemon
    cargo test --locked --features integration-faults --tests --no-run
    sha256sum "${CARGO_TARGET_DIR:-target}/debug/nca"
)
python3 - <<'PY'
import json
import re
import tomllib
from pathlib import Path

src = Path("daemon/src")
version = tomllib.loads(Path("daemon/Cargo.toml").read_text())["package"]["version"]
sources = json.loads(Path("scripts/release/updates_from.json").read_text())
if sources != {version: []}:
    raise SystemExit(f"Unexpected update sources: {sources}")
print(f"Baseline {version} accepts no predecessor")

retired = re.compile(r'(?i)\bcaddy\w*|wake_listen|ScalePodBounded|ActivateCronReplay|'
                     r'\w+_protocol_active\(|\bv[12]_removed\(')
for file in src.rglob("*.rs"):
    text = file.read_text()
    if retired.search(text):
        raise SystemExit(f"Review a retired ingress or protocol reference in {file}")
    if file.is_relative_to(src / "api") and re.search(r'"/v[12](?:/|"|:)', text):
        raise SystemExit(f"Review an old API path in {file}")
for file, marks in {
    "api/mod.rs": ["admin::router("],
    "api/admin/mod.rs": ['"/v3/info"'],
    "update/release.rs": [".verify(manifest, &signature)", "self.updates_from.iter()", "Ordering::Greater"],
    "update/machine.rs": ["signed.verify()?", "go_back(&files, &swap)", "restore(&swap.binary)?"],
    "update/cluster.rs": ["24 * 60 * 60", "next_check(&cluster, base)", "Release::verified(&manifest, &signature)"],
}.items():
    text = (src / file).read_text()
    for mark in marks:
        if mark not in text:
            raise SystemExit(f"Review {file} for {mark}")
    print(f"{file}  {', '.join(marks)}")
PY
(
    cd sdk/python
    python3 -m unittest discover -s tests -v
)
(
    cd daemon
    cargo test --locked --features integration-faults --test v3_certificates -- selection_and_render --exact
    cargo test --locked --features integration-faults --test v3_machine_scale -- --test-threads=1
)
