"""VBOX-012. Run inside the two-machine fixture via run.sh."""
from contextlib import closing
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tarfile
import time
import traceback
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "VBOX-005"))
from check import worker
from fixture import HOME, Local, controller
from nabedra_container_apps import Cluster, ConflictError

SEED = {"/seed/one": "first\n", "/seed/two": "second\r\n"}
SOURCE = Path("source")
LARGE = "nested/deep/payload.bin"
EMPTY = "nested/empty"
LENGTH = 32 << 20
PREFIX = 65536
ERRORS = []


def digest(data):
    return sha256(data).hexdigest()


def guest(box, script):
    result = box.run("exec python3 - <<'PY'\n" + script + "\nPY")
    assert result.exit_code == 0
    return json.loads(result.stdout)


def text(box):
    rows = sorted((file.name, file.directory, file.size) for file in box.files("/seed"))
    print("seed listing", rows)
    assert rows == [("one", False, 6), ("two", False, 8)]
    for path, value in SEED.items():
        data = box.read(path, binary=True)
        print(path, len(data), digest(data))
        assert data == value.encode()
    path = "/seed/utf8"
    initial = "línea α\r\nchange me 🟠\n終\n"
    expected = "línea α\r\nupdated 🟢\n終\n".encode()
    box.write(path, initial)
    data = box.read(path, binary=True)
    print("UTF-8 write", len(data), digest(data))
    assert data == initial.encode()
    box.edit(path, old="change me 🟠", new="updated 🟢")
    edited = box.read(path, binary=True)
    print("one edit", len(edited), digest(edited))
    assert edited == expected
    denied = 200
    try:
        box.edit(path, old="missing substring", new="wrong")
    except ConflictError as exc:
        denied = exc.status
    after = box.read(path, binary=True)
    print("missing text", denied, "before", digest(edited), "after", digest(after))
    assert denied == 409 and after == expected


def fixture():
    (SOURCE / LARGE).parent.mkdir(parents=True)
    (SOURCE / EMPTY).touch()
    with (SOURCE / LARGE).open("wb") as file:
        for i in range(LENGTH // 4096):
            file.write(i.to_bytes(4, "little") + bytes(range(256)) * 15 + bytes(range(252)))
    assert (SOURCE / LARGE).stat().st_size == LENGTH
    reference = manifest(SOURCE)
    print("source", reference)
    return reference


def manifest(root):
    return {str(p.relative_to(root)): None if p.is_dir() else [p.stat().st_size, digest(p.read_bytes())]
            for p in sorted(root.rglob("*"))}


TREE = """
from pathlib import Path
from hashlib import sha256
import json
root = Path({!r})
print(json.dumps({{str(p.relative_to(root)): None if p.is_dir() else
                  [p.stat().st_size, sha256(p.read_bytes()).hexdigest()] for p in sorted(root.rglob('*'))}}))
"""


def uploaded(box, root, reference):
    remote = guest(box, TREE.format(root))
    print("uploaded", root, remote)
    assert remote == reference


def sdk(box, reference, folder):
    name = "sdk-folder" if folder else "sdk-files"
    root, target = "/" + name, Path(name)
    paths = [""] if folder else [EMPTY, LARGE]
    for path in paths:
        box.upload(SOURCE / path, str(Path(root) / path))
    uploaded(box, root, reference)
    for path in paths:
        box.download(str(Path(root) / path), target / path)
    result = manifest(target)
    print("downloaded", root, result)
    assert result == reference


def v3(method, path, folder, data=None, observe=None):
    query = urlencode({"path": path, "tar": str(folder).lower()})
    kind = "application/x-tar" if folder else "application/octet-stream"
    headers = {"X-NCA-API-Version": "3", "Content-Type": kind}
    with closing(Local("localhost", timeout=120)) as conn:
        conn.request(method, "/v3/sandboxes/files-test/files?" + query, data, headers)
        with conn.getresponse() as answer:
            print("v3", method, path, kind, answer.status)
            if method == "PUT":
                assert answer.status == 204 and not answer.read()
                return
            assert answer.status == 200 and answer.headers.get_content_type() == kind
            if observe:
                return observe(answer)
            return answer.read()


def packed(source):
    """A tar of the whole folder except .git, without any ignore rule."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as archive:
        for path in sorted(source.rglob("*")):
            if path.relative_to(source).parts[0] != ".git":
                archive.add(path, arcname=str(path.relative_to(source)), recursive=False)
    return buf.getvalue()


def v3_folder(box, reference):
    root = "/v3-folder"
    v3("PUT", root, True, packed(SOURCE))
    uploaded(box, root, reference)
    data = v3("GET", root, True)
    result = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for item in archive:
            assert item.name not in result and (item.isdir() or item.isreg())
            result[item.name] = None if item.isdir() else [item.size, digest(archive.extractfile(item).read())]
    print("downloaded", root, result)
    assert result == reference


def v3_files(box, reference):
    root = "/v3-files"
    path = root + "/" + LARGE
    source = (SOURCE / LARGE).read_bytes()
    first = digest(source[:PREFIX])
    progress = {}

    def send():
        # Do not let the HTTP client send the tail until we inspect the guest.
        yield source[:1 << 20]
        size, prefix = guest(box, f"""
from pathlib import Path
from hashlib import sha256
import time, json
p = Path({path!r})
end = time.monotonic() + 8
while time.monotonic() < end and (not p.exists() or p.stat().st_size < {PREFIX}):
    time.sleep(.025)
print(json.dumps([p.stat().st_size, sha256(p.read_bytes()[:{PREFIX}]).hexdigest()] if p.exists() else [0, None]))
""")
        print("paused PUT sent", 1 << 20, "guest size", size, "prefix", prefix)
        progress["upload"] = PREFIX <= size <= 1 << 20 and prefix == first
        for offset in range(1 << 20, LENGTH, PREFIX):
            time.sleep(.002)
            yield source[offset:offset + PREFIX]

    def receive(answer):
        # Hold back reads and sample the guest's open file position after
        # flushing real bytes to the receiving disk. Queued bytes alone
        # cannot establish that the producer still has work left.
        target = Path("v3-files") / LARGE
        with target.open("wb") as file:
            file.write(answer.read(PREFIX))
            file.flush()
            prefix = digest(target.read_bytes())
            offsets = guest(box, f"""
from pathlib import Path
import json
offsets = []
for fd in Path('/proc').glob('[0-9]*/fd/*'):
    try:
        if str(fd.readlink()) == {path!r}:
            info = fd.parents[1] / 'fdinfo' / fd.name
            offsets.append(int(info.read_text().split('pos:')[1].split()[0]))
    except OSError:
        pass
print(json.dumps(offsets))
""")
            print("paused GET written", target.stat().st_size, "prefix", prefix,
                  "guest source offsets", offsets, "total", LENGTH)
            progress["download"] = prefix == first and len(offsets) == 1 and PREFIX <= offsets[0] < LENGTH
            while chunk := answer.read(PREFIX):
                time.sleep(.002)
                file.write(chunk)

    v3("PUT", root + "/" + EMPTY, False, b"")
    v3("PUT", path, False, send())
    uploaded(box, root, reference)
    (Path("v3-files") / LARGE).parent.mkdir(parents=True)
    (Path("v3-files") / EMPTY).write_bytes(v3("GET", root + "/" + EMPTY, False))
    v3("GET", path, False, observe=receive)
    result = manifest(Path("v3-files"))
    print("downloaded", root, result, "streaming", progress)
    assert result == reference and progress == {"upload": True, "download": True}


TRACKED = ["keep.dat", "docs/keep.dat", "build/pinned.txt"]
IGNORED = ["skip.dat", "k*.dat", "docs/skip.dat", "build/out.bin"]


def project(env):
    """A Git folder where tracked and ignored files match the same rules, at the top and nested."""
    source = Path("project")
    for name in TRACKED + IGNORED + ["plain.txt"]:
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text("contents of " + name + "\n")
    (source / ".gitignore").write_text("*.dat\nbuild/\n")

    def git(*args):
        return sp.run(["git", "--literal-pathspecs", *args], cwd=source, env=env, capture_output=True,
                      text=True, check=True).stdout.splitlines()

    git("init", "-q")
    git("add", "-f", *TRACKED)
    assert git("ls-files") == sorted(TRACKED)
    assert git("ls-files", "--others", "--ignored", "--exclude-standard") == sorted(IGNORED)
    print("git", git("--version")[0], "tracked", TRACKED, "ignored", IGNORED)
    return source


def cli(box):
    env = dict(os.environ, HOME=str(Path.cwd()), NCA_SOCKET=str(HOME / "nca.sock"))
    source = project(env)
    wanted = manifest(source)
    for path in list(wanted):
        if path in IGNORED or path.split("/")[0] == ".git":
            del wanted[path]
    result = sp.run(["./nca", "--context", "local", "box", "cp", "project", box.name + ":/copy"],
                    capture_output=True, env=env, timeout=60, text=True)
    print("nca box cp exit", result.returncode)
    for name in ("stdout", "stderr"):
        # The message can name the private work directory. Keep the rest.
        print("nca box cp", name, repr(getattr(result, name).replace(str(Path.cwd()), "WORK")))
    assert result.returncode == 0
    copied = guest(box, TREE.format("/copy"))
    print("copied", copied)
    print("tracked present", all(p in copied for p in TRACKED), "ignored present", [p for p in IGNORED if p in copied])
    assert copied == wanted
    # Control. The v3 route has no ignore rules, so the same comparison has to notice the ignored files.
    v3("PUT", "/whole", True, packed(source))
    whole = guest(box, TREE.format("/whole"))
    print("control, without the ignore rules", sorted(set(whole) & set(IGNORED)), "same", whole == wanted)
    assert sorted(set(whole) & set(IGNORED)) == sorted(IGNORED) and whole != wanted


def report(label, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    print(label, type(exc).__name__, getattr(exc, "status", None),
          [(Path(f.filename).name, f.lineno) for f in frames[-6:]])
    ERRORS.append(label)


def main():
    only = sys.argv[1:] == ["cli"]
    # Only the paused transfers depend on time.
    while not only and os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0], "running CLI SHA-256", digest(Path("nca").read_bytes()))
    reference = None if only else fixture()
    seed = {} if only else {"files": SEED}
    with controller() as key, Cluster("10.90.23.1:7400", api_key=key, timeout="120s") as admin, worker():
        with admin.sandboxes.create("files-test", cpu=1, memory="1Gi", disk="2Gi", **seed) as box:
            print("controller 0000000000000001 sandbox machine", box.machine)
            assert box.machine == "0000000000000002"
            for check, args in [(cli, ())] if only else [(text, ()), (sdk, (reference, True)), (sdk, (reference, False)),
                                (v3_folder, (reference,)), (v3_files, (reference,)), (cli, ())]:
                label = check.__name__ + (("-folder" if args[-1] else "-files") if check is sdk else "")
                print("case", label)
                try:
                    check(box, *args)
                except Exception as exc:
                    report(label, exc)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        report("fixture", exc)
    if ERRORS:
        print("failed", ERRORS)
        sys.exit(1)
    print("VBOX-012", "CLI copy" if sys.argv[1:] else "every case", "passed")
