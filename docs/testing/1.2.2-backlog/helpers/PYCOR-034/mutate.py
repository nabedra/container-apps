#!/usr/bin/env python3
"""Negative control of PYCOR-034: patch a COPY of the SDK (never the tree) so that ``Deployment.wait_ready`` polls the
current state of the deployment's apps (``GET /v3/apps/{id}/status``) and ignores the deployment's own outcome.

    python3 mutate.py COPY/src          (COPY made by ``cp -rL sdk/python/src COPY/src``)

The copy then returns ``ready`` as soon as every app of the deployment is ``ready`` now, whatever generation that is, raises
``failed`` when an app is ``failed`` and ``stopped`` when one is stopped, and never raises ``superseded``. ``status()`` is
unchanged. Exits 1 when the text to patch is not found.
"""
import pathlib
import sys

path = pathlib.Path(sys.argv[1]) / "nabedra_container_apps" / "_deployment.py"
assert not path.is_symlink() and not path.parent.is_symlink(), "refusing to patch through a symlink"
s = path.read_text()

OLD_IMPORT = "from .status import Change, DeploymentAction, DeploymentStatus, _Wire\n"
NEW_IMPORT = "from .status import AppStatus, Change, DeploymentAction, DeploymentStatus, _Wire\n"
OLD_POLL = "            status = self._status(budget)\n            seen[:] = [status]\n"
NEW_POLL = "            status = self._mutant_status(budget)\n            seen[:] = [status]\n"
OLD_DEF = "    def wait_ready(self, *, timeout: Timeout | None = \"5m\") -> DeploymentStatus:\n"
NEW_DEF = '''    def _mutant_status(self, budget: float | None) -> DeploymentStatus:
        real = self._status(budget)  # only to learn which apps the deployment names; its state is ignored
        apps = [
            AppStatus._from_wire(self._transport.request("GET", f"/v3/apps/{seg(entry.id)}/status", budget=budget))
            for entry in real.apps
        ]
        failed = next((a for a in apps if a.state == "failed"), None)
        if failed is not None:
            return DeploymentStatus(real.id, real.revision, "failed", apps, f"{failed.id}: {failed.message or 'failed'}")
        if any(a.state == "stopped" for a in apps):
            return DeploymentStatus(real.id, real.revision, "stopped", apps, None)
        if all(a.state == "ready" for a in apps):
            return DeploymentStatus(real.id, real.revision, "ready", apps, None)
        return DeploymentStatus(real.id, real.revision, "rolling_out", apps, None)

'''
for old in (OLD_IMPORT, OLD_POLL, OLD_DEF):
    if s.count(old) != 1:
        print("text to patch not found exactly once:", old.strip()[:60])
        sys.exit(1)
s = s.replace(OLD_IMPORT, NEW_IMPORT).replace(OLD_POLL, NEW_POLL).replace(OLD_DEF, NEW_DEF + OLD_DEF)
path.write_text(s)
print("patched", path)
