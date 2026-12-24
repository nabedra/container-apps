"""Builds the file tree of the image in ``/out`` (see ``Dockerfile``). People wait for the first call to
AWS, on a controller that gives a run a tenth of a core at worst, so everything that costs start time
and is never used stays out:

- Amazon's library describes 400 services. Ours need two of them, and of those only the calls that
  ``policies/*.json`` allow. The descriptions are cut to these calls. The code of the library stays as
  it is. A call that is missing in a policy also fails here, not only on AWS.
- The Python image comes without compiled files, and a container can't keep any. The modules that a
  run loads are compiled here.
"""

from __future__ import annotations

import gzip
import json
import os
import py_compile
import shutil
import sys
import sysconfig
from pathlib import Path
from typing import Any

SITE = Path(sysconfig.get_paths()["purelib"])
STANDARD = Path(sysconfig.get_paths()["stdlib"])
OUT = Path("/out")
SERVICES = {"ec2": "ec2", "efs": "elasticfilesystem"}


def allowed(prefix: str) -> set[str]:
    actions: set[str] = set()
    for path in Path("policies").glob("*.json"):
        for statement in json.loads(path.read_text())["Statement"]:
            given = statement["Action"]
            actions |= {given} if isinstance(given, str) else set(given)
    return {a.split(":")[1] for a in actions if a.startswith(prefix + ":")}


def shapes_of(found: Any) -> set[str]:
    if isinstance(found, dict):
        own = {found["shape"]} if isinstance(found.get("shape"), str) else set()
        return own.union(*(shapes_of(v) for v in found.values()))
    if isinstance(found, list):
        return set().union(*(shapes_of(v) for v in found))
    return set()


def cut(model: dict[str, Any], calls: set[str]) -> dict[str, Any]:
    model["operations"] = {k: v for k, v in model["operations"].items() if k in calls}
    wanted: set[str] = set()
    new = shapes_of(model["operations"])
    while new:
        wanted |= new
        new = set().union(*(shapes_of(model["shapes"][name]) for name in new)) - wanted
    model["shapes"] = {k: v for k, v in model["shapes"].items() if k in wanted}
    return model


def without_documentation(found: Any) -> Any:
    if isinstance(found, dict):
        return {k: without_documentation(v) for k, v in found.items() if not (k == "documentation" and isinstance(v, str))}
    return [without_documentation(v) for v in found] if isinstance(found, list) else found


def slim() -> None:
    data = SITE / "botocore" / "data"
    for service in data.iterdir():
        if service.is_dir() and service.name not in SERVICES:
            shutil.rmtree(service)
    for service, prefix in SERVICES.items():
        versions = sorted(p for p in (data / service).iterdir() if p.is_dir())
        for old in versions[:-1]:
            shutil.rmtree(old)
        for path in list(versions[-1].iterdir()):
            if path.name.startswith("examples"):
                path.unlink()
            elif path.name.startswith("service-2.json"):
                raw = gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_bytes()
                path.unlink()
                model = cut(without_documentation(json.loads(raw)), allowed(prefix))
                path.with_name("service-2.json").write_text(json.dumps(model, separators=(",", ":")))
    for name in ("pip", "setuptools", "wheel"):
        for path in SITE.glob(f"{name}*"):
            shutil.rmtree(path) if path.is_dir() else path.unlink()


def load_everything() -> list[Path]:
    """The files a run loads, found by doing what a run does up to a call that nobody answers."""
    os.environ.update(AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x", AWS_REGION="us-east-1", AWS_MAX_ATTEMPTS="1",
                      AWS_ENDPOINT_URL="http://127.0.0.1:1")
    from botocore.exceptions import BotoCoreError

    from nca_aws import __main__  # noqa: F401
    from nca_aws.aws import Aws

    aws = Aws()
    for call in (aws.ec2.describe_instances, lambda: aws.efs.describe_access_points(FileSystemId="fs-1")):
        try:
            call()
        except BotoCoreError:
            pass
    return [Path(m.__file__) for m in list(sys.modules.values()) if getattr(m, "__file__", None)]


def main() -> None:
    slim()
    sys.dont_write_bytecode = True
    used = {p for p in load_everything() if p.suffix == ".py" and p.is_relative_to(STANDARD)}
    shutil.copytree(SITE, OUT / SITE.relative_to("/"), ignore=shutil.ignore_patterns("__pycache__"))
    for source in sorted(used | set(SITE.rglob("*.py"))):
        cached = OUT / source.relative_to("/").parent / "__pycache__" / f"{source.stem}.{sys.implementation.cache_tag}.pyc"
        cached.parent.mkdir(parents=True, exist_ok=True)
        # Unchecked, because the file times of the final image are not those of this one.
        py_compile.compile(str(source), cfile=str(cached), dfile=str(source), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
    command = OUT / "usr/local/bin/nca-aws"
    command.parent.mkdir(parents=True)
    # -I: nothing in the environment of the job changes which code runs.
    command.write_text("#!/usr/local/bin/python3 -I\nimport sys\n\nfrom nca_aws.__main__ import main\n\nsys.exit(main())\n")
    command.chmod(0o755)


main()
