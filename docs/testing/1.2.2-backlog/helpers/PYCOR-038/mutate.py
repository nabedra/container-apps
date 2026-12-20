#!/usr/bin/env python3
"""Negative control of PYCOR-038: patch a COPY of the SDK so that ``Cluster.deploy`` sends each resource as its own
request, in order. A preview is taken per resource and committed per resource. Every request is sent, then the first
error is raised. Usage: mutate.py <copy of nabedra_container_apps>. Never run it on the clone's own tree."""
import sys

path = sys.argv[1].rstrip("/") + "/cluster.py"
text = open(path, encoding="utf-8").read()

# 1. the real method keeps its code under another name
old = "    @_review_args\n    def deploy(\n        self,\n        *resources: _Declaration | Preview,\n"
new = "    @_review_args\n    def _deploy_whole(\n        self,\n        *resources: _Declaration | Preview,\n"
assert text.count(old) == 1, text.count(old)
text = text.replace(old, new)

# 2. a stand-in for a Preview that holds one Preview per resource
old = "class Cluster:\n"
new = '''class _SplitPreview:
    """Mutant: one Preview per resource."""

    def __init__(self, parts: list[Preview]) -> None:
        self.parts = parts
        self.changes = tuple(change for part in parts for change in part.changes)


class Cluster:
'''
assert text.count(old) == 1
text = text.replace(old, new)

# 3. the mutant deploy: 3 resources are 3 requests
old = "    def watch(self, *, events: Sequence[str] | None = None, cursor: int | None = None) -> Watch:\n"
new = '''    def deploy(self, *resources: Any, refresh_images: bool = False, dry_run: bool = False,
               adopt: Sequence[str] | None = None) -> Any:
        """Mutant: every resource goes out as its own request; the first error is raised after all were sent."""
        if len(resources) == 1 and isinstance(resources[0], _SplitPreview):
            argsets: list[tuple[tuple[Any, ...], dict[str, Any]]] = [((part,), {}) for part in resources[0].parts]
            wrap = False
        elif len(resources) == 1 and isinstance(resources[0], Preview):
            return self._deploy_whole(*resources)
        else:
            argsets = [((r,), dict(refresh_images=refresh_images, dry_run=dry_run,
                                   adopt=adopt if i == 0 else None)) for i, r in enumerate(resources)]
            wrap = dry_run is True
        first: Exception | None = None
        done: list[Any] = []
        for args, kw in argsets:
            try:
                done.append(self._deploy_whole(*args, **kw))
            except ContainerAppsError as exc:
                if first is None:
                    first = exc
        if first is not None:
            raise first
        if wrap:
            return _SplitPreview(done)
        return done[-1] if done else None

''' + old
assert text.count(old) == 1
text = text.replace(old, new)

old = "from .errors import ValidationError\n"
new = "from .errors import ContainerAppsError, ValidationError\n"
assert text.count(old) == 1
text = text.replace(old, new)
open(path, "w", encoding="utf-8").write(text)
print("patched", path)
