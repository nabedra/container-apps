"""VBOX-010 on a real Linux, macOS or Windows host. The cluster runs on another machine.

  native.py offline NCA OUT           the client, contexts, ssh-config and the editor, no cluster
  native.py key OUT                   this job's key pair. Only the public half goes to OUT
  native.py probe NCA OUT HOST CA     only the way of the credential, no sentence of the record
  native.py full NCA OUT HOST CA      everything the record asks for. CA is the SHA-256 of the
                                      cluster's certificate authority, from the person who starts it
Only for a machine that is thrown away: it uses the real home directory and SSH config.
"""
import base64
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import platform
import queue
import re
import shutil
import socket
import ssl
import subprocess as sp
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import zipfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[5] / "sdk/python/src"))
from nabedra_container_apps._key import ApiKey, components

OS = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}[platform.system()]
WINDOWS = OS == "windows"
HOME = Path.home()
SSH_DIR = HOME / ".ssh"
CONFIG = SSH_DIR / "config"
PRIVATE = Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir())) / "vbox010-private"
BOX, SMALL = f"{OS}-laptop", f"{OS}-minimal"
LABEL = f"team={OS}"
PORT = 18210
CLOCK = time.monotonic
FAILED, SECRETS = [], set()
if WINDOWS:
    os.environ["PATH"] = r"C:\Windows\System32\OpenSSH;" + os.environ["PATH"]
MSYS = Path(r"C:\msys64\usr\bin")
UNRELATED = "Host unrelated\n  HostName unrelated.invalid\n  Port 2222\n"
SERVER = f"""exec python3 -u - <<'PY'
import socketserver
class Echo(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            self.wfile.write(line)
with socketserver.ThreadingTCPServer(("127.0.0.1", {PORT}), Echo) as server:
    print("ready")
    server.serve_forever()
PY"""
LISTENERS = f"""python3 - <<'PY'
import json
listeners = []
for table in ("tcp", "tcp6"):
    for row in open('/proc/net/' + table).readlines()[1:]:
        addr, port = row.split()[1].split(':')
        if row.split()[3] == '0A' and int(port, 16) in (22, {PORT}):
            listeners.append([addr == '0100007F', int(port, 16)])
print(json.dumps(listeners))
PY"""


# ─── What is printed. The logs are public. ───

def clean(text):
    if isinstance(text, bytes):
        text = text.decode(errors="replace")
    for secret in sorted(SECRETS, key=len, reverse=True):
        text = text.replace(secret, "***")
    text = re.sub(r"-----BEGIN.*?-----END[^\n]*", "***", text, flags=re.S)
    text = re.sub(r"nca(_v1|_tok_|j_)\S*", "***", text)
    # Anything else that long, except a SHA-256. The hex of a secret is among SECRETS.
    return re.sub(r"[A-Za-z0-9+/_=-]{60,}", lambda m: m[0] if re.fullmatch("[0-9a-f]{64}", m[0]) else "***", text)


def say(*values):
    """To the log and to the file that is uploaded. Nothing else may write to that file."""
    text = clean(" ".join(str(v) for v in values))
    print(text, flush=True)
    with (OUT / "run.txt").open("a", encoding="utf-8", newline="\n") as f:
        f.write(text + "\n")


def hide(key):
    """Before its first use: the runner masks a value from the moment it reads this command.

    The command itself holds the value, so it goes to the runner alone, never through say().
    """
    for part in {key, *components(key)}:
        SECRETS.add(part)
        if os.environ.get("GITHUB_ACTIONS"):
            sys.stdout.write(f"::add-mask::{part}\n")
    sys.stdout.flush()


def check(case, ok, **metrics):
    say(json.dumps(dict(case=case, ok=bool(ok), **metrics)))
    if not ok:
        FAILED.append(case)
    return bool(ok)


def attempt(case, fn, *args):
    try:
        return fn(*args)
    except Exception as exc:
        lines = [f.lineno for f in traceback.extract_tb(exc.__traceback__)[-5:]]
        check(case, False, error=type(exc).__name__, detail=str(exc)[:300], lines=lines)


# ─── Programs ───

def run(*args, data=b"", expect=0, timeout=610, env=None, cwd=None):
    p = sp.run([str(a) for a in args], input=data, capture_output=True, timeout=timeout, env=env, cwd=cwd)
    if expect is not None and p.returncode != expect:
        tail = clean(p.stderr[-1500:]).strip().splitlines()[-8:]
        say("unexpected exit", p.returncode, Path(str(args[0])).name, json.dumps(tail))
        raise RuntimeError("exit " + str(p.returncode))
    return p


def cli(*args, data=b""):
    return json.loads(run(CLI, "--json", *args, data=data).stdout)


class Process:
    """A child whose lines and end are seen by threads, since Windows cannot select on pipes."""

    def __init__(self, *args):
        self.lines, self.errors, self.ended = queue.Queue(), [], None
        self.p = sp.Popen([str(a) for a in args], stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.PIPE)
        for target in (self.read, self.drain, self.watch):
            threading.Thread(target=target, daemon=True).start()

    def read(self):
        for line in self.p.stdout:
            self.lines.put(line.strip())

    def drain(self):
        for line in self.p.stderr:
            self.errors.append(line)

    def watch(self):
        self.p.wait()
        self.ended = CLOCK()

    def line(self, timeout=45):
        try:
            return self.lines.get(timeout=timeout)
        except queue.Empty:
            say("no line", json.dumps(clean(b"".join(self.errors[-6:])).splitlines()))
            raise TimeoutError("no output") from None

    def stop(self):
        if self.p.poll() is None:
            self.p.terminate()
        self.p.wait(timeout=10)


def openssl():
    for path in ("/opt/homebrew/opt/openssl@3/bin/openssl", shutil.which("openssl"),
                 r"C:\Program Files\Git\usr\bin\openssl.exe"):
        if path and Path(path).exists():
            return path
    raise RuntimeError("no openssl")


# ─── The client ───

def select_context(name, key):
    hide(key)
    cli("context", "add", name, "--endpoint", ENDPOINT, "--api-key-stdin", data=key.encode())
    rows = {r["name"]: r["current"] for r in cli("context", "list")["items"]}
    if not check("context " + name, cli("context", "use", name)["current"] == name and name in rows):
        raise RuntimeError("context")


def configure():
    if WINDOWS:  # Python's 0700 there adds an OWNER RIGHTS entry that OpenSSH refuses
        SSH_DIR.mkdir(exist_ok=True)
    else:
        SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    CONFIG.write_text(UNRELATED, newline="\n")
    if not WINDOWS:
        CONFIG.chmod(0o600)
    run(CLI, "box", "ssh-config")
    first = CONFIG.read_bytes()
    run(CLI, "box", "ssh-config")
    second = CONFIG.read_bytes()
    count = second.decode().splitlines().count("Host *.box")
    other = run("ssh", "-G", "unrelated").stdout.decode().splitlines()
    entry = run("ssh", "-G", BOX + ".box").stdout.decode().splitlines()
    preserved = (second.decode().endswith(UNRELATED) and "port 2222" in other
                 and "hostname unrelated.invalid" in other and not any("proxycommand" in o for o in other))
    works = "stricthostkeychecking true" in entry and any(
        e.startswith("proxycommand ") and "box connect" in e for e in entry)
    check("ssh-config twice", first == second and count == 1 and preserved and works,
          identical=first == second, box_entries=count, unrelated=preserved, entry=works,
          kept=second.decode().endswith(UNRELATED),
          read=[o for o in other if o.split()[0] in ("hostname", "port", "user", "proxycommand", "identityfile")])


def versions():
    say("system", platform.platform(), platform.machine())
    say("client", hashlib.sha256(Path(CLI).read_bytes()).hexdigest(), Path(CLI).stat().st_size, "bytes")
    say(run(CLI, "version").stdout.decode().strip().splitlines()[0])
    say(run("ssh", "-V").stderr.decode().strip(), "at", shutil.which("ssh"))
    say(rsync("--version").stdout.decode().splitlines()[0])


def rsync(*args):
    if not WINDOWS:
        return run("rsync", *args)
    return run(MSYS / "rsync.exe", *args, env=dict(os.environ, PATH=f"{MSYS};{os.environ['PATH']}"))


def msys(path):
    path = Path(path).resolve()
    return f"/{path.drive[0].lower()}{path.as_posix()[2:]}"


# ─── VS Code ───

def fetch(url):
    with urllib.request.urlopen(url, timeout=300) as r:
        return r.read()


def editor_program():
    base = PRIVATE.parent / "vscode"
    kind = {"linux": "linux-x64", "macos": "darwin-arm64", "windows": "win32-x64-archive"}[OS]
    program = base / {"linux": "VSCode-linux-x64/bin/code", "windows": "bin/code.cmd",
                      "macos": "Visual Studio Code.app/Contents/Resources/app/bin/code"}[OS]
    if not program.exists():
        base.mkdir()
        about = json.loads(fetch(f"https://update.code.visualstudio.com/api/update/{kind}/stable/latest"))
        data = fetch(about["url"])
        if hashlib.sha256(data).hexdigest() != about["sha256hash"]:
            raise RuntimeError("VS Code download does not match its published hash")
        archive = base / "archive"
        archive.write_bytes(data)
        if WINDOWS:
            zipfile.ZipFile(archive).extractall(base)
        else:
            run(*(["ditto", "-xk", archive, base] if OS == "macos" else ["tar", "-xzf", archive, "-C", base]))
        say("VS Code", about["productVersion"], about["sha256hash"][:16])
    return program


def extension(run_file):
    """The driver as a VSIX, so that the editor installs it as it does any other extension."""
    vsix = PRIVATE.parent / "driver.vsix"
    manifest = ('<?xml version="1.0"?><PackageManifest Version="2.0.0" '
                'xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011"><Metadata>'
                '<Identity Language="en-US" Id="vbox010" Version="0.0.1" Publisher="nca-check"/>'
                '<DisplayName>vbox010</DisplayName><Description>check</Description></Metadata><Installation>'
                '<InstallationTarget Id="Microsoft.VisualStudio.Code"/></Installation><Dependencies/><Assets>'
                '<Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json"/>'
                '</Assets></PackageManifest>')
    types = ('<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
             '<Default Extension=".json" ContentType="application/json"/><Default Extension=".js" '
             'ContentType="application/javascript"/><Default Extension=".vsixmanifest" ContentType="text/xml"/></Types>')
    with zipfile.ZipFile(vsix, "w") as z:
        z.writestr("extension.vsixmanifest", manifest)
        z.writestr("[Content_Types].xml", types)
        for name in ("package.json", "extension.js"):
            z.writestr("extension/" + name, (HERE / "editor" / name).read_text())
        z.writestr("extension/run.json", json.dumps(run_file))
    return vsix


def editor(host, folder, kernel, remote="linux", seconds=600):
    """Open the folder over Remote SSH, change note.txt there, save it and read it back."""
    program = editor_program()
    base = PRIVATE.parent / ("editor-" + host)
    result, line = base / "seen.json", f"edited from {OS} over Remote SSH"
    (base / "data/User").mkdir(parents=True)
    (base / "data/User/settings.json").write_text(json.dumps({
        "security.workspace.trust.enabled": False, "telemetry.telemetryLevel": "off",
        "update.mode": "none", "extensions.autoUpdate": False, "extensions.autoCheckUpdates": False,
        "workbench.startupEditor": "none", "chat.disableAIFeatures": True,
        "remote.SSH.remotePlatform": {host: remote}, "remote.SSH.localServerDownload": "always",
        "remote.SSH.connectTimeout": 180}))
    where = ["--user-data-dir", base / "data", "--extensions-dir", base / "extensions"]
    if OS == "linux":
        where += ["--no-sandbox"]
        os.environ.setdefault("DISPLAY", ":99")
    vsix = extension(dict(out=str(result), line=line, seconds=seconds, kernel=kernel))
    for item in ("ms-vscode-remote.remote-ssh", vsix):
        run(program, *where, "--install-extension", item, "--force", timeout=300)
    installed = run(program, *where, "--list-extensions", "--show-versions").stdout.decode().split()
    say("extensions", *[i for i in installed if "remote-ssh@" in i or "vbox010" in i])
    start = CLOCK()
    shown = Process(program, *where, "--new-window", "--folder-uri", f"vscode-remote://ssh-remote+{host}{folder}")
    while not result.exists() and CLOCK() - start < seconds + 60:
        time.sleep(.5)
    seen = json.loads(result.read_text()) if result.exists() else dict(error="the editor wrote no result")
    if seen.get("error"):
        for log in sorted(base.glob("data/logs/**/*Remote - SSH*.log")):
            say(log.name, json.dumps([x for x in clean(log.read_bytes()[-6000:]).splitlines() if "oken" not in x][-40:]))
        say("editor output", json.dumps(clean(b"".join(shown.errors[-10:])).splitlines()))
    ok = (seen.get("remote") == "ssh-remote" and seen.get("folder", "").startswith(f"vscode-remote://ssh-remote+{host}/")
          and seen.get("edited") and seen.get("saved") and seen.get("before", "").strip() == "before"
          and seen.get("after", "").split("\n")[:2] == ["before", line] and not seen.get("error"))
    check("VS Code Remote SSH edit and read", ok, seconds=round(CLOCK() - start, 1), **seen)
    return line


# ─── Without a cluster ───

class Info(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(dict(api_version=3, cluster_id=CLUSTER, cluster_name="stub", daemon_version="1.3.0",
                               machine_id="1", scope="sandbox")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-NCA-API-Version", "3")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


CLUSTER = "00000000-0000-4000-8000-000000000010"


def authority(name):
    """A throwaway CA with a certificate for 127.0.0.1 that lives in the private directory."""
    d = PRIVATE / name
    d.mkdir(parents=True)
    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
    run(openssl(), "req", "-x509", *ec, "-days", "1", "-subj", "/CN=stub", "-keyout", d / "ca.key",
        "-out", d / "ca.crt", "-addext", "basicConstraints=critical,CA:TRUE")
    run(openssl(), "req", *ec, "-subj", "/CN=api", "-keyout", d / "api.key", "-out", d / "api.csr")
    (d / "ext").write_text("subjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:FALSE\n")
    run(openssl(), "x509", "-req", "-in", d / "api.csr", "-CA", d / "ca.crt", "-CAkey", d / "ca.key",
        "-CAcreateserial", "-days", "1", "-extfile", d / "ext", "-out", d / "api.crt")
    return d


def stub(d):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Info)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(d / "api.crt", d / "api.key")
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"127.0.0.1:{server.server_address[1]}"


def contexts():
    global ENDPOINT
    text = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
    real, other = authority("real"), authority("other")
    meta = dict(version=1, cluster_id=CLUSTER, token_id="stub", ca_certificate=(real / "ca.crt").read_text())
    key = f"nca_v1.{text(json.dumps(meta).encode())}.{text(os.urandom(32))}"
    ENDPOINT = stub(real)
    select_context("stub", key)
    base = Path(os.environ["LOCALAPPDATA"]) if WINDOWS else HOME / ".config"
    saved = base / "nca/contexts.json"
    mode = oct(saved.stat().st_mode & 0o777)
    check("context file", json.loads(saved.read_text())["current"] == "stub" and (WINDOWS or mode == "0o600"),
          place="LOCALAPPDATA" if WINDOWS else ".config", mode=mode)
    # The same key at an address whose certificate another authority signed.
    p = run(CLI, "context", "add", "impostor", "--endpoint", stub(other), "--api-key-stdin",
            data=key.encode(), expect=None)
    say("foreign certificate exit", p.returncode, json.dumps(clean(p.stderr).splitlines()[-2:]))
    bad = run(CLI, "--context", "impostor", "box", "list", expect=None)
    check("foreign certificate refused", bad.returncode != 0 and b"ertificate" in bad.stderr,
          exit=bad.returncode, error=clean(bad.stderr).strip()[-200:])
    saved.unlink()


def practice_host():
    """Something to open with Remote SSH: a container without internet on Linux, else this host."""
    key = SSH_DIR / "dry.key"
    run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "dry", "-f", key)
    public = (SSH_DIR / "dry.key.pub").read_text()
    where = dict(HostName="127.0.0.1", Port="22", User=os.environ.get("USERNAME") or os.environ.get("USER"))
    if OS == "linux":
        run("docker", "build", "-q", "-t", "dry-ssh", "-", data=(
            "FROM ubuntu:24.04\nRUN apt-get update -q && apt-get install -y -q openssh-server rsync python3 "
            "&& mkdir -p /run/sshd /root/.ssh /root/project && echo before > /root/project/note.txt\n"
            f"RUN echo '{public.strip()}' > /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys\n"
            'CMD ["/usr/sbin/sshd","-D","-e"]\n').encode())
        run("docker", "network", "create", "--internal", "dry")
        run("docker", "run", "-d", "--name", "dry", "--network", "dry", "dry-ssh")
        ip = run("docker", "inspect", "-f", "{{.NetworkSettings.Networks.dry.IPAddress}}", "dry").stdout
        where.update(HostName=ip.decode().strip(), User="root")
        folder = "/root/project"
    else:
        project = HOME / "project"
        project.mkdir()
        (project / "note.txt").write_text("before\n", newline="\n")
        folder = ("/" if WINDOWS else "") + project.as_posix()
        if WINDOWS:
            allowed = Path(r"C:\ProgramData\ssh\administrators_authorized_keys")
            run("powershell", "-NoProfile", "-Command", "Start-Service sshd")
            allowed.write_text(public)
            run("icacls", allowed, "/inheritance:r", "/grant", "SYSTEM:F", "/grant", "Administrators:F")
        else:
            d = PRIVATE / "sshd"
            d.mkdir(parents=True)
            run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", d / "host")
            (d / "authorized").write_text(public)
            (d / "conf").write_text(f"Port 2229\nListenAddress 127.0.0.1\nHostKey {d}/host\nAuthorizedKeysFile "
                                    f"{d}/authorized\nStrictModes no\nUsePAM no\nPidFile {d}/pid\n"
                                    "Subsystem sftp /usr/libexec/sftp-server\n")
            run("/usr/sbin/sshd", "-f", d / "conf")
            where["Port"] = "2229"
    with CONFIG.open("a", newline="\n") as f:
        f.write("Host dry\n" + "".join(f"  {k} {v}\n" for k, v in where.items())
                + "  IdentityFile ~/.ssh/dry.key\n  IdentitiesOnly yes\n  StrictHostKeyChecking no\n  LogLevel ERROR\n")
    return folder


def offline():
    versions()
    for words in (["--help"], ["box", "--help"], ["sandbox", "--help"], ["quota", "--help"],
                  ["token", "--help"], ["mcp", "--help"], ["context", "--help"]):
        run(CLI, *words)
    check("help", True)
    attempt("contexts", contexts)
    attempt("ssh-config", configure)
    folder = attempt("practice host", practice_host)
    if folder is None:
        return
    for name, args in [("ssh", ["ssh"])] + ([("MSYS2 ssh", [MSYS / "ssh.exe", "-F", msys(CONFIG)])] if WINDOWS else []):
        p = run(*args, "dry", "echo ok", expect=None)
        check(name + " to the practice host", p.stdout.strip() == b"ok", exit=p.returncode,
              error=clean(p.stderr)[-200:])
    if run("ssh", "dry", "echo ok", expect=None).returncode:
        return
    line = attempt("VS Code", editor, "dry", folder, False, OS, 300)
    if line:
        p = run("ssh", "dry", f"cat {folder}/note.txt" if not WINDOWS else "type project\\note.txt")
        check("change on the other side", p.stdout.decode().split() == ["before", *line.split()])


# ─── The credential ───

def make_key():
    PRIVATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    run(openssl(), "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-days", "1", "-subj", f"/CN={OS}",
        "-keyout", PRIVATE / "job.key", "-out", PRIVATE / "job.pem")
    shutil.copy(PRIVATE / "job.pem", OUT / f"{OS}.pem")
    say("public half", hashlib.sha256((OUT / f"{OS}.pem").read_bytes()).hexdigest())


def ask(path, body=None):
    """The cluster's side on port 80. It only ever sees a key's ID and this job's one-time word."""
    c = http.client.HTTPConnection(HOST, int(SIDE), timeout=20)
    try:
        c.request("GET" if body is None else "POST", f"/{path}", None if body is None else json.dumps(body))
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


def receive(expected):
    limit = CLOCK() + 1800
    while True:
        try:
            status, data = ask(OS + ".cms")
        except OSError:
            status = 0
        if status == 200:
            break
        if CLOCK() > limit:
            raise TimeoutError("no credential")
        time.sleep(3)
    sealed = PRIVATE / "sealed"
    sealed.write_bytes(data)
    opened = run(openssl(), "cms", "-decrypt", "-binary", "-inform", "DER", "-in", sealed,
                 "-inkey", PRIVATE / "job.key", "-recip", PRIVATE / "job.pem")
    given = json.loads(opened.stdout)
    (PRIVATE / "job.key").unlink()
    hide(given["key"])
    SECRETS.add(given["word"])
    if os.environ.get("GITHUB_ACTIONS"):
        print("::add-mask::" + given["word"], flush=True)
    meta = given["key"].split(".")[1]
    ca = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["ca_certificate"]
    der = ssl.PEM_cert_to_DER_cert(ca) if "BEGIN" in ca else base64.b64decode(ca)
    if hashlib.sha256(der).hexdigest() != expected:
        raise RuntimeError("the credential belongs to another cluster")
    say("credential received for the expected cluster")
    return given


def clock_offset():
    """Seconds to add to this host's clock to get the controller's, and how far that may be off."""
    best = None
    for _ in range(12):
        a, t = time.time(), CLOCK()
        remote = json.loads(ask("clock")[1])["now"]
        trip = CLOCK() - t
        if best is None or trip < best[1]:
            best = (remote - (a + trip / 2), trip)
    return best[0], best[1] / 2


# ─── The record ───

def issue(name, *extra):
    token = cli("--context", "owner", "token", "create", "--scope", "sandbox", "--label", LABEL, *extra)
    hide(token["value"])
    check("sandbox key " + name, token["scope"] == "sandbox")
    select_context(name, token["value"])
    return token


def quota():
    cli("--context", "owner", "quota", "set", LABEL, "--cpu", "3", "--memory", "5Gi", "--pods", "3")
    q = cli("--context", "owner", "quota", "get", LABEL)
    actual = [q[k] for k in ("cpu_milli", "memory_bytes", "pods")]
    check("quota", actual == [3000, 5 << 30, 3], limits=actual)


def mcp():
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list",
           "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}}
    tools = json.loads(run(CLI, "mcp", data=(json.dumps(msg) + "\n").encode()).stdout)["result"]["tools"]
    check("MCP tools/list", tools and all(t["name"] for t in tools), count=len(tools))


def create(name, *extra):
    start = CLOCK()
    made = run(CLI, "--json", "sandbox", "new", name, "--label", LABEL, "--no-internet", *extra, expect=None)
    check("sandbox new " + name, made.returncode == 0, exit=made.returncode,
          **({} if made.returncode == 0 else {"error": clean(made.stderr)[-300:]}))
    while True:
        p = run(CLI, "--json", "box", "get", name, expect=None)
        state = json.loads(p.stdout).get("state") if p.returncode == 0 else None
        if state in ("running", "failed", "asleep") or CLOCK() - start > 600:
            break
        time.sleep(1)
    check("ready " + name, state == "running", state=state, seconds=round(CLOCK() - start, 2))
    rows = cli("box", "list")["items"]
    names = [r["name"] for r in rows]
    check("box list with " + name, name in names and set(names) <= {BOX, SMALL}, names=names)
    return state == "running"


def shells(name):
    bundled = run(CLI, "box", "ssh", name, "echo ok", expect=None)
    plain = run("ssh", "-vvv", name + ".box", "echo ok", expect=None)
    for label, p in [("nca box ssh", bundled), ("ssh", plain)]:
        ok = check(f"{label} {name}", p.returncode == 0 and p.stdout.strip() == b"ok", exit=p.returncode)
        if not ok:
            say(json.dumps(clean(p.stderr).splitlines()[-12:]))
    return plain.stderr


def transfer(log):
    work = PRIVATE.parent
    source, back = work / "sample", work / "returned"
    source.write_bytes(bytes(range(256)) * 4096)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    # A drive letter would look like a host to scp, so the name is relative on every system.
    sent = run("scp", "-vvv", source.name, BOX + ".box:/tmp/sample", cwd=work)
    remote = run(CLI, "box", "run", BOX, "--", "sha256sum /tmp/sample").stdout.split()[0].decode()
    check("scp", remote == digest, size=source.stat().st_size, source=digest, guest=remote)
    if WINDOWS:
        rsync("-e", f"ssh -F {msys(CONFIG)}", BOX + ".box:/tmp/sample", msys(back))
    else:
        rsync(BOX + ".box:/tmp/sample", back)
    returned = hashlib.sha256(back.read_bytes()).hexdigest()
    check("rsync", digest == returned, size=back.stat().st_size, local=returned)
    # Read OpenSSH's diagnostics in memory only.
    logs = [log, sent.stderr]
    keys = [re.search(rb"sign_and_send_pubkey: signing using \S+ (SHA256:\S+)", s) for s in logs]
    hosts = [re.search(rb"Server host key: ssh-ed25519 (SHA256:\S+)", s) for s in logs]
    known = sum(b"is known and matches the ED25519 host key" in s for s in logs)
    check("distinct SSH session identities", all(keys) and keys[0][1] != keys[1][1], observed=sum(map(bool, keys)))
    check("verified same SSH host", all(hosts) and hosts[0][1] == hosts[1][1] and known == 2, matches=known)
    left = [p.name for p in (SSH_DIR / "nca").iterdir() if p.suffix in (".key", ".host")]
    check("no session key left behind", not left, left=left)


def edit():
    run(CLI, "box", "run", BOX, "--", "mkdir -p /root/project && echo before > /root/project/note.txt")
    line = editor(BOX + ".box", "/root/project", True)
    seen = run(CLI, "box", "run", BOX, "--", "cat /root/project/note.txt; uname -r; "
               "ls -d /root/.vscode-server; pgrep -fc '[.]vscode-server' || true").stdout.decode().splitlines()
    check("the sandbox holds the edit", seen[:2] == ["before", line] and seen[3] == "/root/.vscode-server",
          note=seen[:2], kernel=seen[2], server_processes=seen[4])


def listeners(port):
    table = run(*{"linux": ["ss", "-ltn"], "macos": ["netstat", "-an", "-p", "tcp"],
                  "windows": ["netstat", "-an", "-p", "tcp"]}[OS]).stdout.decode(errors="replace")
    mine = [m[1] for row in table.splitlines() if "LISTEN" in row
            for m in [re.search(rf"\s(\S+)[.:]{port}\s", row)] if m]
    guest = json.loads(run(CLI, "--context", "main", "box", "run", BOX, "--", LISTENERS).stdout)
    outside = {}
    for p in (443, 22, PORT):
        try:
            socket.create_connection((HOST, p), timeout=5).close()
            outside[p] = "open"
        except OSError:
            outside[p] = "closed"
    check("private listeners", mine == ["127.0.0.1"] and guest == [[True, PORT]]
          and outside == {443: "open", 22: "closed", PORT: "closed"}, forward=mine, guest=guest, public_address=outside)


def follow_again(token, command):
    key = ApiKey.parse(token["value"])
    host, port = ENDPOINT.split(":")
    c = http.client.HTTPSConnection(host, int(port), context=key.tls_context(), timeout=8)
    try:
        c.request("GET", f"/v3/sandboxes/{BOX}/commands/{command}/output?follow=true",
                  headers={"Authorization": "Bearer " + key.bearer(), "X-NCA-API-Version": "3"})
        return c.getresponse().status
    finally:
        c.close()


def control(kind, word):
    token = issue(kind, *(["--expires-in", "60s"] if kind == "expire" else []))
    if kind == "expire":
        # The last use of the administrator's key. The cluster's side revokes it now.
        status, _ = ask(f"{OS}/revoke-owner", {"word": word})
        p = run(CLI, "--context", "owner", "quota", "get", LABEL, expect=None)
        check("administrator key refused", status == 200 and p.returncode and b"credential" in p.stderr,
              revoke=status, exit=p.returncode, error=clean(p.stderr).strip()[-120:])
    offset, doubt = clock_offset()
    children = []

    def start(*args):
        children.append(Process(*args))
        return children[-1]

    try:
        keep = "echo ready; sleep 100"
        shell = start(CLI, "box", "ssh", BOX, keep)
        assert shell.line() == b"ready"
        output = start(CLI, "--json", "box", "run", BOX, "--", keep)
        frame = json.loads(output.line())
        assert frame["op"] == "chunk" and frame["data"]
        forward = start(CLI, "box", "forward", BOX, str(PORT), "--local", "0")
        ip, port = forward.line().decode().split()[0].split(":")
        assert ip == "127.0.0.1"
        target = (ip, int(port))
        sock = socket.create_connection(target, timeout=8)
        if kind == "revoke":
            attempt("private listeners", listeners, int(port))
        data = b"private bytes\n"
        if kind == "expire":
            time.sleep(max(0, token["expires_at"] / 1000 - (time.time() + offset) - 1.5))
        sock.sendall(data)
        echoed = b""
        while len(echoed) < len(data) and (more := sock.recv(64)):
            echoed += more
        live = shell.ended is None and output.ended is None and echoed == data
        check(kind + " live", live, echoed=len(echoed))
        if not live:
            return
        ended = {}

        def closing():
            sock.settimeout(30)
            try:
                gone = sock.recv(1) == b""
            except TimeoutError:
                return
            except OSError:
                gone = True
            if gone:
                ended["forward"] = CLOCK()

        threading.Thread(target=closing, daemon=True).start()
        # Count from before the request is sent, or from the earliest moment the key can expire.
        if kind == "revoke":
            zero = CLOCK()
            status, _ = ask(f"{OS}/revoke", {"word": word, "id": token["id"]})
            assert status == 200
        else:
            zero = CLOCK() + token["expires_at"] / 1000 - (time.time() + offset) - doubt
            assert zero > CLOCK()
        while CLOCK() - zero < 8 and not ("forward" in ended and shell.ended and output.ended):
            time.sleep(.005)
        seconds = {k: round(v - zero, 3) for k, v in [("ssh", shell.ended), ("output", output.ended),
                                                      ("forward", ended.get("forward"))] if v}
        codes = shell.p.poll(), output.p.poll()
        check(kind + " disconnect", len(seconds) == 3 and all(-2 * doubt <= t <= 5 for t in seconds.values())
              and all(code not in (0, None) for code in codes), seconds=seconds, ssh_exit=codes[0],
              output_exit=codes[1], clock_doubt=round(doubt, 3))
        again = run(CLI, "box", "ssh", BOX, "echo connected", expect=None)
        plain = run("ssh", BOX + ".box", "echo connected", expect=None)
        try:
            with socket.create_connection(target, timeout=8) as new:
                new.sendall(data)
                blocked = new.recv(1) == b""
        except TimeoutError:
            blocked = False
        except OSError:
            blocked = True
        status = follow_again(token, frame["id"])
        check(kind + " reconnect", again.returncode and plain.returncode and not again.stdout + plain.stdout
              and blocked and status in (401, 403), nca_ssh_exit=again.returncode, ssh_exit=plain.returncode,
              forward_blocked=blocked, output_http=status)
    finally:
        for child in children:
            child.stop()


def controls(word):
    server = Process(CLI, "--context", "main", "box", "run", BOX, "--", SERVER)
    try:
        assert server.line() == b"ready"
        for kind in ("revoke", "expire"):
            attempt(kind, control, kind, word)
            check(kind + " server still live", server.ended is None)
    finally:
        server.stop()


def minimal():
    if create(SMALL, "--image", ask("image")[1].decode().strip(), "--cpu", "1", "--memory", "1Gi", "--disk", "6Gi"):
        shells(SMALL)
        # -xdev stays on the image's own disk. The tools disk is another file system.
        found = run(CLI, "box", "run", SMALL, "--", "busybox | head -n 1; find / -xdev -name sshd -type f; echo end; "
                    "ls /.nca/bin/sshd")
        rows = found.stdout.decode().splitlines()
        check("image without sshd", rows[0].startswith("BusyBox") and rows[1] == "end", image=rows[0],
              sshd_on_its_disk=rows[1:rows.index("end")], tools_disk=rows[-1])
    run(CLI, "box", "remove", SMALL)


def full(expected):
    versions()
    if mode == "probe":
        given = receive(expected)
        select_context("owner", given["key"])
        say("cluster side told", ask(f"{OS}/revoke-owner", {"word": given["word"]})[0],
            ask(f"{OS}/done", {"word": given["word"]})[0])
        return
    given = receive(expected)
    word = given["word"]
    try:
        select_context("owner", given["key"])
        attempt("quota", quota)
        issue("main")
        attempt("mcp", mcp)
        attempt("ssh-config", configure)
        if attempt("create", create, BOX, "--cpu", "2", "--memory", "2Gi", "--disk", "8Gi"):
            code = run(CLI, "box", "run", BOX, "--", "exit 37", expect=None).returncode
            check("run exit 37", code == 37, exit=code)
            log = attempt("ssh", shells, BOX)
            attempt("transfer", transfer, log or b"")
            attempt("VS Code", edit)
            attempt("controls", controls, word)
            cli("context", "use", "main")
            run(CLI, "box", "remove", BOX)
        attempt("minimal", minimal)
    finally:
        say("cluster side told", ask(f"{OS}/done", {"word": word})[0])


if __name__ == "__main__":
    mode, args = sys.argv[1], sys.argv[2:]
    OUT = Path(args[0 if mode == "key" else 1]).resolve()
    OUT.mkdir(parents=True, exist_ok=True)
    if mode == "key":
        make_key()
        sys.exit()
    CLI = str(Path(args[0]).resolve())
    if mode in ("full", "probe"):
        HOST, API, SIDE = (args[2].split(":") + ["443", "80"])[:3]  # other ports only for a try on one host
        ENDPOINT = f"{HOST}:{API}"
        attempt(mode, full, args[3])
    else:
        attempt("offline", offline)
    say(OS, "incomplete cases", FAILED)
    sys.exit(bool(FAILED))
