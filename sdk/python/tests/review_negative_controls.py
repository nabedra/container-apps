"""Verify that hosted acceptance witnesses detect deliberate regressions in scratch builds."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "nabedra_container_apps"


def detect_mutation(case, module, original, mutated):
    with tempfile.TemporaryDirectory() as work:
        work = Path(work)
        code = work / PACKAGE
        shutil.copytree(ROOT / "src" / PACKAGE, code)
        target = code / module
        text = target.read_text(encoding="utf-8")
        assert text.count(original) == 1, (module, case)
        target.write_text(text.replace(original, mutated), encoding="utf-8")
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(work)
        environment.pop("SDK_REVIEW_REPORT", None)
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", str(ROOT / "tests"), "-p",
             "test_review_protocol.py", "-k", case, "-v"],
            cwd=work, env=environment, timeout=60, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True,
        )
        print(case, result.stdout, sep="\n", flush=True)
        assert result.returncode == 1 and f"FAIL: {case}" in result.stdout, result.returncode


if __name__ == "__main__":
    detect_mutation(
        "test_PYCOR_015_image_reference_and_registry_wire", "specs.py",
        "return Image(registry=self.registry, repository=self.repository, tag=self.tag, digest=digest)",
        "return Image(registry=self.registry, repository=self.repository, tag=None, digest=digest)",
    )
    detect_mutation(
        "test_PYEDGE_012_unknown_events_round_trip_sync_async_list", "handles.py",
        "            self.cursor = ev.cursor\n            return ev",
        "            self.cursor = ev.cursor\n"
        "            from .status import EventType\n"
        "            if ev.type not in EventType.ALL:\n"
        "                continue\n"
        "            return ev",
    )
