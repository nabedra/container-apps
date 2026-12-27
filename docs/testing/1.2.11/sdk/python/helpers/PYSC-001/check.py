"""PYSC-001. Run from the repository root with PYTHONPATH=sdk/python/src."""

import inspect
import json

from nabedra_container_apps import App, Autoscale, Metric, Route, ValidationError


def round_trip(label, policy, expected):
    route = Route("api.example.com")
    app = App("api", image="nginx:stable", routes=[route], scale=policy)
    wire = json.loads(json.dumps(app.to_dict()))
    scale = wire["scale"]
    assert scale == {
        "scale_up_cooldown": 30000,
        "scale_down_cooldown": 300000,
        **expected,
    }, scale
    restored = App.from_dict(wire)
    assert restored.to_dict() == wire
    assert restored.routes[0].domain == route.domain
    assert restored.scale.min == expected["min"]
    assert restored.scale.max == expected.get("max")
    assert [rule.to_dict() for rule in restored.scale.rules] == expected["rules"]
    for rule in restored.scale.rules:
        if rule.type == "requests":
            assert type(rule.target) is int
    print(label, restored.routes[0].domain, json.dumps(scale))


def reject(label, declare):
    try:
        declare()
    except ValidationError as error:
        print(label, "rejected", error)
    else:
        raise AssertionError(f"accepted {label}")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    signature = inspect.signature(Metric.cpu)
    assert list(signature.parameters) == ["target"]
    target = signature.parameters["target"]
    assert target.kind == inspect.Parameter.KEYWORD_ONLY and target.default is inspect.Parameter.empty
    print("Metric.cpu", signature)
    requests = Metric.requests(concurrent=50)
    cpu = {"type": "cpu", "target": 70}
    round_trip(
        "unbounded",
        Autoscale(rules=[Metric.cpu(target=70), Metric.memory(target=80), requests]),
        {"min": 1, "rules": [cpu, {"type": "memory", "target": 80}, {"type": "requests", "target": 50}]},
    )
    round_trip(
        "legacy",
        Autoscale(min=2, max=8, rules=[Metric.cpu(target=60)]),
        {"min": 2, "max": 8, "rules": [{"type": "cpu", "target": 60}]},
    )
    round_trip(
        "custom",
        Autoscale(rules=[Metric.custom("queue", target=12, source="external", max_age="45s")]),
        {"min": 1, "rules": [{"type": "custom", "name": "queue", "target": 12,
                              "aggregation": "total", "source": "external", "max_age": 45000}]},
    )
    round_trip("default", Autoscale(), {"min": 1, "rules": [cpu]})
    round_trip("zero", Autoscale(min=0, rules=[requests]),
               {"min": 0, "rules": [{"type": "requests", "target": 50}]})
    reject("zero requests", lambda: Metric.requests(concurrent=0))
    reject("fractional requests", lambda: Metric.requests(concurrent=1.5))
    reject("duplicate requests", lambda: Autoscale(rules=[requests, Metric.requests(concurrent=51)]))
    reject("max below min", lambda: Autoscale(min=3, max=2))
    print("PYSC-001 PASS")
