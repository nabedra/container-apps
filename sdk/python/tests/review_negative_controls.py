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
        "test_PYEDGE_002_truncated_json_never_escapes", "credentials.py",
        'except (OSError, ValueError) as e:\n        raise ValidationError(f"cannot read {path}: {e}") from None',
        'except OSError as e:\n        raise ValidationError(f"cannot read {path}: {e}") from None',
    )
    detect_mutation(
        "test_PYSEC_001_custom_ca_and_hostname_are_checked", "transport.py",
        "self._ctx = ssl.create_default_context(cadata=pem or None)",
        "self._ctx = ssl.create_default_context(cadata=pem or None)\n"
        "            self._ctx.check_hostname = False",
    )
    detect_mutation(
        "test_PYCMP_002_unavailable_has_exact_class", "errors.py",
        '"unavailable": UnavailableError,',
        '"unavailable": TransportError,',
    )
    detect_mutation(
        "test_PYCMP_003_tls_errors_never_escape_connect", "transport.py",
        "                except (OSError, ssl.SSLError, http.client.HTTPException) as e:\n                    last = e",
        "                except (OSError, ssl.SSLError, http.client.HTTPException) as e:\n"
        "                    if isinstance(e, ssl.SSLError):\n"
        "                        raise\n"
        "                    last = e",
    )
    detect_mutation(
        "test_PYEDGE_004_invalid_specs_rejected_before_public_sends", "specs.py",
        "    def name(self, where: str, n: Any) -> None:\n        if not is_valid_name(n):",
        "    def name(self, where: str, n: Any) -> None:\n        if False:",
    )
    detect_mutation(
        "test_PYEDGE_007_unicode_and_full_value_on_sdk_wire", "transport.py",
        'body, separators=(",", ":"), allow_nan=False).encode("utf-8")',
        'body, separators=(",", ":"), allow_nan=False, ensure_ascii=False).encode("latin-1", "replace")',
    )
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
