#!/usr/bin/env python3
# 1.2.6 copy of scripts/live/vcert_more.py: the key lies in the ingress's state directory; that directory, the units' journal (in "journal all"),
# the table and the control socket are searched (READINGS). The list comparison knows the entries without an id that 1.2.6
# answers for domains that have no certificate yet (docs/api/v3.md, certificates).
"""The live parts of VCERT-001, VCERT-004 and VCERT-005 (1.2.1 stored certificates).

  python3 scripts/live/vcert_more.py NCA_BIN OUTDIR

One cluster (three machines from scripts/live/vcert.sh: m1 controller and ingress, m2 worker with
--ingress, m3 worker without), prefix nca-vcertb and subnet 172.31.241 unless LIVE_PREFIX and
LIVE_SUBNET_PREFIX say otherwise. Observations, in this order, each judged on its own:

  C1  VCERT-005: a certificate that expires two minutes after the add is added (checked again at the end)
  A   VCERT-001: add, list, get, remove and three errors through Python, `nca cert --json` and HTTP
  B   VCERT-004: key and password searches, access table, peer key route, control
  C2  VCERT-005: the worker ingress machine m2 cut off from the voter and its daemon restarted
  C3  VCERT-005: the expired certificate is still served and listed
  D   VCERT-005: backup, restore on a fresh machine, join an ingress machine, same fingerprint

OUTDIR gets results.json (record, name, expected, observed, verdict), transcript.txt, search.json
(per source: size and which needles hit, never content) and pki.txt. No private key, password or API
key is written there. The cluster (m4 included) is always torn down.
"""

import argparse
import base64
import datetime
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
import urllib.error
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("LIVE_PREFIX", "nca-vcertb")
os.environ.setdefault("LIVE_SUBNET_PREFIX", "172.31.241")
import vcert  # noqa: E402
from vcert import DOMAIN, IPS, PREFIX, ROOT, SUBNET, Cluster, Out, Pki, app_spec, handshake, wait_for  # noqa: E402

sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.serialization import pkcs12  # noqa: E402
from nabedra_container_apps import Cluster as SdkCluster  # noqa: E402
from nabedra_container_apps.errors import ContainerAppsError  # noqa: E402

IPS["m4"] = f"{SUBNET}.14"
APP = "vcertmore"
H_APP = f"app.{DOMAIN}"  # the covered route (VCERT-004, C2, D)
H_EXP = f"exp.{DOMAIN}"  # the route of the two-minute certificate
H_UNSEL = f"unsel.{DOMAIN}"  # a stored certificate no route selects
PFX_PW = "pfx-" + uuid.uuid4().hex  # a fresh throwaway password each run
ENC_PW = "enc-" + uuid.uuid4().hex
FIELDS = ("id", "domains", "issuer", "key_type", "not_before", "expires_at", "created_at", "routes")


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def sh(cmd, timeout=120, data=None):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, input=data)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, b"", b"timed out"


def dx(machine, *cmd, timeout=120, data=None):
    return sh(["docker", "exec", "-i", f"{PREFIX}-{machine}", *cmd], timeout, data)


def b64(path):
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()


class More:
    def __init__(self, out, nca_bin, work, pki):
        self.out, self.nca_bin, self.work, self.pki = out, nca_bin, work, pki
        self.cl = Cluster(out, nca_bin)  # vcert.py's: CLI context and admin API
        self.py = SdkCluster(f"{IPS['m1']}:7400", api_key=self.cl.key)
        self.raw = {}  # label -> text: every admin API answer (for the search)
        self.version = (sh([nca_bin, "--version"])[1].decode().split() or ["", ""])[-1]
        self.ids = {}
        self.fp = {}
        self.tokens = {}
        self.pfx_key = None  # the known key: (pem body without newlines, pkcs8 der, scalar)
        self.exp_t = None

    # ------------------------------------------------------------------ plumbing
    def keep(self, label, text):
        self.raw[f"{label}#{len(self.raw)}"] = text if isinstance(text, str) else repr(text)

    def call(self, method, path, body=None, key=None, label=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": f"Bearer {key or self.cl.key}", "X-NCA-API-Version": "3"}
        if data is not None:
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = uuid.uuid4().hex
        req = urllib.request.Request(self.cl.endpoint + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, context=self.cl.ctx, timeout=60) as r:
                st, text = r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            st, text = e.code, e.read().decode()
        except (urllib.error.URLError, OSError) as e:
            st, text = None, f"{type(e).__name__}: {e}"
        try:
            parsed = json.loads(text) if text.strip() else None
        except ValueError:
            parsed = None
        self.out.say(f"HTTP {method} {path} -> {st} {text[:600]}")
        self.keep(label or f"http {method} {path.split('?')[0]}", text)
        return st, parsed

    def cli(self, *args, stdin=b"", label=None):
        """nca --context vcert --json ARGS; stdin text as given (password prompts read it)."""
        cmd = [self.nca_bin, "--context", "vcert", "--json", *args]
        try:
            p = subprocess.run(cmd, capture_output=True, input=stdin, timeout=180, env=self.cl.env)
            rc, so, se = p.returncode, p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace")
        except subprocess.TimeoutExpired:
            rc, so, se = 124, "", "timed out"
        shown = " ".join(os.path.basename(a) if os.path.isabs(a) else a for a in args)
        self.out.say(f"$ nca --json {shown} -> rc {rc} stdout {so.strip()[:500]} stderr {se.strip()[:300]}")
        self.keep(label or f"cli {shown}", so + "\n" + se)
        parsed = None
        for text in (so, se):
            try:
                parsed = json.loads(text)
                break
            except ValueError:
                continue
        return rc, parsed, so, se

    def py_call(self, fn, label):
        """Python SDK call: (value, None) or (None, error summary)."""
        try:
            v = fn()
            self.keep(label, repr(v))
            return v, None
        except ContainerAppsError as e:
            self.keep(label, f"{type(e).__name__} {e.code} {e.status} {e.path} {e.message}")
            return None, {"class": type(e).__name__, "code": e.code, "status": e.status, "path": e.path, "message": e.message}

    @staticmethod
    def norm_py(c):
        return {"id": c.id, "domains": list(c.domains), "issuer": c.issuer, "key_type": c.key_type,
                "not_before": round(c.not_before.timestamp() * 1000), "expires_at": round(c.expires_at.timestamp() * 1000),
                "created_at": round(c.created_at.timestamp() * 1000), "routes": list(c.routes)}

    @staticmethod
    def norm_wire(d):
        out = {k: d.get(k) for k in FIELDS}
        out["routes"] = list(d.get("routes") or [])
        return out

    def list_answers(self, lp, dl_cli, dl_http):
        with open(os.path.join(self.out.outdir, "list-answers.json"), "w") as f:
            json.dump({"python": [repr(i) for i in lp or []], "nca cert list --json": dl_cli, "GET /v3/certificates": dl_http}, f, indent=1)

    def leaf_files(self, c):
        return list(c["files"])

    def keyobj(self, c):
        return serialization.load_pem_private_key(open(c["files"][2], "rb").read(), None)

    def wait_serving(self, host, fp, machines=("m1", "m2"), timeout=60):
        return wait_for(lambda: all(handshake(IPS[m], host)["fp"] == fp for m in machines), timeout, 1.0)

    # ------------------------------------------------------------------ C1
    def c1(self):
        r = "VCERT-005"
        pki = self.pki
        pki.now = now_utc().replace(microsecond=0)
        e = pki.leaf("exp", [H_EXP], 120 / 86400)
        self.fp["exp"], self.ids["exp"] = e["fp"], e["id"]
        pre = [handshake(IPS[m], H_EXP)["fp"] for m in ("m1", "m2")]
        self.out.obs(r, "control: before the upload the handshake does not return the two-minute leaf",
                     f"fingerprint other than {e['fp'][:16]}", f"m1 {(pre[0] or '-')[:16]}, m2 {(pre[1] or '-')[:16]}",
                     "pass" if e["fp"] not in pre else "fail")
        t = time.time()
        c, err = self.py_call(lambda: self.py.certificates.add(*e["files"]), "py add exp")
        self.exp_t = {"added": t, "answer": c, "err": err, "cert": e}
        self.out.obs(r, "two-minute certificate added", "accepted", f"{self.norm_py(c) if c else err}", "pass" if c else "fail")
        if c:
            self.exp_t["expires"] = c.expires_at.timestamp()
            self.out.say(f"exp certificate expires_at {c.expires_at.isoformat()} ({self.exp_t['expires'] - time.time():.0f} s from now)")
            ok = self.wait_serving(H_EXP, e["fp"])
            self.out.obs(r, "before expires_at the handshake returns the uploaded leaf", f"leaf {e['fp'][:16]} at m1 and m2",
                         f"served: {bool(ok)}", "pass" if ok else "fail")

    # ------------------------------------------------------------------ A: VCERT-001
    def a(self):
        r = "VCERT-001"
        x = self.pki.leaf("cmp", [f"cmp.{DOMAIN}", f"cmp2.{DOMAIN}"], 300)
        files = x["files"]
        cid = x["id"]
        # the same certificate through all three clients: Python adds (201), the CLI and HTTP re-add the
        # identical files (200, the stored certificate): their answers are compared field by field
        c, err = self.py_call(lambda: self.py.certificates.add(*files), "py add cmp")
        rc, d_cli, _, _ = self.cli("cert", "add", *files, stdin=b"")
        st, d_http = self.call("POST", "/v3/certificates", {"files": [b64(p) for p in files]})
        self.out.check(r, "add: Python, CLI and HTTP answers equal (Python first add, CLI and HTTP identical re-add)", lambda: (
            f"equal on {FIELDS}; CLI rc 0; HTTP 200", f"python {self.norm_py(c) if c else err}; cli rc {rc} {self.norm_wire(d_cli) if d_cli else d_cli}; http {st} "
            f"{self.norm_wire(d_http) if d_http else d_http}",
            bool(c) and rc == 0 and st == 200 and self.norm_py(c) == self.norm_wire(d_cli) == self.norm_wire(d_http)))
        self.out.check(r, "add: the answer's id is the first 12 hex of the leaf SHA-256", lambda: (cid, str(c.id if c else None), bool(c) and c.id == cid))
        # list
        lp, _ = self.py_call(lambda: self.py.certificates.list(), "py list")
        rcl, dl_cli, _, _ = self.cli("cert", "list")
        stl, dl_http = self.call("GET", "/v3/certificates")
        pick = lambda items: next((i for i in items if i.get("id") == cid), None)  # noqa: E731
        ip = next((self.norm_py(i) for i in (lp or []) if i.id == cid), None)
        ic = pick((dl_cli or {}).get("items", []))
        ih = pick((dl_http or {}).get("items", []))
        # (1.2.6) a domain with no certificate yet is an entry without an id: in the SDK's and the CLI's list
        # itself, in `pending` beside `items` over HTTP. Ids are compared for the entries that have one, the
        # others by domains, kind and routes.
        self.list_answers(lp, dl_cli, dl_http)
        py_all, cli_all = list(lp or []), (dl_cli or {}).get("items", [])
        http_items, http_pending = (dl_http or {}).get("items", []), (dl_http or {}).get("pending", [])
        ids_of = lambda items: sorted(i["id"] for i in items if i.get("id") is not None)  # noqa: E731
        py_ids = sorted(i.id for i in py_all if i.id is not None)
        self.out.check(r, "list: the same certificate and the same set of ids from all three", lambda: (
            f"equal entries on {FIELDS}; equal id sets (entries that have an id; every HTTP item has one)",
            f"python {ip}; cli {self.norm_wire(ic) if ic else ic}; http {self.norm_wire(ih) if ih else ih}; id sets "
            f"{py_ids} / {ids_of(cli_all)} / {ids_of(http_items)}; http items without an id {sum(1 for i in http_items if not i.get('id'))}",
            bool(ip and ic and ih) and ip == self.norm_wire(ic) == self.norm_wire(ih) and py_ids == ids_of(cli_all) == ids_of(http_items)
            and all(i.get("id") for i in http_items)))
        without = lambda rows: sorted((list(d.get("domains") or []), d.get("kind"), list(d.get("routes") or [])) for d in rows)  # noqa: E731
        self.out.check(r, "list: the entries without an id are the same from all three (domains, kind, routes)", lambda: (
            "equal entries from Python (id None), nca cert list (no id) and HTTP `pending`, all on one page",
            f"python {sorted((list(i.domains), i.kind, list(i.routes)) for i in py_all if i.id is None)}; "
            f"cli {without(d for d in cli_all if d.get('id') is None)}; http {without(http_pending)}; next_page_token {(dl_http or {}).get('next_page_token')}",
            lp is not None and rcl == 0 and stl == 200 and (dl_http or {}).get("next_page_token") is None
            and sorted((list(i.domains), i.kind, list(i.routes)) for i in py_all if i.id is None)
            == without(d for d in cli_all if d.get("id") is None) == without(http_pending)))
        # get
        gp, _ = self.py_call(lambda: self.py.certificates.get(cid), "py get")
        rcg, dg_cli, _, _ = self.cli("cert", "get", cid)
        stg, dg_http = self.call("GET", f"/v3/certificates/{cid}")
        self.out.check(r, "get: equal objects", lambda: (f"equal on {FIELDS}", f"python {self.norm_py(gp) if gp else None}; cli {dg_cli and self.norm_wire(dg_cli)}; http {stg} {dg_http and self.norm_wire(dg_http)}",
                        bool(gp and dg_cli and dg_http) and self.norm_py(gp) == self.norm_wire(dg_cli) == self.norm_wire(dg_http)))
        # get of an unknown id: kind and path
        gnp, gne = self.py_call(lambda: self.py.certificates.get("0" * 12), "py get unknown")
        _, gnc, _, _ = self.cli("cert", "get", "0" * 12)
        gns, gnh = self.call("GET", f"/v3/certificates/{'0' * 12}")
        # remove: Python (returns None; removal shown by get), then CLI and HTTP removals of a re-added copy
        _, rerr = self.py_call(lambda: self.py.certificates.remove(cid), "py remove")
        after, aerr = self.py_call(lambda: self.py.certificates.get(cid), "py get after remove")
        self.out.check(r, "remove: Python removes it (get is then not_found)", lambda: ("remove returns, then NotFoundError", f"remove error {rerr}; get after: {aerr and aerr['class']}",
                        rerr is None and aerr is not None and aerr["class"] == "NotFoundError"))
        self.py_call(lambda: self.py.certificates.add(*files), "py re-add cmp")
        rcr, dr_cli, _, _ = self.cli("cert", "remove", cid)
        self.py_call(lambda: self.py.certificates.add(*files), "py re-add cmp 2")
        str_, dr_http = self.call("DELETE", f"/v3/certificates/{cid}")
        rcr2, dr2_cli, _, _ = self.cli("cert", "remove", cid)
        str2, dr2_http = self.call("DELETE", f"/v3/certificates/{cid}")
        self.out.check(r, "remove: CLI and HTTP answer {removed: true}, then {removed: false}", lambda: (
            '{"removed": true} then {"removed": false} from both', f"cli {dr_cli} then {dr2_cli}; http {str_} {dr_http} then {str2} {dr2_http}",
            dr_cli == {"removed": True} and dr_http == {"removed": True} and dr2_cli == {"removed": False} and dr2_http == {"removed": False} and str_ == str2 == 200))
        # errors
        enc = self.pki.leaf("enc", [f"enc.{DOMAIN}"], 300)
        encfile = os.path.join(self.pki.dir, "enc.p8")
        key = self.keyobj(enc)
        with open(encfile, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(ENC_PW.encode())))
        self.out.secrets.update([ENC_PW, PFX_PW])
        efiles = [enc["files"][0], enc["files"][1], encfile]

        def err_py(call):
            v, e = self.py_call(call, "py error")
            return (e["class"], e["code"], e["status"], e["path"], e["message"]) if e else ("stored", None, None, None, None)

        def err_cli(*args, stdin=b""):
            rc, j, so, se = self.cli(*args, stdin=stdin)
            e = (j or {}).get("error", j) if isinstance(j, dict) else {}
            return (rc, e.get("code"), e.get("path"), (e.get("message") or "")[:120])

        def err_http(body, method="POST", path="/v3/certificates"):
            st, j = self.call(method, path, body)
            e = (j or {}).get("error", {}) if isinstance(j, dict) else {}
            return (st, e.get("code"), e.get("path"), (e.get("message") or "")[:120], e.get("details"))

        for name, py_pw, cli_in, http_pw in (("missing password", None, b"", None), ("wrong password", "wrong-password-1", b"wrong-password-1\n", "wrong-password-1")):
            pe = err_py(lambda: self.py.certificates.add(*efiles, password=py_pw))
            ce = err_cli("cert", "add", *efiles, stdin=cli_in)
            body = {"files": [b64(p) for p in efiles]}
            if http_pw:
                body["password"] = http_pw
            he = err_http(body)
            self.out.check(r, f"error: {name}: kind and path equal across Python, CLI and HTTP", lambda: (
                "kind invalid and path password from all three",
                f"python {pe[:4]} | cli {ce} | http {he[:4]}",
                pe[1] == ce[1] == he[1] == "invalid" and pe[3] == ce[2] == he[2] == "password"))
            self.out.obs(r, f"error: {name}: messages (info)", "the plan's message", f"python {pe[4]!r} | cli {ce[3]!r} | http {he[3]!r}", "info")
        # the unknown-id get
        gp_k = (gne["class"], gne["code"], gne["path"]) if gne else None
        gc_k = ((gnc or {}).get("error", gnc) or {}) if isinstance(gnc, dict) else {}
        gh_k = ((gnh or {}).get("error", {})) if isinstance(gnh, dict) else {}
        self.out.check(r, "error: get of an unknown id: kind and path equal", lambda: (
            "not_found, no path, from all three", f"python {gp_k}; cli {gc_k.get('code')} {gc_k.get('path')}; http {gns} {gh_k.get('code')} {gh_k.get('path')}",
            gp_k is not None and gp_k[1] == gc_k.get("code") == gh_k.get("code") == "not_found" and (gp_k[2] or None) == (gc_k.get("path") or None) == (gh_k.get("path") or None)))
        self.efiles = efiles

    # ------------------------------------------------------------------ B setup: PFX, deploy, conflict
    def b_setup(self):
        r = "VCERT-004"
        p = self.pki.leaf("pfx", [H_APP], 300)
        self.ids["pfx"], self.fp["pfx"] = p["id"], p["fp"]
        key = self.keyobj(p)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        body = b"".join(l for l in pem.splitlines() if not l.startswith(b"-----"))
        scalar = key.private_numbers().private_value.to_bytes(32, "big")
        self.pfx_key = {"body": body, "der": der, "scalar": scalar, "pem": pem}
        self.out.secrets.update([body.decode(), pem.decode()])
        cert = x509.load_pem_x509_certificate(open(p["files"][0], "rb").read())
        cas = [x509.load_pem_x509_certificate(b) for b in re.findall(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", open(self.pki.chain_path, "rb").read(), re.S)]
        pfx = pkcs12.serialize_key_and_certificates(b"vcertmore", key, cert, cas[:1], serialization.BestAvailableEncryption(PFX_PW.encode()))
        self.pfx_path = os.path.join(self.pki.dir, "site.pfx")
        with open(self.pfx_path, "wb") as f:
            f.write(pfx)
        c, err = self.py_call(lambda: self.py.certificates.add(self.pfx_path, password=PFX_PW), "py add pfx")
        if not c:  # an older PFX encryption, if the modern one is refused
            self.out.obs(r, "PFX with AES-256/PBES2 encryption is accepted", "accepted", f"refused: {err}", "fail")
            legacy = (serialization.PrivateFormat.PKCS12.encryption_builder().kdf_rounds(2048)
                      .key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC).hmac_hash(hashes.SHA1()).build(PFX_PW.encode()))
            pfx = pkcs12.serialize_key_and_certificates(b"vcertmore", key, cert, cas[:1], legacy)
            with open(self.pfx_path, "wb") as f:
                f.write(pfx)
            c, err = self.py_call(lambda: self.py.certificates.add(self.pfx_path, password=PFX_PW), "py add pfx legacy")
        self.out.obs(r, "upload of the password-protected PFX", f"stored with id {p['id']}", f"{self.norm_py(c) if c else err}", "pass" if c and c.id == p["id"] else "fail")
        # unselected certificate for the peer route
        u = self.pki.leaf("unsel", [H_UNSEL], 300)
        self.ids["unsel"] = u["id"]
        self.py_call(lambda: self.py.certificates.add(*u["files"]), "py add unsel")
        ok = self.wait_serving(H_APP, p["fp"], timeout=90)
        self.out.obs(r, "handshake to m1 and m2 returns the uploaded leaf", f"leaf {p['fp'][:16]}", f"served at both: {bool(ok)}", "pass" if ok else "fail")
        # conflict across the three clients (VCERT-001), with the route in place
        r1 = "VCERT-001"
        pid = p["id"]
        _, e_py = self.py_call(lambda: self.py.certificates.remove(pid), "py remove conflict")
        rc, j, so, se = self.cli("cert", "remove", pid)
        e_cli = (j or {}).get("error", j) if isinstance(j, dict) else {}
        st, j = self.call("DELETE", f"/v3/certificates/{pid}", label="conflict error")
        e_http = (j or {}).get("error", {}) if isinstance(j, dict) else {}
        self.conflict_http = j
        self.out.check(r1, "error: removal conflict: kind and path equal across Python, CLI and HTTP", lambda: (
            "conflict, same path (none), from all three",
            f"python {e_py and (e_py['class'], e_py['code'], e_py['status'], e_py['path'])}; cli rc {rc} {e_cli.get('code')} {e_cli.get('path')}; http {st} {e_http.get('code')} {e_http.get('path')} details {e_http.get('details')}",
            e_py is not None and e_py["code"] == e_cli.get("code") == e_http.get("code") == "conflict" and (e_py["path"] or None) == (e_cli.get("path") or None) == (e_http.get("path") or None)))
        self.out.obs(r1, "error: removal conflict: messages (info)", "names the routes", f"python {e_py and e_py['message']!r} | cli {e_cli.get('message')!r} | http {e_http.get('message')!r}", "info")

    # ------------------------------------------------------------------ B: search
    def needles(self):
        k = self.pfx_key
        body = k["body"]
        chunks = [body[i:i + 24] for i in range(56, len(body) - 23, 24)]
        return {"key base64 body (PKCS#8 PEM, newlines removed)": [body], "key base64 line chunks (24 characters from offset 56)": chunks,
                "key DER bytes (PKCS#8)": [k["der"]], "private scalar (32 bytes)": [k["scalar"]],
                "PFX password": [PFX_PW.encode()], "encrypted-key password": [ENC_PW.encode()]}

    @staticmethod
    def search(sources, needles):
        hits = {}
        for sname, data in sources.items():
            if isinstance(data, str):
                data = data.encode()
            found = [n for n, alts in needles.items() if any(a in data for a in alts)]
            if found:
                hits[sname] = found
        return hits

    def tree(self, m):
        rc, so, se = dx(m, "tar", "-C", "/var/lib/nca", "--exclude=./volumes", "-cf", "-", ".", timeout=180)
        files, modes = {}, {}
        if not so:
            return files, modes, f"tar rc {rc}: {se[-200:]!r}"
        with tarfile.open(fileobj=io.BytesIO(so)) as t:
            for mem in t.getmembers():
                name = mem.name.lstrip("./") or "."
                modes[name] = (oct(mem.mode & 0o7777), "dir" if mem.isdir() else "file")
                if mem.isfile():
                    files[name] = t.extractfile(mem).read()
        return files, modes, None

    def logs(self, m):
        out = {}
        dl = sh(["docker", "logs", f"{PREFIX}-{m}"], 60)
        out["docker logs"] = dl[1] + dl[2]
        out["journal nca"] = dx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "verbose", timeout=120)[1]
        out["journal all"] = dx(m, "journalctl", "--no-pager", "-o", "cat", timeout=120)[1]
        out["nca events --daemon"] = dx(m, "nca", "--json", "events", "--daemon", "--limit", "1000", timeout=60)[1]
        rc, so, _ = dx(m, "docker", "ps", "-aq")
        for cid in so.decode().split():
            r2 = dx(m, "docker", "logs", cid, timeout=60)
            out[f"inner container {cid[:12]} logs"] = r2[1] + r2[2]
        for f in ("/var/log/nca.log", "/var/log/nca/nca.log"):
            rc, so, _ = dx(m, "cat", f)
            if rc == 0:
                out[f] = so
        return out

    def ingress(self, m):
        """(1.2.6) What stands for Caddy's admin answer and autosave file: the ingress's state directory (the table and
        the certificate files) and what its control sockets answer."""
        out = {}
        _, so, _ = dx(m, "tar", "-C", "/var/lib/nca-ingress/", "-cf", "-", ".", timeout=180)
        modes, files = {}, {}
        if so:
            with tarfile.open(fileobj=io.BytesIO(so)) as t:
                for mem in t.getmembers():
                    name = os.path.normpath(mem.name)
                    modes[name] = (oct(mem.mode & 0o7777), "dir" if mem.isdir() else "file")
                    if mem.isfile():
                        files[name] = t.extractfile(mem).read()
        for name, data in files.items():
            out[f"/var/lib/nca-ingress/{name}"] = data
            if name.endswith(".json"):  # keys and chains lie in JSON strings: search them as the text they are
                out[f"/var/lib/nca-ingress/{name} (decoded)"] = data.replace(b"\\n", b"\n").replace(b"\\/", b"/")
        pid = sh(["docker", "inspect", "-f", "{{.State.Pid}}", f"{PREFIX}-{m}"], 60)[1].decode().strip()
        _, so, _ = sh(["sudo", "-n", "python3", os.path.join(HERE, "ingress_socket.py"), pid], 60)
        out["control socket"] = so
        self.ingress_modes[m], self.ingress_files[m] = modes, files
        return out

    ingress_modes, ingress_files = {}, {}

    def peer_identity(self, m, files):
        """(cert file, key file) of the machine's own peer credentials, from its local.db, or (None, reason)."""
        tmp = tempfile.mkdtemp(dir=self.work)
        for name in ("local.db", "local.db-wal", "local.db-shm"):
            if name in files:
                with open(os.path.join(tmp, name), "wb") as f:
                    f.write(files[name])
        texts = []
        try:
            con = sqlite3.connect(os.path.join(tmp, "local.db"))
            for (t,) in con.execute("select name from sqlite_master where type='table'").fetchall():
                for row in con.execute(f'select * from "{t}"'):
                    for v in row:
                        if isinstance(v, (bytes, str)):
                            s = v.decode(errors="ignore") if isinstance(v, bytes) else v
                            if "-----BEGIN" in s:
                                texts.append(s)
        except Exception as e:  # noqa: BLE001
            return None, f"local.db unreadable: {type(e).__name__}: {e}"
        keys = [t for t in texts if "PRIVATE KEY" in t]
        certs = [c for t in texts for c in re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", t, re.S)]
        for kt in keys:
            try:
                kobj = serialization.load_pem_private_key(re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", kt, re.S).group(0).encode(), None)
            except Exception:  # noqa: BLE001
                continue
            pub = kobj.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
            for c in certs:
                cert = x509.load_pem_x509_certificate(c.encode())
                if cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo) == pub:
                    cf, kf = os.path.join(self.work, f"peer-{m}.crt"), os.path.join(self.work, f"peer-{m}.key")
                    with open(cf, "w") as f:
                        f.write(c + "\n")
                    fd = os.open(kf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(kobj.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
                    return (cf, kf), None
        return None, f"no readable certificate and key pair in local.db ({len(keys)} key blocks, {len(certs)} certificates; the identity may be sealed)"

    def peer(self, ident, method, path, body=None):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.load_cert_chain(*ident)
        try:
            c = http.client.HTTPSConnection(IPS["m1"], 7400, context=ctx, timeout=30)
            c.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json", "x-nca-daemon-version": self.version})
            r = c.getresponse()
            return r.status, r.read()
        except Exception as e:  # noqa: BLE001
            return None, f"{type(e).__name__}: {e}".encode()

    def b_search(self):
        r = "VCERT-004"
        needles = self.needles()
        # control: planted copies are found by every needle
        planted = planted_copies(self.pfx_key)
        pem = self.pfx_key["pem"]
        planted["planted/in-a-json-string (decoded)"] = json.dumps({"key": pem.decode()}).encode().replace(b"\\n", b"\n")
        ph = self.search(planted, needles)
        found_by = {n for v in ph.values() for n in v}
        self.out.check(r, "control: the search finds planted copies of the key (PEM, DER, re-wrapped PEM, passwords)", lambda: (
            "every needle found in a planted file", f"found {sorted(found_by)}; missing {sorted(set(needles) - found_by)}",
            found_by == set(needles) and "planted/rewrapped.pem" in ph and "key base64 line chunks (24 characters from offset 56)" in ph["planted/rewrapped.pem"]))
        sources, modes, trees = {}, {}, {}
        for m in ("m1", "m2", "m3"):
            files, md, err = self.tree(m)
            trees[m] = files
            modes[m] = md
            if err:
                self.out.obs(r, f"{m}: copy of /var/lib/nca", "readable", err, "fail")
            for n, data in files.items():
                sources[f"{m}:/var/lib/nca/{n}"] = data
            for n, data in {**self.logs(m), **self.ingress(m)}.items():
                sources[f"{m}:{n}"] = data
        sources.update({f"admin api answer: {k}": v for k, v in self.raw.items()})
        ev = self.cl.events(0)
        sources["event stream (GET /v3/events from 0)"] = json.dumps(ev)
        sources["events with certificate types"] = json.dumps([e for e in ev if str(e.get("type", "")).startswith("certificate")])
        # the peer identities and the view
        self.idents = {}
        for m in ("m1", "m2", "m3"):
            ident, why = self.peer_identity(m, trees[m])
            self.idents[m] = ident
            self.out.say(f"peer identity {m}: {'found' if ident else why}")
        view_note = "not obtained"
        for m in ("m2", "m3"):
            if self.idents.get(m):
                st, body = self.peer(self.idents[m], "GET", "/peer/v1/view")
                self.out.say(f"GET /peer/v1/view as {m} -> {st}, {len(body)} bytes")
                if st == 200:
                    sources[f"serialized view (GET /peer/v1/view as {m})"] = body
                    view_note = f"GET /peer/v1/view with {m}'s peer credentials"
        # a backup archive
        bpath = os.path.join(self.work, "backup.db")
        rc, _, so, se = self.cli("cluster", "backup", "-o", bpath)
        self.backup_path = bpath if rc == 0 and os.path.exists(bpath) else None
        if self.backup_path:
            sources["backup archive"] = open(bpath, "rb").read()
        self.out.obs(r, "backup archive taken", "rc 0 and a file", f"rc {rc}, {os.path.getsize(bpath) if self.backup_path else 0} bytes", "pass" if self.backup_path else "fail")
        hits = self.search(sources, needles)
        with open(os.path.join(self.out.outdir, "search.json"), "w") as f:
            json.dump({"needles": {k: len(v) for k, v in needles.items()},
                       "sources": {s: {"bytes": len(d if isinstance(d, (bytes, bytearray)) else d.encode()), "hits": hits.get(s, [])} for s, d in sorted(sources.items())},
                       "serialized_view": view_note}, f, indent=1)
        kp = "certificates/" + hashlib.sha256(self.ids["pfx"].encode()).hexdigest() + ".json"
        expected = {f"m1:/var/lib/nca-ingress/{kp}", f"m2:/var/lib/nca-ingress/{kp}"}
        got = {s.replace(" (decoded)", "") for s in hits}
        self.out.check(r, "the key (base64, DER, scalar) and the passwords are found only in the ingress's state directory (certificates/<hash of id>.json) on m1 and m2", lambda: (
            f"hits only in {sorted(expected)}", f"hits in {sorted(got)}; needles per hit {[(s, h) for s, h in hits.items()][:6]}", got == expected))
        cls = {"admin API answers": sum(1 for s in sources if s.startswith("admin api")), "event stream": 1, "daemon logs": sum(1 for s in sources if "journal" in s or "docker logs" in s or "inner container" in s),
               "table": [len(sources.get(f"{m}:/var/lib/nca-ingress/table.json", b"")) for m in ("m1", "m2")], "control socket": [len(sources.get(f"{m}:control socket", b"")) for m in ("m1", "m2")],
               "state.db/local.db": [sorted(s for s in sources if s.endswith(("state.db", "local.db")))], "backup": bool(self.backup_path), "view": view_note}
        self.out.obs(r, "what was searched (info)", "table and control socket non-empty on m1 and m2", json.dumps(cls)[:900], "info")
        # modes
        for m in ("m1", "m2"):
            d, f = self.ingress_modes[m].get("certificates"), self.ingress_modes[m].get(kp)
            self.out.check(r, f"{m}: the key's file has mode 0600 inside a 0700 directory", lambda: ("('0o600', 'file') in ('0o700', 'dir')", f"file {f}, directory {d}", f == ("0o600", "file") and d == ("0o700", "dir")))
        absent = [n for n in list(trees["m3"]) + list(self.ingress_files["m3"]) if n.startswith("certificates/") or n.endswith("key.pem")]
        rc, so, _ = dx("m3", "find", "/var/lib", "/etc", "/root", "-xdev", "-name", "key.pem", "-path", "*certs*")
        self.out.check(r, "m3 (no ingress): no certs directory, no key.pem", lambda: ("no file", f"tree {absent}; find {so.decode().split()}", not absent and not so.strip()))
        self.trees = trees

    # ------------------------------------------------------------------ B: access table
    def mint(self):
        m = {}
        for scope in ("read", "infrastructure"):
            rc, j, so, se = self.cli("token", "create", "--scope", scope, label=f"token {scope}")
            m[scope] = tokval(j, so)
        rc, j, so, se = self.cli("token", "create", "--scope", "deploy", "--workload", f"app/{APP}", label="token deploy")
        m["deploy"] = tokval(j, so)
        rc, j, so, se = self.cli("machine", "invite", "--role", "worker", label="invite")
        m["join token"] = tokval(j, so)
        m["admin"] = self.cl.key
        for k, v in m.items():
            if v:
                self.out.secrets.add(v)
        st, j = self.call("POST", "/v3/tokens", {"scope": "certificates.read", "expires_in": None}, label="custom role token attempt")
        m["_custom"] = (st, j)
        return m

    def b_access(self):
        r = "VCERT-004"
        creds = self.mint()
        pid = self.ids["pfx"]
        addbody = {"files": [b64(p) for p in self.pki.leaves["pfx"]["files"]]}
        # identical re-add of the PFX's certificate (files, not PFX) is harmless if it were allowed
        table = {  # credential -> (list, get, add, remove)
            "admin": (200, 200, 200, 200), "read": (200, 200, 403, 403),
            "deploy": (403, 403, 403, 403), "infrastructure": (403, 403, 403, 403), "join token": (403, 403, 403, 403)}
        for name, want in table.items():
            key = creds.get(name)
            if not key:
                self.out.obs(r, f"access: {name} credential", "minted", "could not be minted", "fail")
                continue
            got = (self.call("GET", "/v3/certificates", key=key, label=f"access {name} list")[0],
                   self.call("GET", f"/v3/certificates/{pid}", key=key, label=f"access {name} get")[0],
                   self.call("POST", "/v3/certificates", addbody, key=key, label=f"access {name} add")[0],
                   self.call("DELETE", f"/v3/certificates/{'0' * 12}", key=key, label=f"access {name} remove")[0])
            self.out.check(r, f"access: {name} credential: list, get, add, remove statuses", lambda: (f"{want} (admin and read: success is 200 or 201)", f"{got}",
                           all(g == w or (w == 200 and g == 201) for g, w in zip(got, want))))
        st, j = creds["_custom"]
        self.out.obs(r, "access: custom role certificates.read key", "a key can be minted (if /v3 allows it), else not observed",
                     f"POST /v3/tokens scope certificates.read -> {st} {json.dumps(j)[:200]}; not observed (no key minted)", "info")
        self.out.obs(r, "access: responder attempt credential", "403 on all four, if one can be minted", "not observed: no way to mint a responder attempt credential on a running cluster", "info")

    # ------------------------------------------------------------------ B: peer key route
    def b_peer(self):
        r = "VCERT-004"
        ids = self.ids
        pk = self.pfx_key
        route = "/peer/v1/ingress-certificate-keys"

        def contains_key(body):
            return bool(self.search({"body": body}, {k: v for k, v in self.needles().items() if "password" not in k}))

        cases = [("m3", "non-ingress machine m3, the selected ID", [ids["pfx"]], 403),
                 ("m2", "ingress machine m2, an unselected ID", [ids["unsel"]], 403),
                 ("m2", "ingress machine m2, one selected plus one unselected ID", [ids["pfx"], ids["unsel"]], 403)]
        for m, name, idl, want in cases:
            ident = self.idents.get(m)
            if not ident:
                self.out.obs(r, f"peer key route: {name}", f"{want} and no key in the body", "not observed: peer credentials of the machine not obtainable (also covered by an in-process test)", "info")
                continue
            st, body = self.peer(ident, "POST", route, {"ids": idl})
            self.out.say(f"peer {name} -> {st} {body[:200]!r}")
            self.out.check(r, f"peer key route: {name}", lambda: (f"{want} and no key in the body", f"{st}, {len(body)} bytes, key in body: {contains_key(body)}", st == want and not contains_key(body)))
        ident = self.idents.get("m2")
        if ident:
            st, body = self.peer(ident, "POST", route, {"ids": [ids["pfx"]]})
            ok = False
            if st == 200:
                try:
                    got = json.loads(body)["keys"][ids["pfx"]]
                    ok = got.strip() == pk["pem"].decode().strip()
                except Exception:  # noqa: BLE001
                    ok = False
            self.out.obs(r, "control: m2's request for its selected ID returns the key", "200 and the uploaded key", f"{st}, key equals the uploaded key: {ok}", "pass" if ok else "fail")
        else:
            self.out.obs(r, "control: m2's request for its selected ID returns the key", "200 and the key", "not observed: peer credentials of m2 not obtainable", "info")

    # ------------------------------------------------------------------ C2: partition and restart
    NFT = """table inet vcmore {{
  chain cin {{ type filter hook input priority -300; policy accept; ip saddr {m1} drop; }}
  chain cout {{ type filter hook output priority -300; policy accept; ip daddr {m1} drop; }}
}}
"""

    def pid(self, m):
        return dx(m, "systemctl", "show", "-p", "MainPID", "--value", "nca")[1].decode().strip()

    def c2(self):
        r = "VCERT-005"
        fp = self.fp["pfx"]
        pre = [handshake(IPS["m2"], H_APP)["fp"] for _ in range(2)]
        self.out.obs(r, "before the cut m2 returns the uploaded leaf", f"leaf {fp[:16]}", f"{[(x or '-')[:16] for x in pre]}", "pass" if all(x == fp for x in pre) else "fail")
        pid0 = self.pid("m2")
        caddy0 = dx("m2", "docker", "ps", "--format", "{{.ID}} {{.Image}} {{.Status}}")[1].decode().strip()
        rc, _, se = dx("m2", "nft", "-f", "-", data=self.NFT.format(m1=IPS["m1"]).encode())
        time.sleep(3)
        rc2, so2, _ = dx("m2", "curl", "-sk", "-m", "4", f"https://{IPS['m1']}:7400/", timeout=20)
        cut = rc == 0 and rc2 != 0
        self.out.obs(r, "m2 is cut off from the only voter m1", "nft rule loaded, a request from m2 to m1:7400 fails", f"nft rc {rc} {se[-100:]!r}; curl rc {rc2}", "pass" if cut else "fail")
        rc, _, se = dx("m2", "nca", "restart", timeout=120)
        time.sleep(5)
        pid1 = self.pid("m2")
        self.out.obs(r, "the daemon of m2 restarted", "a new main PID", f"pid {pid0} -> {pid1}; restart rc {rc}", "pass" if pid1 and pid1 != pid0 and pid1 != "0" else "fail")
        seen = []
        end = time.time() + 75
        while time.time() < end:
            seen.append(handshake(IPS["m2"], H_APP)["fp"])
            time.sleep(5)
        caddy1 = dx("m2", "docker", "ps", "--format", "{{.ID}} {{.Image}} {{.Status}}")[1].decode().strip()
        self.out.obs(r, "m2 keeps returning the uploaded leaf with no voter reachable, after the daemon restart",
                     f"every handshake over 75 s returns {fp[:16]}", f"{len(seen)} handshakes, matching {sum(1 for x in seen if x == fp)}, other {sorted({(x or '-')[:16] for x in seen if x != fp})}",
                     "pass" if seen and all(x == fp for x in seen) else "fail")
        self.out.obs(r, "the proxy container on m2 across the restart (info)", "recorded", f"before: {caddy0!r}; after: {caddy1!r}", "info")
        st = dx("m2", "nca", "status", timeout=20)
        self.out.say(f"nca status on m2 during the cut: rc {st[0]} {st[1][:200]!r} {st[2][:200]!r}")
        dx("m2", "nft", "delete", "table", "inet", "vcmore")
        ok = wait_for(lambda: sum(1 for x in (self.cl.nca_json("machines")[1] or {}).get("items", []) if x.get("state", x.get("status")) == "active") >= 3, 90, 3)
        self.out.obs(r, "after the cut is lifted m2 is active again (info)", "3 active machines", f"{bool(ok)}", "info")

    # ------------------------------------------------------------------ C3
    def c3(self):
        r = "VCERT-005"
        t = self.exp_t
        if not t or not t.get("answer"):
            self.out.obs(r, "two-minute certificate still served and listed after expires_at", "see C1", "not run: the certificate was not added", "fail")
            return
        late = t["expires"] + 10 - time.time()
        if late > 0:
            time.sleep(late)
        e = t["cert"]
        fps = [handshake(IPS[m], H_EXP)["fp"] for m in ("m1", "m2")]
        listed = [c.id for c in (self.py_call(lambda: self.py.certificates.list(), "py list late")[0] or [])]
        cli_listed = [c.get("id") for c in ((self.cli("cert", "list")[1] or {}).get("items", []))]
        late_s = time.time() - t["expires"]
        self.out.obs(r, "a certificate past its expires_at is still returned by a handshake and nca cert list holds it",
                     f"handshake returns {e['fp'][:16]} on m1 and m2, {e['id']} in the list, at least 10 s after expires_at",
                     f"{late_s:.0f} s after expires_at: handshakes {[(x or '-')[:16] for x in fps]}; python list holds it {e['id'] in listed}; nca cert list holds it {e['id'] in cli_listed}",
                     "pass" if all(x == e["fp"] for x in fps) and e["id"] in listed and e["id"] in cli_listed else "fail")

    # ------------------------------------------------------------------ D
    def d(self):
        r = "VCERT-005"
        fp = self.fp["pfx"]
        self.cli("cert", "remove", self.ids["exp"], "--force")
        bpath = os.path.join(self.work, "backup2.db")
        rc, _, _, _ = self.cli("cluster", "backup", "-o", bpath)
        rapath = os.path.join(self.work, "restore-authority.json")
        rc2, _, _, _ = self.cli("cluster", "restore-authority", "--out", rapath)
        if rc or rc2:
            self.out.obs(r, "backup and restore authority", "taken", f"backup rc {rc}, authority rc {rc2}", "fail")
            return
        sha = hashlib.sha256(open(rapath, "rb").read()).hexdigest()
        up = subprocess.run(["bash", os.path.join(HERE, "vcert_more.sh"), "m4", self.nca_bin, self.work], capture_output=True, text=True)
        if up.returncode != 0:
            self.out.obs(r, "fresh machine m4", "up", f"rc {up.returncode}: {up.stderr.strip()[-300:]}", "fail")
            return
        for f in (bpath, rapath):
            sh(["docker", "cp", f, f"{PREFIX}-m4:/root/{os.path.basename(f)}"])
        rc, so, se = dx("m4", "nca", "--json", "setup", "--name", "restored", "--advertise", f"{IPS['m4']}:7400", "--restore", "/root/backup2.db",
                        "--restore-authority", "/root/restore-authority.json", "--restore-authority-sha256", sha, timeout=300)
        try:
            self.out.secrets.add(json.loads(so)["api_key"])
        except Exception:  # noqa: BLE001
            pass
        self.out.obs(r, "restore into a fresh machine (new cluster)", "setup --restore succeeds", f"rc {rc} {se[-200:]!r}", "pass" if rc == 0 else "fail")
        if rc:
            return
        pre = wait_for(lambda: handshake(IPS["m4"], H_APP)["fp"] == fp, 240, 3)
        self.out.obs(r, "the restored controller serves the covered route with the same fingerprint", f"leaf {fp[:16]}", f"served: {bool(pre)}", "pass" if pre else "fail")
        # join m2 (wiped) as an ingress machine
        dx("m2", "nca", "uninstall", "--purge", timeout=300)
        rc, so, _ = dx("m4", "nca", "--json", "machine", "invite", "--role", "worker")
        try:
            tok = json.loads(so)["value"]
        except Exception:  # noqa: BLE001
            tok = None
        if not tok:
            self.out.obs(r, "invite on the restored cluster", "a join token", f"rc {rc}", "fail")
            return
        self.out.secrets.add(tok)
        rc, so, se = dx("m2", "nca", "join", "--peer", f"{IPS['m4']}:7400", "--token-stdin", "--advertise", f"{IPS['m2']}:7400", "--ingress", data=tok.encode(), timeout=240)
        self.out.obs(r, "m2 joins the restored cluster as an ingress machine", "join succeeds", f"rc {rc} {se[-200:]!r}", "pass" if rc == 0 else "fail")
        ok = wait_for(lambda: handshake(IPS["m2"], H_APP)["fp"] == fp, 240, 3)
        got = handshake(IPS["m2"], H_APP)
        self.out.obs(r, "the joined ingress machine returns the same leaf for the covered route after restore", f"leaf {fp[:16]}",
                     f"served: {bool(ok)} ({(got['fp'] or '-')[:16]} {got['err'] or ''})", "pass" if ok else "fail")


def planted_copies(k):
    """Planted copies for the control: wrapped PEM, one-line base64 body, DER, re-wrapped PEM, passwords."""
    return {"planted/key.pem": k["pem"], "planted/oneline.txt": k["body"], "planted/key.der": k["der"],
            "planted/pw.txt": (PFX_PW + "\n" + ENC_PW).encode(),
            "planted/rewrapped.pem": b"\n".join(k["body"][i:i + 76] for i in range(0, len(k["body"]), 76))}


def control_only(outdir):
    """The control of the search without a cluster: a fresh P-256 key, planted copies, every needle."""
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    k = {"pem": pem, "der": der, "body": b"".join(l for l in pem.splitlines() if not l.startswith(b"-----")),
         "scalar": key.private_numbers().private_value.to_bytes(32, "big")}
    needles = More.needles(type("K", (), {"pfx_key": k})())
    hits = More.search(planted_copies(k), needles)
    found = {n for v in hits.values() for n in v}
    ok = found == set(needles) and "key base64 line chunks (24 characters from offset 56)" in hits.get("planted/rewrapped.pem", [])
    with open(os.path.join(outdir, "control-rerun.json"), "w") as f:
        json.dump({"record": "VCERT-004", "name": "control: the search finds planted copies of the key (offline rerun with a fresh key)",
                   "needles": sorted(needles), "found": sorted(found), "hits_per_planted_file": hits, "verdict": "pass" if ok else "fail"}, f, indent=1)
    print("control rerun:", "pass" if ok else "fail", sorted(set(needles) - found))
    return 0 if ok else 1


def tokval(j, so):
    if isinstance(j, dict):
        for k in ("value", "token", "key", "api_key"):
            if isinstance(j.get(k), str):
                return j[k]
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("nca_bin")
    ap.add_argument("outdir")
    ap.add_argument("--control-only", action="store_true", help="only the search control, no cluster")
    a = ap.parse_args()
    if a.control_only:
        os.makedirs(a.outdir, exist_ok=True)
        sys.exit(control_only(a.outdir))
    nca_bin, outdir = os.path.abspath(a.nca_bin), os.path.abspath(a.outdir)
    os.makedirs(outdir, exist_ok=True)
    work = tempfile.mkdtemp(prefix="vcertmore-work-")
    os.chmod(work, 0o700)
    out = Out(outdir, work)
    started = time.time()
    up = None
    code = 0
    try:
        out.say(f"vcert_more: nca {nca_bin}, prefix {PREFIX}, subnet {SUBNET}.0/24, work {work}")
        out.say("nca --version: " + sh([nca_bin, "--version"])[1].decode().strip())
        pki = Pki(os.path.join(work, "pki"))
        up = subprocess.run(["bash", os.path.join(HERE, "vcert.sh"), "up", nca_bin, work], capture_output=True, text=True)
        out.say(f"vcert.sh up -> rc {up.returncode} after {time.time() - started:.0f} s {up.stderr[-600:]}")
        if up.returncode != 0:
            out.obs("SETUP", "three machines up and enrolled", "m1 setup, m2 worker --ingress, m3 worker", f"vcert.sh up rc {up.returncode}: {up.stderr.strip()[-300:]}", "fail")
            code = 2
            return
        mo = More(out, nca_bin, work, pki)

        def phase(name, fn):
            try:
                fn()
            except Exception:  # noqa: BLE001
                out.say(traceback.format_exc())
                out.obs("SETUP", f"{name} runs to its end", "no exception", traceback.format_exc().strip().splitlines()[-1], "fail")

        # the route first: an app with the two covered hosts, so the two-minute certificate has a route
        rc, _, _ = mo.cl.deploy(app_spec(APP, [(H_APP, True), (H_EXP, True)], 1), "more", "240s")
        out.obs("SETUP", "deploy the app with app.vcert.test and exp.vcert.test", "rc 0", f"rc {rc}", "pass" if rc == 0 else "fail")
        phase("C1", mo.c1)
        phase("A", mo.a)
        phase("B setup", mo.b_setup)
        phase("B search", mo.b_search)
        phase("B access", mo.b_access)
        phase("B peer", mo.b_peer)
        phase("C2", mo.c2)
        phase("C3", mo.c3)
        if time.time() - started < float(os.environ.get("VCERT_MORE_D_UNTIL", "900")):
            phase("D", mo.d)
        else:
            out.obs("VCERT-005", "backup, restore, join an ingress machine, same fingerprint", "run", "not run: out of time", "info")
        with open(os.path.join(outdir, "pki.txt"), "w") as f:
            for c in pki.leaves.values():
                f.write(f"{c['label']:8} id {c['id']} sha256 {c['fp']} expires {c['not_after'].isoformat()} names {c['names']}\n")
    except Exception:  # noqa: BLE001
        out.say(traceback.format_exc())
        out.obs("SETUP", "the check runs to its end", "no exception", traceback.format_exc().strip().splitlines()[-1], "fail")
        code = code or 1
    finally:
        down = subprocess.run(["bash", os.path.join(HERE, "vcert_more.sh"), "down", work], capture_output=True, text=True) if up is None or up.returncode != 2 else None
        out.say(f"vcert_more.sh down -> rc {down.returncode if down else 'skipped'} {down.stderr[-300:] if down else ''}")
        key = ""
        try:
            key = open(os.path.join(work, "api_key")).read().strip()
        except OSError:
            pass
        fails = [o for o in out.results if o["verdict"] == "fail"]
        summary = {"nca_bin": nca_bin, "seconds": round(time.time() - started, 1), "observations": len(out.results), "failed": len(fails),
                   "passed": sum(1 for o in out.results if o["verdict"] == "pass"), "info": sum(1 for o in out.results if o["verdict"] == "info")}
        out.t.close()
        with open(os.path.join(outdir, "results.json"), "w") as f:
            json.dump({"summary": summary, "observations": out.results}, f, indent=1)
        secrets = [s for s in out.secrets if s]
        for name in os.listdir(outdir):
            path = os.path.join(outdir, name)
            text = open(path, errors="replace").read()
            red = re.sub(r"nca_v1\.[A-Za-z0-9_.-]+|ncaj_[A-Za-z0-9._~+/=-]+", "[token]", text)  # keys minted for the access table
            if red != text:
                text = red
                open(path, "w").write(text)
            if "PRIVATE KEY" in text or any(s in text for s in secrets) or (key and key in text):
                os.remove(path)
                print(f"vcert_more: removed {name}: it held a secret", file=sys.stderr)
                code = code or 1
        shutil.rmtree(work, ignore_errors=True)
        print(json.dumps(summary))
        for o in fails:
            print(f"FAIL {o['record']} {o['name']}: expected {o['expected']} | observed {o['observed']}")
        sys.exit(code or (1 if fails else 0))


if __name__ == "__main__":
    main()
