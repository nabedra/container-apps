#!/usr/bin/env python3
"""Negative controls of PYCOR-024: patch a COPY of the SDK (never the tree).
python3 mutate.py ca-arg|home DIR/nabedra_container_apps

ca-arg: `Cluster.__init__` also requires a keyword `ca` ("a build that also requires a CA argument").
home:   `Transport.__init__` trusts the PEM file `$HOME/.config/nca/ca.pem` read through `os.environ["HOME"]` instead of the CA
        of the key ("a build that reads ~/.config/nca"; `os.environ` and not `expanduser`, because with an empty environment
        `expanduser` falls back to the password file and would still find a file in the real home).
"""
import sys
from pathlib import Path

mode, root = sys.argv[1], Path(sys.argv[2])
if mode == "ca-arg":
    path = root / "cluster.py"
    old = '    def __init__(self, endpoint: str, *, api_key: str, timeout: Timeout = "30s") -> None:\n'
    new = '    def __init__(self, endpoint: str, *, api_key: str, ca: str, timeout: Timeout = "30s") -> None:  # CONTROL: a CA argument is required\n'
elif mode == "home":
    path = root / "_transport.py"
    old = "        self._ctx = key.tls_context()\n"
    new = (
        "        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # CONTROL: the CA comes from $HOME/.config/nca/ca.pem\n"
        '        self._ctx.load_verify_locations(cafile=os.path.join(os.environ["HOME"], ".config", "nca", "ca.pem"))\n'
    )
else:
    raise SystemExit("mode must be ca-arg or home")
text = path.read_text(encoding="utf-8")
assert text.count(old) == 1, "anchor not found exactly once"
path.write_text(text.replace(old, new), encoding="utf-8")
print("patched", path, mode)
