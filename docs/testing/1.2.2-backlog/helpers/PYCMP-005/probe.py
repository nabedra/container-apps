#!/usr/bin/env python3
"""PYCMP-005 probes that run inside the venv of one Python version (python -I -B probe.py MODE ...).

    ident  WHEEL REPO_FILES_JSON     which package is imported, and whether it is the wheel (and the git tree)
    ctx    [--pkgdir DIR]            the TLS context the SDK really uses for a connection (needs NCA_ENDPOINT, NCA_API_KEY)
    https  ENDPOINT KEYFILE [--pkgdir DIR]   one status() call against a scripted HTTPS endpoint; prints the outcome

`ctx` and `https` print one JSON line. --pkgdir puts a directory first on sys.path (the mutated copy of the control).
The key is read from a file or the environment and is never printed.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import ssl
import sys
import zipfile
from pathlib import Path


def take_pkgdir(argv: list[str]) -> list[str]:
    if "--pkgdir" in argv:
        i = argv.index("--pkgdir")
        sys.path.insert(0, argv[i + 1])
        return argv[:i] + argv[i + 2:]
    return argv


def ident(wheel: str, git_json: str) -> dict:
    import nabedra_container_apps as nca

    package = Path(nca.__file__).resolve().parent
    site = Path(importlib.metadata.distribution("nabedra-container-apps").locate_file("")).resolve()
    git = json.loads(Path(git_json).read_text())          # {relative name: sha256 of the blob in the commit}
    with zipfile.ZipFile(wheel) as z:
        member = {n: hashlib.sha256(z.read(n)).hexdigest() for n in z.namelist() if n.startswith("nabedra_container_apps/") and n.endswith(".py")}
    installed = {f"nabedra_container_apps/{p.relative_to(package).as_posix()}": hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted(package.rglob("*.py"))}
    files = {m.__file__ for m in list(sys.modules.values()) if getattr(m, "__file__", None) and m.__name__.startswith("nabedra_container_apps")}
    return {
        "python": sys.version.split()[0], "executable": sys.executable, "prefix": sys.prefix,
        "package_dir": str(package), "in_site_packages": package.is_relative_to(site) and "site-packages" in str(package),
        "under_prefix": str(package).startswith(os.path.realpath(sys.prefix)),
        "version": nca.__version__, "metadata_version": importlib.metadata.version("nabedra-container-apps"),
        "py_files": len(installed), "equal_wheel": installed == member, "equal_git": installed == git,
        "only_in_installed": sorted(set(installed) - set(member)), "only_in_wheel": sorted(set(member) - set(installed)),
        "all_module_files_under_package": all(str(Path(f).resolve()).startswith(str(package)) for f in files),
        "sys_path_has_clone": any("nca123" in p and "site-packages" not in p for p in sys.path),
        "sys_path": [p for p in sys.path if p],
        "has_py_typed": (package / "py.typed").is_file(),
    }


def flags_text(flags: ssl.VerifyFlags) -> str:
    return f"0x{int(flags):x}"


def ctx() -> dict:
    import nabedra_container_apps as nca

    used: list[dict] = []
    original = ssl.SSLContext.wrap_socket

    def spy(self, *args, **kwargs):
        sock = original(self, *args, **kwargs)
        used.append({"context": self, "socket_context": sock.context, "flags_at_connect": int(self.verify_flags),
                     "mode": str(self.verify_mode), "check_hostname": self.check_hostname, "server_hostname": kwargs.get("server_hostname")})
        return sock

    ssl.SSLContext.wrap_socket = spy
    endpoint, key = os.environ["NCA_ENDPOINT"], os.environ["NCA_API_KEY"]
    cluster = nca.Cluster(endpoint, api_key=key)
    try:
        status = cluster.status()
        ours = cluster._transport._ctx
    finally:
        cluster.close()
        ssl.SSLContext.wrap_socket = original
    strict = ssl.VERIFY_X509_STRICT
    first = used[0]
    bare = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    default = ssl.create_default_context()
    return {
        "python": sys.version.split()[0], "openssl": ssl.OPENSSL_VERSION, "package": nca.__file__,
        "status_type": type(status).__name__, "wrap_socket_calls": len(used),
        "context_is_transport_ctx": all(u["context"] is ours and u["socket_context"] is ours for u in used),
        "verify_flags_at_connect": flags_text(first["flags_at_connect"]), "verify_flags_now": flags_text(ours.verify_flags),
        "VERIFY_X509_STRICT_set": bool(first["flags_at_connect"] & int(strict)), "VERIFY_X509_STRICT_value": flags_text(strict),
        "flags_named": sorted(f.name for f in ssl.VerifyFlags if f.name and ours.verify_flags & f),
        "verify_mode": first["mode"], "check_hostname": first["check_hostname"], "server_hostname_is_ip": first["server_hostname"],
        "minimum_version": str(ours.minimum_version), "cert_store_ca_count": ours.cert_store_stats().get("x509_ca"),
        "contrast_bare_context_flags": flags_text(bare.verify_flags), "contrast_default_context_flags": flags_text(default.verify_flags),
        "contrast_default_context_strict": bool(default.verify_flags & int(strict)),
    }


def https(endpoint: str, keyfile: str) -> dict:
    import nabedra_container_apps as nca

    key = Path(keyfile).read_text().strip()
    cluster = nca.Cluster(endpoint, api_key=key, timeout="10s")
    flags = int(cluster._transport._ctx.verify_flags)
    out: dict = {"python": sys.version.split()[0], "strict_flag_set": bool(flags & int(ssl.VERIFY_X509_STRICT)),
                 "flags": flags_text(flags), "package": nca.__file__}
    try:
        status = cluster.status()
        out.update(outcome="accepted", status_type=type(status).__name__)
    except nca.ContainerAppsError as error:
        out.update(outcome="refused", error_class=type(error).__name__, error_text=" ".join(str(error).split())[:300].replace(key, "<key>"))
    finally:
        cluster.close()
    return out


def state() -> dict:
    import nabedra_container_apps as nca

    with nca.Cluster.from_env() as cluster:
        status = cluster.status()
        return {"app_count": status.app_count, "pod_count": status.pod_count, "machine_count": status.machine_count,
                "voters": len(status.voter_ids), "quorum": status.quorum_available, "revision": status.revision,
                "apps": len(cluster.apps.list()), "jobs": len(cluster.jobs.list()), "webhooks": len(cluster.webhooks.list()),
                "secrets": len(cluster.secrets.list()), "certificates": len(cluster.certificates.list()),
                "volumes": len(cluster.volumes.list()), "tokens": len(cluster.tokens.list())}


def main() -> int:
    argv = take_pkgdir(sys.argv[1:])
    mode = argv[0]
    if mode == "state":
        result = state()
    elif mode == "ident":
        result = ident(argv[1], argv[2])
    elif mode == "ctx":
        result = ctx()
    elif mode == "https":
        result = https(argv[1], argv[2])
    else:
        raise SystemExit(f"unknown mode {mode}")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
