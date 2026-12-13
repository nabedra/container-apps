#!/usr/bin/env python3
"""Verify offline artifacts or inspect an installed v3 SDK on a disposable cluster."""

import argparse
import hashlib
import inspect
import json
import sys
import tempfile
import zipfile
from email import message_from_bytes
from importlib import metadata, resources
from pathlib import Path


PACKAGE = "nabedra_container_apps"
DISTRIBUTION = "nabedra-container-apps"
EXPORTS = set("""
    __version__ Cluster Watch Event webhook aws Duration Timeout Size JSONValue JSON
    ContainerAppsError ValidationError AuthenticationError ForbiddenError NotFoundError
    ConflictError UnavailableError TransportError UnknownOutcomeError WaitTimeoutError
    DeploymentError CursorExpiredError App Autoscale Metric Route Volume Job Webhook Secret
    PriceSheet Price Quantity ClusterResources ClusterStatus Metrics Log CheckResult AppStatus
    Pod Machine VolumeStatus JobRun Delivery SecretInfo Source RegistryInfo Token UsageRow CostRow
    Revision Change DeploymentStatus PodState MachineState RunState DeploymentAction
    DeploymentState TokenScope Deployment Preview AppCollection MachineCollection SecretCollection
    RegistryCollection VolumeCollection JobCollection JobRunCollection TokenCollection
    UsageCollection PriceCollection WebhookCollection
""".split())


def emit(event, **details):
    print(json.dumps({"event": event, **details}, sort_keys=True))


def inventory(names):
    return {"missing": sorted(EXPORTS - names), "unexpected": sorted(names - EXPORTS)}


def payload(wheel):
    with zipfile.ZipFile(wheel) as archive:
        return {name: archive.read(name) for name in archive.namelist() if name.startswith(PACKAGE + "/")}


def wheel_metadata(wheel):
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            if name.endswith("/METADATA"):
                distribution = message_from_bytes(archive.read(name))
            if name.endswith("/WHEEL"):
                tags = message_from_bytes(archive.read(name)).get_all("Tag")
    return {
        "version": distribution["Version"], "dependencies": distribution.get_all("Requires-Dist", []),
        "tags": tags, "requires_python": distribution["Requires-Python"],
    }


def check_archives(wheel, sdist, rebuilt):
    source, reproduced = payload(wheel), payload(rebuilt)
    typing_marker = PACKAGE + "/py.typed"
    expected_metadata = {"version": "1.2.0", "dependencies": [], "tags": ["py3-none-any"],
                         "requires_python": ">=3.11"}
    with tempfile.TemporaryDirectory() as directory:
        control = Path(directory) / wheel.name
        with zipfile.ZipFile(wheel) as released, zipfile.ZipFile(control, "w") as corrupted:
            for name in released.namelist():
                if name != typing_marker:
                    corrupted.writestr(name, released.read(name))
        omitted_marker_detected = set(source) - set(payload(control)) == {typing_marker}
    checks = {
        "identical_modules": source == reproduced, "typed": typing_marker in source,
        "metadata": wheel_metadata(wheel) == wheel_metadata(rebuilt) == expected_metadata,
        "missing_marker_control": omitted_marker_detected,
        "stale_export_control": inventory(EXPORTS | {"PodSpec"})["unexpected"] == ["PodSpec"],
    }
    emit("artifacts", metadata=wheel_metadata(wheel), files=sorted(source), checks=checks,
         hashes={name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in
                 (("wheel", wheel), ("sdist", sdist), ("rebuilt_wheel", rebuilt))})
    return all(checks.values())


def signature_diff(callable_, positional, keywords="", *, required="", variadic=None, defaults=None):
    result = []
    parameters = inspect.signature(callable_).parameters
    groups = {
        "positional": (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD),
        "keywords": (inspect.Parameter.KEYWORD_ONLY,), "variadic": (inspect.Parameter.VAR_POSITIONAL,),
    }
    for kind, expected in (("positional", positional.split()), ("keywords", keywords.split()),
                           ("variadic", [] if variadic is None else [variadic])):
        actual = [p.name for p in parameters.values() if p.kind in groups[kind]]
        if actual != expected:
            result.append(f"{kind}: {actual!r}; expected {expected!r}")
    actual_required = [
        p.name for p in parameters.values() if p.default == inspect.Parameter.empty
        and p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    ]
    if actual_required != required.split():
        result.append(f"required: {actual_required!r}; expected {required.split()!r}")
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        result.append("unexpected variadic keywords")
    for field, expected in (defaults or {}).items():
        if field not in parameters or parameters[field].default != expected:
            result.append(f"default of {field!r}; expected {expected!r}")
    return result


def check_install(args):
    import nabedra_container_apps as nca

    version = metadata.version(DISTRIBUTION)
    cluster = nca.Cluster(args.endpoint, api_key=args.key_file.read_text().strip())
    common = ("image command env reserved_cpu max_cpu reserved_memory max_memory files "
              "stop_timeout labels requires connects_to")
    contracts = {
        "Cluster": (nca.Cluster, "endpoint", "api_key timeout", "endpoint api_key"),
        "App": (nca.App, "id", common + " port health metrics_port routes volumes scale max_runtime", "id image"),
        "Job": (nca.Job, "id", common + " schedule timezone on infrastructure timeout retries overlap", "id image"),
        "Event.from_env": (nca.Event.from_env, "", "", ""),
        "aws.infra": (nca.aws.infra, "", "image subnets launch_template id min_machines max_machines instance_types efs",
                      "image subnets launch_template"),
        "jobs.run": (cluster.jobs.run, "job_id", "", "job_id"),
        "jobs.runs.wait": (cluster.jobs.runs.wait, "run_id", "timeout", "run_id"),
        "apps.sources": (cluster.apps.sources, "app_id", "", "app_id"),
        "apps.set_max_runtime": (cluster.apps.set_max_runtime, "app_id duration", "", "app_id duration"),
        "apps.remove": (cluster.apps.remove, "app_id", "disconnect if_version", "app_id"),
        "apps.rollback": (cluster.apps.rollback, "app_id revision", "if_version", "app_id revision"),
        "machines.get": (cluster.machines.get, "machine_id", "", "machine_id"),
        "volumes.get": (cluster.volumes.get, "volume_id", "", "volume_id"),
        "volumes.list": (cluster.volumes.list, "", "state app_id", ""),
        "volumes.remove": (cluster.volumes.remove, "volume_id", "", "volume_id"),
        "volumes.done": (cluster.volumes.done, "request_id", "external_id nfs device", "request_id"),
        "volumes.failed": (cluster.volumes.failed, "request_id message", "", "request_id message"),
    }
    signatures = {name: signature_diff(item, positional, keywords, required=required)
                  for name, (item, positional, keywords, required) in contracts.items()}
    signatures["Cluster.deploy"] = signature_diff(
        cluster.deploy, "", "refresh_images dry_run adopt", variadic="resources",
        defaults={"refresh_images": False, "dry_run": False, "adopt": None},
    )
    removed = {
        nca: "PodSpec Cron Handler Connection",
        cluster: "crons connections images",
        cluster.apps: "deploy deliveries",
        cluster.jobs: "deploy",
        cluster.webhooks: "deploy",
        cluster.prices: "deploy",
        cluster.machines: "status resources",
        cluster.secrets: "rotate",
        cluster.volumes: "created attached detached resized deleted create_done attach_done detach_done resize_done delete_done",
    }
    stale = [name for obj, names in removed.items() for name in names.split() if hasattr(obj, name)]
    exported = inventory(set(nca.__all__))
    status = cluster.status()
    factory = nca.aws.infra(image=args.image, launch_template="fixture-template",
                           subnets={"test-1a": "subnet-abc"})
    factory_spec = factory.to_dict()
    shared = {
        "version": version == nca.__version__ == "1.2.0",
        "isolated_import": Path(nca.__file__).is_relative_to(Path(sys.prefix).resolve()),
        "typed": resources.files(nca).joinpath("py.typed").is_file(),
        "dependency_free": not metadata.requires(DISTRIBUTION),
        "exports": not any(exported.values()), "signatures": not any(signatures.values()),
        "removed": not stale, "cluster": bool(status.id),
        "aws_factory": isinstance(factory, nca.Job) and factory_spec["image"] == args.image
        and factory_spec["id"] == "aws" and factory_spec["infrastructure"]
        and factory_spec["on"] == ["capacity.needed", "machine.idle", "volume.*"]
        and factory_spec["reserved_cpu"] == 0.1 and factory_spec["reserved_memory"] == 128 * 2**20
        and factory_spec["timeout"] == 900_000,
    }
    emit("installed", artifact=args.artifact, interpreter=sys.version.split()[0], version=version,
         endpoint=cluster.endpoint, cluster_id=status.id, checks=shared, export_diff=exported,
         signature_diff={name: diff for name, diff in signatures.items() if diff}, stale=stale)
    cluster.close()
    return all(shared.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="check", required=True)
    archives = subs.add_parser("archives")
    for label in ("wheel", "sdist", "rebuilt"):
        archives.add_argument(label, type=Path)
    installed = subs.add_parser("installed")
    installed.add_argument("artifact", choices=("wheel", "sdist"))
    installed.add_argument("--endpoint", required=True)
    installed.add_argument("--key-file", required=True, type=Path)
    installed.add_argument("--image", required=True)
    args = parser.parse_args()
    if args.check == "archives":
        ok = check_archives(args.wheel, args.sdist, args.rebuilt)
    else:
        ok = check_install(args)
    return int(not ok)


if __name__ == "__main__":
    raise SystemExit(main())
