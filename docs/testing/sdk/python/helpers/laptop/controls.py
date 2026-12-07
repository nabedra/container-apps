"""Build narrowly altered SDK wheels for local conformance controls."""

import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import venv


ALTERNATIVES = {
    "eager": ("transport.py",
              "return ListResult(self, path, factory, dict(params or {}), limit)",
              "result = ListResult(self, path, factory, dict(params or {}), limit)\n"
              "        len(result)\n        return result"),
    "empty": ("transport.py",
              "with self._lock:\n                while i >= len(self._items) and not self._done:",
              "with self._lock:\n                if i >= len(self._items) and not self._done:"),
    "lifecycle": ("__init__.py", "    Lifecycle,\n", ""),
    "profile": ("cluster.py", '"endpoints": list(self.endpoints),', '"endpoints": self.endpoints[:1],'),
    "job-name": ("handles.py",
                 'self.id = str(self.raw.get("id", self.raw.get("run", "")))',
                 'self.id = str(self.raw.get("job", ""))'),
    "plan-writes": ("handles.py",
                    'self._t.request("POST", "/v1/blueprint/plan", _wire_spec(blueprint))',
                    'self._t.request("PUT", "/v1/blueprint", _wire_spec(blueprint))'),
    "apply-old-revision": ("handles.py",
                           "if_match=expected_revision)\n        return Revision.from_dict(data)\n\n    def history",
                           "if_match=expected_revision)\n        return Revision(12)\n\n    def history"),
    "rollback-requested-revision": (
        "handles.py",
        '{"revision": int(revision)},\n                               if_match=expected_revision)\n'
        "        return Revision.from_dict(data)",
        '{"revision": int(revision)},\n                               if_match=expected_revision)\n'
        "        return Revision(int(revision))",
    ),
    "drop-empty-log": (
        "handles.py",
        'for raw in self._t.stream(self._path + "/logs", params, None if follow else self._t.timeout):\n'
        "            yield _log_line(raw)",
        'for raw in self._t.stream(self._path + "/logs", params, None if follow else self._t.timeout):\n'
        "            if raw:\n                yield _log_line(raw)",
    ),
    "buffered-log": (
        "transport.py",
        "line = resp.readline(MAX_LINE + 1)",
        "line = resp.read() if resp.length and resp.length > MAX_LINE else resp.readline(MAX_LINE + 1)",
    ),
    "retry-new-key": (
        "transport.py",
        "i = order[k]\n                try:",
        'i = order[k]\n                if key is not None:\n'
        '                    headers["Idempotency-Key"] = str(uuid.uuid4())\n                try:',
    ),
    "retry-conflict": (
        "transport.py",
        "if isinstance(err, UnavailableError):\n                    unavailable = err",
        'if err.code == "conflict":\n                    k += 1\n                    continue\n'
        "                if isinstance(err, UnavailableError):\n                    unavailable = err",
    ),
    "spec-network": (
        "specs.py",
        'return {"name": self.name, "url": self.url, "auth": None if self.auth is None else self.auth.to_dict()}',
        'import socket\n        socket.getaddrinfo("localhost", 443)\n'
        '        return {"name": self.name, "url": self.url, "auth": None if self.auth is None else self.auth.to_dict()}',
    ),
    "drop-drain-timeout": (
        "specs.py",
        '"drain_timeout": self.drain_timeout,',
        "",
    ),
    "reuse-dead-connection": (
        "transport.py",
        "if select.select([self._conn.sock], [], [], 0)[0]:\n                self._drop()",
        "if False:\n                self._drop()",
    ),
    "sdk-cache": (
        "transport.py",
        "method = method.upper()\n        url = path + _query(params)",
        'from pathlib import Path\n        Path.home().joinpath(".fixture-sdk-cache").write_text("control")\n'
        "        method = method.upper()\n        url = path + _query(params)",
    ),
    "unlocked-requests": (
        "transport.py",
        "with self._request_lock():",
        'with __import__("contextlib").nullcontext():',
    ),
    "last-write-outcome": (
        "transport.py",
        "if sent and key is not None:",
        "if sent and key is not None and unavailable is None:",
    ),
    "swallow-chunk-errors": (
        "transport.py",
        "reader = io.BufferedReader(_ChunkedResponseReader(resp)) if resp.chunked else resp",
        "reader = resp",
    ),
    "slow-status-poll": (
        "cluster.py",
        "delay=0.5, growth=1.5)",
        "delay=30, growth=1.5)",
    ),
    "watch-skips-trim": (
        "handles.py",
        'self._it = self._cluster._transport.stream("/v1/events", params, self.IDLE)\n                except TransportError:',
        'self._it = self._cluster._transport.stream("/v1/events", params, self.IDLE)\n'
        '                except NotFoundError:\n'
        '                    if self._failures == 0:\n'
        '                        raise\n'
        '                    self.cursor = None\n'
        '                    continue\n'
        '                except TransportError:',
    ),
    "overwrite-damaged-profile": (
        "cluster.py",
        'data = read_contexts()\n        data["contexts"][name]',
        'try:\n            data = read_contexts()\n'
        '        except ValidationError:\n            data = {"current": None, "contexts": {}}\n'
        '        data["contexts"][name]',
    ),
    "whole-pod-scale": (
        "handles.py",
        'self._action("scale", {"replicas": replicas})',
        'candidate = __import__("copy").deepcopy(self.spec)\n'
        '        candidate.replicas = replicas\n'
        '        self.update(candidate)',
    ),
    "drop-blueprint-if-match": (
        "handles.py",
        'if_match=expected_revision)\n        return Revision.from_dict(data)\n\n    def history',
        'if_match=None)\n        return Revision.from_dict(data)\n\n    def history',
    ),
}


def build_variant(source, work, case):
    work.mkdir(parents=True, exist_ok=True)
    package = work / "source"
    shutil.copytree(source, package, ignore=shutil.ignore_patterns(
        "*.egg-info", "build", "dist", "__pycache__", ".venv", ".mypy_cache",
    ))
    relative, original, changed = ALTERNATIVES[case]
    path = package / "src/nabedra_container_apps" / relative
    before = path.read_text(encoding="utf-8")
    if before.count(original) != 1:
        raise SystemExit(f"control {case} expected one exact replacement in {relative}")
    path.write_text(before.replace(original, changed), encoding="utf-8")

    dist = work / "dist"
    subprocess.run([sys.executable, "-m", "build", "--no-isolation", "--wheel", "--outdir",
                    str(dist), str(package)], check=True, timeout=90)
    wheel, = dist.glob("*.whl")
    print(f"{hashlib.sha256(wheel.read_bytes()).hexdigest()}  {wheel.name}", flush=True)

    installed = work / "venv"
    venv.EnvBuilder(with_pip=True).create(installed)
    interpreter = installed / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    subprocess.run([str(interpreter), "-m", "pip", "install", "--no-index",
                    "--no-deps", str(wheel)], check=True, timeout=90)


def main():
    source, work = map(Path, sys.argv[1:3])
    build_variant(source.resolve(), work.resolve(), sys.argv[3])


if __name__ == "__main__":
    main()

