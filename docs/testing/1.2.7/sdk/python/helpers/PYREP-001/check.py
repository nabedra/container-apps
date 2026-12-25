#!/usr/bin/env python3
"""PYREP-001: compare App.replace with independent constructor calls."""
import argparse
from collections.abc import Mapping
from contextlib import contextmanager
import copy
import inspect
from pathlib import Path
import sys
from unittest.mock import patch

import nabedra_container_apps as sdk
from nabedra_container_apps import App, Autoscale, Cluster, Login, Metric, PrivateImage, Route, Secret, Volume
from nabedra_container_apps._transport import Transport

FIELDS = tuple(inspect.signature(App).parameters)


def compare_value(actual, expected, path):
    assert type(actual) is type(expected), f"{path}: types differ"
    if isinstance(expected, Mapping):
        assert actual.keys() == expected.keys(), f"{path}: replacement keys differ"
        for key in expected:
            compare_value(actual[key], expected[key], f"{path}[{key!r}]")
    elif isinstance(expected, tuple):
        assert len(actual) == len(expected), f"{path}: replacement sequence length differs"
        for index, value in enumerate(expected):
            compare_value(actual[index], value, f"{path}[{index}]")
    else:
        assert actual == expected, f"{path}: public field values differ"
        if hasattr(expected, "to_dict"):
            assert actual.to_dict() == expected.to_dict(), f"{path}: nested wire values differ"
            for name in vars(expected):
                if not name.startswith("_"):
                    compare_value(getattr(actual, name), getattr(expected, name), f"{path}.{name}")


def compare_declaration(actual, expected, replacement_fields=()):
    assert type(actual) is type(expected) is App
    for name in replacement_fields:
        compare_value(getattr(actual, name), getattr(expected, name), name)
    for name in FIELDS:
        compare_value(getattr(actual, name), getattr(expected, name), name)
    assert actual.to_dict() == expected.to_dict(), "declaration wire values differ"


def compare_copy(source, actual, expected, replacement_fields=()):
    assert actual is not source, "replace returned its source"
    compare_declaration(actual, expected, replacement_fields)
    assert actual.version is None, "replacement carries server version metadata"


def verify_source(source, expected, before, version):
    compare_declaration(source, expected)
    assert source.to_dict() == before and source.version == version, "source snapshot changed"


def arguments():
    return {
        "id": "rich",
        "image": PrivateImage("registry.example.test/team/server:1", credentials=Login(
            username="fixture-user", password=Secret("registry-password"))),
        "command": ["server", "--foreground"],
        "env": {"OLD_ENV": "old-value", "TOKEN_FILE": Secret("environment-token")},
        "reserved_cpu": 0.4,
        "max_cpu": 0.8,
        "reserved_memory": "192Mi",
        "max_memory": "384Mi",
        "files": {"/etc/fixture/settings": "old-content", "/etc/fixture/token": Secret("file-token")},
        "stop_timeout": "17s",
        "labels": {"old": "value", "shared": "original"},
        "requires": {"old-node": "yes"},
        "connects_to": ["source-api", "source-dns/udp"],
        "port": 8181,
        "health": "/ready",
        "metrics_port": 9191,
        "routes": [Route("source.example.test", path="/api", https=False)],
        "volumes": {"/data": Volume("data", type="local", size="64Mi", retain=False)},
        "scale": Autoscale(min=2, max=4, rules=[Metric.cpu(target=55)],
                            scale_up_cooldown="12s", scale_down_cooldown="2m"),
        "max_runtime": "15m",
    }


NETWORK_EVENTS = []
NETWORK_ACTIVE = False


def audit_network(event, _args):
    if NETWORK_ACTIVE and event in ("socket.connect", "socket.getaddrinfo", "socket.sendto",
                                   "socket.gethostbyname", "socket.gethostbyaddr"):
        NETWORK_EVENTS.append(event)


sys.addaudithook(audit_network)


@contextmanager
def zero_requests(label):
    global NETWORK_ACTIVE
    calls = []

    def forbidden(*_args, **_kwargs):
        calls.append("SDK transport")
        raise AssertionError("replace attempted a network request")

    NETWORK_EVENTS.clear()
    NETWORK_ACTIVE = True
    try:
        with patch.object(Transport, "request", side_effect=forbidden), patch.object(
            Transport, "stream", side_effect=forbidden
        ):
            yield
    finally:
        NETWORK_ACTIVE = False
        count = len(calls) + len(NETWORK_EVENTS)
        print(f"{label}: network requests/socket operations={count}", flush=True)
        assert count == 0


def refusal(call):
    try:
        call()
    except Exception as error:
        return type(error), getattr(error, "path", None)
    raise AssertionError("expected refusal, call succeeded")


def local():
    original_args = arguments()
    original_inputs = copy.deepcopy(original_args)
    signature = inspect.signature(App)
    assert set(original_args) == set(FIELDS)
    for name, value in original_args.items():
        assert value != signature.parameters[name].default, f"{name}: rich fixture uses default"
    original = App(**original_args)
    independently_constructed = App(**arguments())
    before = original.to_dict()
    assert original.version is None
    print(f"local source: {len(FIELDS)} non-default constructor fields", flush=True)

    new_collections = {
        "command": ["new-server", "argument"],
        "labels": {"new": "value", "shared": "changed"},
        "env": {"NEW_ENV": "new-value", "NEW_SECRET": Secret("new-secret")},
        "files": {"/etc/new-config": Secret("new-file")},
        "requires": {"new-node": "no"},
        "connects_to": ["target-api"],
        "routes": ["new.example.test", Route("another.example.test", https="internal")],
        "volumes": {"/replacement": Volume("replacement")},
    }
    empty_collections = {name: {} for name in ("env", "labels", "files", "requires", "volumes")}
    empty_collections.update(connects_to=[], routes=[], scale=0)
    nullable = {name: None for name in (
        "command", "env", "max_cpu", "max_memory", "files", "labels", "requires", "connects_to",
        "port", "health", "metrics_port", "routes", "volumes", "max_runtime",
    )}
    cases = [
        ("no arguments", {}),
        ("id alone", {"id": "rich-copy"}),
        ("image and scale", {"image": "busybox:stable", "scale": 3}),
        ("nonempty replacement", new_collections),
        ("explicit None", nullable),
        ("empty collections and scale=0", empty_collections),
    ]
    for label, changes in cases:
        saved_changes = copy.deepcopy(changes)
        expected = App(**(arguments() | changes))
        with zero_requests(label):
            actual = original.replace(**changes)
        collections = tuple(name for name in changes if name in new_collections)
        compare_copy(original, actual, expected, collections)
        verify_source(original, independently_constructed, before, None)
        assert changes == saved_changes and original_args == original_inputs, "caller inputs changed"
        print(f"PASS local {label}: {len(FIELDS)} fields/types and to_dict, "
              f"{len(FIELDS) - len(changes)} omitted; source unchanged", flush=True)

    controls = [
        ("unknown keyword", {"unknown": True}),
        ("version metadata", {"version": 4}),
        ("id=None", {"id": None}),
        ("command=[]", {"command": []}),
        ("scale=True", {"scale": True}),
        ("port=None with retained health", {"port": None}),
        ("reserved_cpu above retained max_cpu", {"reserved_cpu": 1.0}),
    ]
    for label, changes in controls:
        saved_changes = copy.deepcopy(changes)
        expected = refusal(lambda: App(**(arguments() | changes)))
        with zero_requests(label):
            actual = refusal(lambda: original.replace(**changes))
        assert actual == expected, f"{label}: {actual} != {expected}"
        verify_source(original, independently_constructed, before, None)
        assert changes == saved_changes and original_args == original_inputs, "caller inputs changed"
        print(f"PASS refusal {label}: {actual[0].__name__}, path={actual[1]!r}", flush=True)

    with zero_requests("immutability copy"):
        caller_map = {"replacement": "value"}
        copied = original.replace(labels=caller_map)
    assert caller_map == {"replacement": "value"}
    expected_copy = App(**(arguments() | {"labels": {"replacement": "value"}}))
    for label, declaration in (("source", original), ("copy", copied)):
        try:
            declaration.id = "changed"
        except AttributeError as error:
            print(f"PASS immutable {label} field: {type(error).__name__}", flush=True)
        else:
            raise AssertionError(f"{label} field assignment succeeded")
        try:
            declaration.labels["injected"] = "value"
        except TypeError as error:
            print(f"PASS immutable {label} labels: {type(error).__name__}", flush=True)
        else:
            raise AssertionError(f"{label} labels mutation succeeded")
        verify_source(original, independently_constructed, before, None)
        compare_copy(original, copied, expected_copy)
    caller_map["replacement"] = "modified"
    caller_map["introduced"] = "later"
    verify_source(original, independently_constructed, before, None)
    compare_copy(original, copied, expected_copy)
    assert original_args == original_inputs
    print("PASS caller labels map modified after replacement; source and copy unchanged", flush=True)

    merged = App(**(arguments() | new_collections | {
        "labels": dict(original.labels) | new_collections["labels"]
    }))
    expected = App(**(arguments() | new_collections))
    try:
        compare_copy(original, merged, expected, tuple(new_collections))
    except AssertionError as error:
        assert str(error) == "labels: replacement keys differ", str(error)
        print(f"PASS negative control: rejected merged labels ({error})", flush=True)
    else:
        raise AssertionError("negative control accepted merged labels")
    verify_source(original, independently_constructed, before, None)
    print("PASS all local observations and negative control", flush=True)


def live(endpoint, key_file, image):
    original_args = {
        "id": "rep-original",
        "image": image,
        "command": ["sh", "-c", "sleep 3600"],
        "labels": {"origin": "first", "shared": "old"},
        "env": {"INITIAL": "first", "SHARED": "old"},
        "reserved_cpu": 0.1,
        "max_cpu": 0.3,
        "reserved_memory": "24Mi",
        "max_memory": "48Mi",
        "stop_timeout": "5s",
        "port": None,
        "scale": 1,
        "max_runtime": "20m",
    }
    expected_original = App(**original_args)
    changes = {"id": "rep-copy", "labels": {"copy": "second", "shared": "new"},
               "env": {"SECOND": "second", "SHARED": "new"}}
    expected_changed = App(**(original_args | changes))
    with Cluster(endpoint, api_key=key_file.read_text().strip()) as cluster:
        state = cluster.deploy(App(**original_args)).wait_ready(timeout="3m").state
        assert state == "ready"
        print(f"PASS original deployment: {state}", flush=True)
        fetched = cluster.apps.get("rep-original")
        listed, = [app for app in cluster.apps.list() if app.id == "rep-original"]
        before = fetched.to_dict()
        version = fetched.version
        assert type(version) is int and listed.version == version
        verify_source(fetched, expected_original, before, version)
        verify_source(listed, expected_original, before, version)
        print(f"PASS original fetched/listed: {len(FIELDS)} fields/types and to_dict, version={version}", flush=True)
        cases = [
            ("get.replace()", fetched, {}, expected_original),
            ("list.replace()", listed, {}, expected_original),
            ("get.replace(id, labels, env)", fetched, changes, expected_changed),
        ]
        for label, source, replacement, expected in cases:
            saved_changes = copy.deepcopy(replacement)
            with zero_requests(label):
                actual = source.replace(**replacement)
            compare_copy(source, actual, expected, tuple(name for name in ("labels", "env") if name in replacement))
            verify_source(fetched, expected_original, before, version)
            verify_source(listed, expected_original, before, version)
            assert replacement == saved_changes
            print(f"PASS {label}: {len(FIELDS)} fields/types and to_dict; distinct, version={actual.version}; "
                  f"source versions={fetched.version},{listed.version}", flush=True)

        # Last case is the changed copy, which has a different ID.
        state = cluster.deploy(actual).wait_ready(timeout="3m").state
        assert state == "ready"
        print(f"PASS changed copy deployment: {state}", flush=True)
        reread_original = cluster.apps.get("rep-original")
        reread_copy = cluster.apps.get("rep-copy")
        verify_source(reread_original, expected_original, before, version)
        compare_declaration(reread_copy, expected_changed, ("labels", "env"))
        assert type(reread_copy.version) is int
        print(f"PASS readback both IDs: {len(FIELDS)} fields/types and to_dict each, "
              f"original version before={version} after={reread_original.version}; "
              f"copy version={reread_copy.version}", flush=True)
    print("PASS all live observations", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("local", "live"))
    parser.add_argument("--endpoint")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--image")
    args = parser.parse_args()
    print(f"Python {sys.version.split()[0]}, SDK {sdk.__version__}, module={sdk.__file__}", flush=True)
    assert sdk.__version__ == "1.2.7"
    assert sdk.__file__ and "site-packages" in Path(sdk.__file__).parts
    if args.phase == "local":
        local()
    else:
        live(args.endpoint, args.key_file, args.image)
