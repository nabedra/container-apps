#!/usr/bin/env python3
"""PYCMP-004: what a venv holds after `pip install --no-index --no-deps WHEEL` (run as `python -I -B -X utf8 envcheck.py ...`).

    envcheck.py --wheel WHEEL --out JSON --text TEXTFILE

Runs, with this venv's python: `pip list`, `pip list --format=json`, `pip check`; reads the METADATA of the installed
distribution and of the wheel and counts the lines that start with `Requires-Dist` (the whole file, not only the headers);
reports whether `import nabedra_container_apps` works (in a fresh `python -I` process) and where it comes from.
Nothing here needs a network (`--disable-pip-version-check`).
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import subprocess
import sys
import zipfile
from pathlib import Path


def run(*args: str) -> tuple[int, str]:
    done = subprocess.run([sys.executable, "-I", "-X", "utf8", *args], capture_output=True, text=True, encoding="utf-8")
    return done.returncode, (done.stdout + done.stderr).replace("\r\n", "\n")


def requires_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.lower().startswith("requires-dist")]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheel", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--text", required=True)
    args = parser.parse_args()

    rc_list, text_list = run("-m", "pip", "list", "--disable-pip-version-check")
    rc_json, text_json = run("-m", "pip", "list", "--format=json", "--disable-pip-version-check")
    rc_check, text_check = run("-m", "pip", "check", "--disable-pip-version-check")
    listed = {item["name"].lower().replace("_", "-"): item["version"] for item in json.loads(text_json)} if rc_json == 0 else {}
    dist = importlib.metadata.distribution("nabedra-container-apps")
    installed_metadata = dist.read_text("METADATA") or ""
    with zipfile.ZipFile(args.wheel) as z:
        name = next(n for n in z.namelist() if n.endswith(".dist-info/METADATA"))
        wheel_metadata = z.read(name).decode("utf-8")
    rc_import, text_import = run("-c", "import nabedra_container_apps as n, sys; print(n.__version__, n.__file__)")
    allowed = {"pip", "nabedra-container-apps"} | ({"setuptools"} if sys.version_info[:2] == (3, 11) else set())
    report = {
        "python": sys.version.split()[0], "platform": sys.platform, "prefix_is_venv": sys.prefix != sys.base_prefix,
        "pip_list_exit": rc_list, "pip_list": listed, "pip_list_names_allowed": sorted(allowed),
        "pip_list_only_allowed": set(listed) == allowed or set(listed) == {"pip", "nabedra-container-apps"},
        "pip_list_extra": sorted(set(listed) - {"pip", "nabedra-container-apps"}),
        "pip_check_exit": rc_check, "pip_check_text": text_check.strip(),
        "installed_requires_dist_lines": requires_lines(installed_metadata), "wheel_requires_dist_lines": requires_lines(wheel_metadata),
        "installed_metadata_equals_wheel_metadata": installed_metadata == wheel_metadata,
        "requires_python": next((line.split(":", 1)[1].strip() for line in wheel_metadata.splitlines() if line.startswith("Requires-Python")), None),
        "version": dist.version, "import_exit": rc_import, "import_output": text_import.strip(),
    }
    Path(args.text).write_text(f"$ python -m pip list\n{text_list}\n$ python -m pip check\n{text_check}(exit {rc_check})\n", encoding="utf-8", newline="\n")
    Path(args.out).write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: report[k] for k in ("python", "pip_list", "pip_check_exit", "pip_check_text", "installed_requires_dist_lines",
                                              "wheel_requires_dist_lines", "import_exit")}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
