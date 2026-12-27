"""PYCTL-001. Run from the repository root on Linux with Python 3.11+, pip, setuptools,
wheel, OpenSSL and rustc. All HTTP traffic stays on loopback.
"""
import contextlib
import hashlib
import io
import json
import logging
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import tomllib

DEFAULT = "/v3/machines:invite-default"
INVITE = "/v3/machines:invite"
HERE = Path(__file__).resolve().parent


def digest(data):
    return hashlib.sha256(data).hexdigest()


def build(tmp):
    # Build outside the checkout so even setuptools metadata is temporary.
    shutil.copytree("sdk/python", tmp / "package", ignore=shutil.ignore_patterns(
        "build", "dist", "*.egg-info", "__pycache__", ".venv"))
    pip = [sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check"]
    options = ["--no-deps", "--no-index", "--no-build-isolation", "--no-cache-dir"]
    subprocess.run([*pip, "wheel", *options, "-w", tmp, tmp / "package"],
                   check=True, capture_output=True)
    wheel, = tmp.glob("*.whl")
    site = tmp / "site"
    subprocess.run([*pip, "install", *options, "--target", site, wheel],
                   check=True, capture_output=True)
    sys.path[:0] = [str(site), str(Path("sdk/python/tests").resolve())]
    import nabedra_container_apps as sdk
    assert Path(sdk.__file__).resolve().is_relative_to(site)
    version = tomllib.loads(Path("daemon/Cargo.toml").read_text())["package"]["version"]
    assert sdk.__version__ == version
    print(wheel.name, "sha256", digest(wheel.read_bytes()), "imported from install target")

    # Compile the verbatim generator, with stand-ins for its enclosing crate's types.
    source = Path("daemon/src/api/admin/tokens.rs").read_text()
    function = re.search(r"(?ms)^pub fn bootstrap_script\(.*?^\}", source)[0]
    url = re.search(r"(?m)^pub const RELEASE_URL: .*;$", source)[0]
    adapter = """
use std::net::SocketAddr;
mod uuid { pub type Uuid = &'static str; }
enum Scope { JoinAuto, JoinAsWorker, JoinAsController }
fn main() {
    let scope = match std::env::args().nth(1).unwrap().as_str() {
        "auto" => Scope::JoinAuto,
        "worker" => Scope::JoinAsWorker,
        "controller" => Scope::JoinAsController,
        _ => panic!(),
    };
    let token = std::io::read_to_string(std::io::stdin()).unwrap();
    print!("{}", bootstrap_script("3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10",
        &std::env::args().nth(2).unwrap(), "127.0.0.1:7400".parse().unwrap(), scope, &token));
}
"""
    executable = tmp / "generate"
    code = f'const VERSION: &str = "{version}";\n{url}\n{function}\n{adapter}'
    subprocess.run(["rustc", "--edition=2021", "-o", executable, "-"],
                   input=code.encode(), check=True, capture_output=True)
    print("bootstrap_script sha256", digest(function.encode()))
    print("generator sha256", digest(executable.read_bytes()))
    print("CLI fixture sha256", digest((HERE / "cli.py").read_bytes()))
    return executable


def bootstrap(tmp, token, diagnostics):
    cli = tmp / "nca"
    shutil.copyfile(HERE / "cli.py", cli)
    cli.chmod(0o700)
    summary = []
    for mode in ("old", "new"):
        # An empty PATH apart from this fixture prevents network downloads or installation.
        env = {"CLI": mode, "PATH": str(tmp), "EXPECTED": digest((token.value + "\n").encode())}
        result = subprocess.run(["/bin/sh"], input=token.bootstrap, text=True, env=env,
                                cwd=tmp, capture_output=True, timeout=10)
        diagnostics.write(result.stdout + result.stderr)
        assert result.returncode == 0
        log = tmp / "cli.log"
        text = log.read_text()
        diagnostics.write(text)
        log.unlink()
        argv = json.loads(text)
        assert argv == ["join", "--peer", "127.0.0.1:7400", "--token-stdin"]
        summary.append({"cli": mode, "argv": argv, "stdin_exact": True,
                        "exit": result.returncode, "output_chars": len(result.stdout + result.stderr)})
    return summary


def exercise(generator, tmp, diagnostics, markers):
    from nabedra_container_apps import Cluster, ForbiddenError
    from support import FakeCluster, FakeDaemon, b64url, error, exception_text, pki
    from support.fixtures import RESOURCES

    fingerprint = digest(pki().ca1.der)

    class Invitations(FakeDaemon):
        def _invite(self, request):
            body = request.json()
            role = body["role"]
            scope = "join-auto" if role == "auto" else "join-as-" + role
            status, response = self._issue(request, scope, True)
            secret = secrets.token_urlsafe(32)
            bearer = f"nca_tok_{response['id']}_{secret}"
            envelope = dict(bearer=bearer, ca_fingerprint=fingerprint, peers=["127.0.0.1:7400"])
            value = "ncaj_" + b64url(json.dumps(envelope, separators=(",", ":")).encode())
            markers.extend([secret, bearer, value, value[5:]])
            script = subprocess.run([generator, role, fingerprint], input=value,
                                    text=True, capture_output=True, check=True)
            diagnostics.write(script.stderr)
            response.update(value=value, bootstrap=script.stdout, uses_left=body["max_uses"])
            self.tokens[response["id"]].update(response)
            return status, response

    records = []
    for scenario, default, kwargs, expected in [
        ("new-owner", "auto", {}, "auto"),
        ("restricted", "worker", {}, "worker"),
        ("legacy", None, {}, "worker"),
        ("explicit-worker", "auto", {"role": "worker"}, "worker"),
        ("explicit-controller", "auto", {"role": "controller"}, "controller"),
        ("explicit-auto", "auto", {"role": "auto"}, "auto"),
        ("labelled", "auto", {"labels": {"rack": "a"}}, "worker"),
        ("multi-use", "auto", {"max_uses": 2}, "worker"),
        ("lost-response", "auto", {}, "auto"),
        ("denied", "worker", {"role": "auto"}, "auto"),
    ]:
        with FakeCluster() as fake:
            markers.extend(fake.api_key.leak_markers)
            restricted = scenario in ("restricted", "denied")
            fake.info_doc.update(scope="infrastructure" if restricted else "admin",
                                 daemon_version="1.2.9" if default is None else "1.2.10")
            daemon = Invitations(fake)
            if default is not None:
                fake.on("GET", DEFAULT, {"role": default})
            # Unscripted GETs on the old endpoint get the fake's ordinary 404.
            lost = scenario == "lost-response"
            denied = scenario == "denied"
            if lost:
                daemon.lose_answers("POST", INVITE, 1)
            if denied:
                fake.on("POST", INVITE, error(403, "forbidden", "denied " + fake.api_key.text))
            with Cluster(fake.endpoint, api_key=fake.api_key.text) as cluster:
                try:
                    token = cluster.machines.invite(**kwargs)
                except ForbiddenError as exc:
                    diagnostics.write(exception_text(exc))
                    assert denied and exc.status == 403
                else:
                    assert not denied
                    diagnostics.write(repr(token))
                    item, = daemon.active_tokens()
                    assert item["id"] == token.id and item["value"] == token.value
                    assert item["bootstrap"] == token.bootstrap and token.scope == item["scope"]
                    assert token.uses_left == kwargs.get("max_uses", 1)
                    if scenario == "new-owner":
                        records.extend(bootstrap(tmp, token, diagnostics))

                calls = fake.api_requests()
                for request in calls:
                    diagnostics.write(request.text_without_authorization())
                writes = [r for r in calls if r.path == INVITE]
                wanted = {"role": expected, "max_uses": kwargs.get("max_uses", 1),
                          "labels": kwargs.get("labels", {}), "expires_in": 900000}
                assert len(writes) == (2 if lost else 1)
                assert all(r.json() == wanted for r in writes)
                sequence = [("GET", DEFAULT)] if not kwargs else []
                sequence.extend([("POST", INVITE)] * len(writes))
                if not denied:
                    sequence.append(("POST", f"/v3/tokens/{token.id}:confirm"))
                assert [(r.method, r.path) for r in calls] == sequence
                assert len(daemon.tokens) == len(daemon.active_tokens()) == int(not denied)
                assert daemon.replays == int(lost)
                row = dict(case=scenario, default_reads=len(fake.requests_to(DEFAULT)),
                           roles=[r.json()["role"] for r in writes], labels=writes[0].json()["labels"],
                           uses=writes[0].json()["max_uses"], issued=len(daemon.tokens),
                           confirms=sum(r.path.endswith(":confirm") for r in calls),
                           active=len(daemon.active_tokens()))
                if lost:
                    assert writes[0].key and writes[0].key == writes[1].key
                    assert writes[0].body == writes[1].body
                    row.update(same_key_and_body=True, replays=daemon.replays,
                               order=["default", "invite-drop", "invite-replay", "confirm"])
                if denied:
                    row.update(error="ForbiddenError", status=403)
                records.append(row)

                if scenario in ("legacy", "new-owner"):
                    legacy = scenario == "legacy"
                    machine = dict(id="00000000000000a1", address="127.0.0.1:7400", ingress=False,
                                   architecture="amd64", daemon_version=fake.info_doc["daemon_version"],
                                   labels={}, state="active", resources=RESOURCES, role="worker")
                    if not legacy:
                        machine.update(role="controller", constraint="auto", voter=True, raft_role="follower")
                    fake.on("GET", "/v3/machines/" + machine["id"], machine)
                    parsed = cluster.machines.get(machine["id"])
                    observed = (parsed.role, parsed.constraint, parsed.voter)
                    assert observed == (("worker", "worker", False) if legacy else ("controller", "auto", True))
                    records.append(dict(machine=scenario, role=parsed.role, constraint=parsed.constraint,
                                        voter=parsed.voter, inferred=legacy))
    return records


def main():
    if not __debug__:
        sys.exit("Run without -O")
    print("commit", subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip())
    print(platform.freedesktop_os_release()["PRETTY_NAME"], platform.release(), platform.machine(),
          "Python", platform.python_version(), subprocess.check_output(["rustc", "--version"], text=True).strip())
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        generator = build(tmp)
        diagnostics, markers = io.StringIO(), []
        logging.basicConfig(stream=diagnostics, level=logging.DEBUG, force=True)
        try:
            with contextlib.redirect_stderr(diagnostics), contextlib.redirect_stdout(diagnostics):
                records = exercise(generator, tmp, diagnostics, markers)
        except Exception as exc:
            # Never include fixture credentials or the original exception in a log.
            import traceback
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            sys.exit(f"{type(exc).__name__} at {Path(frame.filename).name} line {frame.lineno}")
        output = "\n".join(json.dumps(row) for row in records)
        assert markers and not any(marker in diagnostics.getvalue() + output for marker in markers)
        print(output)
        print("secret matches 0, PYCTL-001 PASS")


if __name__ == "__main__":
    main()
