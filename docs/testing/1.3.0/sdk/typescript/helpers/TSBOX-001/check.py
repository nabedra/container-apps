"""TSBOX-001. One paired observation per case, including three live denials."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from http.cookies import SimpleCookie
import hashlib
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import time
import traceback
from urllib.parse import urlsplit, parse_qs
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
PROJECT = Path(sys.argv[1])
sys.path[:0] = [str(PROJECT), str(HERE.parents[3]/"daemon/helpers/VBOX-019"),
                str(HERE.parents[6]/"sdk/python/src")]
import fixture
import check as edge
from nabedra_container_apps import Cluster, App, ForbiddenError, NotFoundError, ValidationError

ENDPOINT = "10.90.23.1:7400"
LABELS = {"team": "ml"}
OTHER = {"team": "other"}
BLOB = bytes(range(256))
PNG = b"\x89PNG\r\n\x1a\n"
FAILED = []
SITE = """<title>shop</title><body style="height:4000px">
<input style="position:fixed;inset:0;width:98vw;height:80vh">
<script>window.clicks=0;window.enters=0;window.wheels=0;
addEventListener('click',()=>clicks++);
addEventListener('keydown',e=>{if(e.key=='Enter')enters++});
addEventListener('wheel',()=>wheels++);</script>"""


def attempt(name, call, *args):
    print("begin", name)
    try:
        result = call(*args)
        print("matched", name)
        return result
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print("unmatched", name, type(exc).__name__, getattr(exc, "status", None),
              [(Path(f.filename).name, f.lineno) for f in frames[-4:]])
        FAILED.append(name)


class RemoteError(Exception):
    def __init__(self, details):
        self.kind, self.status, self.code, self.message = details


@contextmanager
def typescript(key):
    env = dict(os.environ, NCA_ENDPOINT=ENDPOINT, NCA_API_KEY=key)
    proc = sp.Popen(["node", PROJECT/"client.mjs"], env=env, stdin=sp.PIPE, stdout=sp.PIPE,
                    stderr=sp.DEVNULL, text=True)

    def call(op, *args):
        print(json.dumps([op, *args]), file=proc.stdin, flush=True)
        answer = json.loads(proc.stdout.readline())
        if "error" in answer:
            exc = RemoteError(answer["error"])
            print("TypeScript", op, exc.kind, exc.status, exc.code)
            raise exc
        return answer["ok"]
    try:
        yield call
    finally:
        proc.stdin.close()
        proc.wait(timeout=15)


def client(key):
    return Cluster(ENDPOINT, api_key=key, timeout="120s")


def pending(py, ts, labels):
    opts = {"labels":labels}
    p = py.sandboxes.create("py", **opts)
    t = ts("pending","ts",opts)
    print("pending",p.state,p.reason,t)
    assert t == [p.state,p.reason] and p.state == "pending"
    if labels:
        assert "team=other" in p.reason and "quota" in p.reason and "sandbox needs" in p.reason
    else:
        assert "no machine" in p.reason and "aws.Machines" in p.reason


def clear(py,ts):
    py.sandboxes.remove("py")
    ts("removeName","ts")
    assert not py.sandboxes.list() and not ts("list",{})


def unavailable():
    token = fixture.api("tokens", {"scope":"admin"})
    fixture.api("tokens/"+token["id"]+":confirm",{})
    with client(token["value"]) as py, typescript(token["value"]) as ts:
        attempt("no eligible machine",pending,py,ts,{})
        clear(py,ts)


def warmup(py):
    # The API has its own 60 second budget. Read the one preparation
    # guest until it is ready, without submitting another creation.
    try:
        py.sandboxes.create("prepare",cpu=1,memory="1Gi",disk="8Gi")
    except Exception as exc:
        print("preparation request",type(exc).__name__,getattr(exc,"status",None))
    edge.until(lambda: fixture.api("sandboxes/prepare",polling=True).get("state")
               in ("running","failed"),600)
    assert fixture.api("sandboxes/prepare")["state"] == "running"
    py.sandboxes.remove("prepare")
    print("prepared default image")


def meta(p,t,*,generated=False):
    for obj in [p,t]:
        def get(k):
            if obj is p:
                return getattr(p,k)
            field,*tail = k.split("_")
            return t[field+"".join(x.title() for x in tail)]
        wire = fixture.api("sandboxes/"+get("name"))
        for k in ("name","id","state","reason","machine","cpu","memory","disk","labels"):
            assert get(k) == wire[k]
        for k in ("created_at","used_at","restarted_at","copied_at"):
            stamp = get(k)
            if isinstance(stamp,str):
                stamp = datetime.fromisoformat(stamp)
            assert (None if stamp is None else round(stamp.timestamp()*1000)) == wire[k]
        assert wire["used_at"] >= wire["created_at"]
    fields = [p.state,p.machine,p.cpu,p.memory,p.disk,p.labels,p.sleep_after,p.remove_after]
    assert fields == [t[k] for k in ("state","machine","cpu","memory","disk","labels","sleepAfter","removeAfter")]
    assert p.id != t["id"] and (p.name != t["name"] if generated else (p.name,t["name"]) == ("py","ts"))
    print("metadata",fields,"dates checked against v3",p.restarted_at is not None,p.copied_at is not None)
    return fields


def defaults(py,ts):
    # The signing fixture repoints this tag to BusyBox.
    image = Path("repository").read_text().strip() + ":default"
    p = py.sandboxes.create(image=image)
    t = ts("create",{"image":image})
    try:
        assert meta(p,t,generated=True) == ["running","0000000000000001",2,4<<30,20<<30,{},"10m","1d"]
        assert run(p,ts,"/bin/busybox true && test ! -f /app/package.json").exit_code == 0
    finally:
        p.remove()
        ts("remove")


def snippet(py,ts):
    p = py.sandboxes.create("fix-123")
    r = p.run("npm test",cwd="/app")
    py.sandboxes.remove("fix-123")
    t,code,output = ts("snippet")
    ts("removeName","fix-123")
    print("snippet",r.exit_code,code,"sample marker","sample-ok" in output)
    assert (p.name,p.state,p.sleep_after,p.remove_after) == (t["name"],t["state"],t["sleepAfter"],t["removeAfter"])
    assert p.state == "running" and p.remove_after is None and p.sleep_after == "10m"
    assert code == r.exit_code == 0 and output == r.output and "sample-ok" in output


def result(p,t):
    assert p.id and t["id"]
    for a,b in [(p.exit_code,"exitCode"),(p.timed_out,"timedOut"),(p.next,"next"),(p.truncated,"truncated"),
                (p.stdout,"stdout"),(p.stderr,"stderr"),(p.output,"output"),(p.value,"value"),(p.error,"error")]:
        assert a == t[b], b
    assert list(p.images) == [bytes(image["data"]) for image in t["images"]]
    return p


def run(p,ts,cmd):
    return result(p.run(cmd),ts("run",cmd,{}))


def command(p,ts):
    cmd = "printf '%s\\n' \"$MODE\"; sleep .3; echo second >&2; sleep .3; echo third; exit 9"
    r = result(p.run(cmd,cwd="/case",timeout="2m"),ts("run",cmd,{"cwd":"/case","timeout":"2m"}))
    print("command",r.exit_code,repr(r.stdout),repr(r.stderr),repr(r.output))
    assert r.exit_code == 9 and not r.timed_out and not r.truncated
    assert r.stdout == "first\nthird\n" and r.stderr == "second\n" and r.output == "first\nsecond\nthird\n"


def stream(p,ts):
    cmd = "echo start; sleep .4; echo done >&2"
    lines = p.run(cmd,stream=True)
    rows = [[x.id == lines.id,x.stream,x.offset,x.next,x.data.hex(),x.text,isinstance(x.at,datetime)] for x in lines]
    t = ts("stream",cmd)
    print("stream",rows,lines.exit_code)
    assert [rows,lines.exit_code,lines.timed_out,lines.truncated,lines.next] == t
    assert lines.exit_code == 0 and [x[5] for x in rows] == ["start\n","done\n"]


def wait_logs(job,text,**options):
    end = time.monotonic()+30
    while time.monotonic()<end:
        logs = job.logs(**options)
        if text in logs:
            return logs
        time.sleep(.15)
    raise TimeoutError()


def resume(p,ts,key):
    cmd = 'echo ready; while read -r line; do echo ack-$line; done'
    job = p.start(cmd)
    assert wait_logs(job,"ready",tail=50) == ts("start",cmd) == "ready\n"
    with client(key) as fresh:
        box = fresh.sandboxes.get("py")
        row = next(r for r in box.commands.list() if r.id == job.id)
        attached = box.commands.get(job.id)
        attached.write("hello\n")
        ack = wait_logs(attached,"ack-hello",from_offset=6)
        attached.stop()
        r = attached.wait(from_offset=6)
        observed = [box.id == p.id,row.background,row.exit_code,row.next,isinstance(row.at,datetime),
                    ack,r.output,r.exit_code,r.timed_out,attached.output]
    t = ts("resume")
    print("reconnected",observed,t)
    assert observed == t == [True,True,None,6,True,"ack-hello\n","ack-hello\n",r.exit_code,False,"ready\nack-hello\n"]
    assert r.exit_code not in (0,None)


def shell(p,ts):
    a = "cd /case && item=cart && greet() { echo found; }"
    b = 'pwd; echo "$item"; greet'
    session = p.shell()
    first,second = session.run(a),session.run(b)
    x,y = ts("shell",a,b)
    assert result(first,x).exit_code == result(second,y).exit_code == 0
    print("shell",repr(second.output))
    assert second.output == "/case\ncart\nfound\n"


def python(p,ts):
    def execute(code):
        return result(p.python(code),ts("python",code))
    assert execute("import matplotlib.pyplot as plt; data = [12,30]").exit_code == 0
    r = execute("plt.plot(data); sum(data)")
    print("python",r.value,"image bytes",[len(i) for i in r.images])
    assert r.value == 42 and not r.error and len(r.images) == 1 and r.images[0].startswith(PNG)
    e = execute("1/0")
    assert "ZeroDivisionError" in e.error and "Traceback" in e.error


def files(p,ts):
    p.write("/case/raw",BLOB)
    ts("write",BLOB.hex())
    assert p.read("/case/raw",binary=True) == bytes.fromhex(ts("read")) == BLOB
    p.edit("/case/text",old="one",new="two")
    assert p.read("/case/text") == ts("edit") == "two"
    Path("upload").mkdir()
    Path("upload/proof").write_bytes(BLOB)
    p.upload("upload","/case/copy")
    ts("upload")
    rows = [asdict(f) for f in p.files("/case/copy")]
    print("binary bytes",len(BLOB),"entries",rows)
    assert rows == ts("files") == [{"name":"proof","directory":False,"size":256}]
    p.download("/case/copy","out-py")
    ts("download")
    assert Path("out-py/proof").read_bytes() == Path("out-ts/proof").read_bytes() == BLOB


def service(p,ts):
    cmd = "cd /case && exec python3 -u -m http.server 3000"
    job = p.start(cmd)
    assert wait_logs(job,"Serving HTTP") == ts("service",cmd)


def tunnel(p,ts):
    with p.forward(3000) as f:
        for host,port in [(f.host,f.port),ts("forward")]:
            assert host == "127.0.0.1"
            with urlopen(f"http://{host}:{port}/",timeout=15) as res:
                assert res.status == 200 and res.read().decode() == SITE
    assert f.closed and ts("disconnect")


def desktop(p,ts):
    def cdp(url,action):
        return json.loads(sp.check_output(["node",HERE/"desktop.mjs",url,action],timeout=30,stderr=sp.DEVNULL))
    with p.browser() as b:
        addr = ts("browser")
        try:
            assert cdp(b.cdp_url,"open") == cdp(addr,"open") == "shop"
            a = p.screen.screenshot()
            p.screen.click(640,380)
            p.screen.type("running shoes")
            p.screen.key("Enter")
            p.screen.scroll(640,380,down=3)
            t = bytes(ts("screen")["data"])
            x,y = cdp(b.cdp_url,"events"),cdp(addr,"events")
            print("screen bytes",len(a),len(t),"click enter wheel typed",x,y)
            assert a.startswith(PNG) and a[:24] == t[:24]
            assert x == y and x[:2] == [1,1] and x[2] >= 1 and x[3] == "running shoes"
        finally:
            ts("detach")


def no_domain(p,ts):
    try:
        p.url(3000)
    except ValidationError as e:
        error = e
    else:
        raise AssertionError()
    try:
        ts("url",3000,False)
    except RemoteError as e:
        assert (e.kind,e.status,e.code) == (type(error).__name__,error.status,error.code)
        assert e.status == 400
        for message,name in [(e.message,"ts"),(error.message,"py")]:
            assert "Sandboxes(domain=" in message and f"forward {name} 3000" in message
        assert e.message.replace("forward ts ","forward py ") == error.message
        return
    raise AssertionError()


def urls(p,ts,ca):
    fixture.api("deploy",{"resources":[{"kind":"sandboxes","spec":{"domain":edge.zone.DOMAIN}}]})
    edge.until(lambda: len(ca.certs) == 2 or ca.failed,150)
    assert not ca.failed
    cert = ca.certs[-1]
    edge.wait_cert("py-3000.links.test",cert)
    for public in (False,True):
        links = [p.url(3000,public=public),ts("url",3000,public)]
        for link,name in zip(links,["py","ts"]):
            url = urlsplit(link)
            host = name+"-3000.links.test"
            assert (url.scheme,url.netloc,url.path,url.fragment) == ("https",host,"/","")
            if public:
                assert not url.query
                status,_,body = edge.request(host,cert)
            else:
                assert list(parse_qs(url.query)) == ["nca"]
                status,headers,_ = edge.request(host,cert,path="/?"+url.query)
                assert status == 303 and headers["Location"] == "/"
                cookie, = SimpleCookie(headers["Set-Cookie"]).values()
                status,_,body = edge.request(host,cert,cookie=cookie.key+"="+cookie.value)
            print("link public",public,"HTTP",status,"marker",body == SITE.encode())
            assert status == 200 and body == SITE.encode()


def fork(p,ts):
    cmd = ("test -s /case/raw && curl --max-time 10 -fs http://localhost:3000/ | grep -q '<title>shop' "
           "&& echo child >/case/child && cat /case/child")
    with p.fork() as child:
        state,unique,r = child.state,child.id != p.id,child.run(cmd)
    a,b,c = ts("fork",cmd)
    print("live fork",state,b,r.exit_code,c["exitCode"])
    assert unique and a and state == b == "running" and result(r,c).output == "child\n"
    assert run(p,ts,"test ! -e /case/child").exit_code == 0


def save(py,p,ts):
    x = p.save("saved-py")
    y = ts("save","saved-ts")
    print("saved bytes",x.size,y["size"],"labels",x.labels,"stored",x.stored)
    assert x.name == "saved-py" and y["name"] == "saved-ts" and x.id != y["id"]
    assert x.labels == y["labels"] == LABELS and not x.stored and not y["stored"]
    assert x.size == y["size"] and x.size > 0
    assert py.sandboxes.snapshots.list(labels=OTHER) == ts("snapshots",OTHER) == []
    a = sorted(py.sandboxes.snapshots.list(labels=LABELS),key=lambda obj: obj.name)
    b = sorted(ts("snapshots",LABELS),key=lambda obj: obj["name"])
    assert len(a) == len(b) == 2 and a[0] == x and b[1] == y
    for v,w in zip(a,b):
        assert [v.id,v.name,v.size,v.stored,v.labels,v.created_at] == [
            w["id"],w["name"],w["size"],w["stored"],w["labels"],datetime.fromisoformat(w["createdAt"])]


def restore(py,p,ts):
    cmd = "test -s /case/raw && ! curl --max-time 4 -fs http://localhost:3000 && sha256sum /case/raw"
    with py.sandboxes.create(snapshot="saved-py") as child:
        state,unique,r = child.state,child.id != p.id,child.run(cmd)
    a,b,c = ts("restore",cmd)
    print("restored",state,b,r.exit_code,c["exitCode"])
    assert unique and a and state == b == "running" and result(r,c).exit_code == 0
    assert r.stdout.split()[0] == hashlib.sha256(BLOB).hexdigest()


def deny(call,ts,op,*args):
    try:
        call()
    except (ForbiddenError,NotFoundError) as e:
        detail = (type(e).__name__,e.status,e.code)
    else:
        detail = None
    try:
        ts(op,*args)
    except RemoteError as e:
        print(op,"Python",detail,"TypeScript",e.kind,e.status,e.code)
        assert e.status in (403,404) and detail == (e.kind,e.status,e.code)
        return
    raise AssertionError()


def effects(py,p,ts):
    assert run(p,ts,"test ! -e /case/forbidden").exit_code == 0
    assert sorted(b.name for b in py.sandboxes.list()) == ts("list",{}) == ["py","ts"]


def forget(py,ts):
    py.sandboxes.snapshots.remove("saved-py")
    ts("forget")
    assert py.sandboxes.snapshots.list() == ts("snapshots",{}) == []


def resize(p,ts):
    opts = dict(cpu=3,memory="5Gi",disk="21Gi")
    fields = meta(p.resize(**opts),ts("resize",opts))
    assert fields[0] == "running" and fields[2:5] == [3,5<<30,21<<30]
    assert run(p,ts,"test -s /case/raw").exit_code == 0


def sleep(p,ts):
    p.sleep()
    observed = [p.state,p.refresh().state]
    print("sleep",observed)
    assert observed == ts("sleep") == ["asleep","asleep"]


def remove(py,p,ts):
    p.remove()
    ts("remove")
    assert not py.sandboxes.list() and not ts("list",{})


def prepared(py,ts,p,t):
    fields = meta(p,t)
    assert fields == ["running","0000000000000001",2,4<<30,20<<30,LABELS,"1h","30d"]
    for labels,expected in [(LABELS,["py","ts"]),(OTHER,[])]:
        assert sorted(b.name for b in py.sandboxes.list(labels=labels)) == ts("list",labels) == expected
    assert run(p,ts,"cat /case/nonce").exit_code == 0
    assert len(p.read("/case/nonce").strip()) == 36


def main():
    fixture.before_ready = unavailable
    with edge.servers() as ca, fixture.controller() as key, client(key) as py, typescript(key) as ts:
        assert ts("surface") == ["sandboxes"]
        warmup(py)
        attempt("plan snippet and named defaults",snippet,py,ts)
        attempt("generated defaults",defaults,py,ts)
        py.quotas.set(OTHER,cpu=1)
        attempt("quota",pending,py,ts,OTHER)
        token = py.tokens.create(scope="sandbox",labels=OTHER)
        with client(token.value) as other:
            # Keep genuine old handles. Both SDKs must send a real command
            # even if the current owner is hidden from the other team's GET.
            stale = other.sandboxes.get("py")
            assert ts("remember",token.value,"ts")
            clear(py,ts)
            py.quotas.remove(OTHER)
            py.deploy(App("db",image="busybox:latest"))
            opts = dict(labels=LABELS,cpu=2,memory="4Gi",disk="20Gi",
                        setup="mkdir -p /case && cat /proc/sys/kernel/random/uuid >/case/nonce",
                        env={"MODE":"first","MPLBACKEND":"Agg","OPENBLAS_NUM_THREADS":"1"},
                        files={"/case/text":"one","/case/index.html":SITE},internet=["example.com"])
            print("begin setup")
            p = py.sandboxes.create("py",**opts,connects_to=["db"],sleep_after="1h",remove_after="30d")
            t = ts("create",dict(opts,name="ts",connectsTo=["db"],sleepAfter="1h",removeAfter="30d"))
            attempt("setup reuse, metadata, lists",prepared,py,ts,p,t)
            attempt("command",command,p,ts)
            attempt("stream",stream,p,ts)
            attempt("start resume write stop wait",resume,p,ts,key)
            for fn in (shell,python,files,service,tunnel,no_domain,desktop,fork):
                attempt(fn.__name__,fn,p,ts)
            attempt("links",urls,p,ts,ca)
            attempt("save and snapshot lists",save,py,p,ts)
            cmd = "touch /case/forbidden"
            attempt("other get",deny,lambda: other.sandboxes.get("py"),ts,"denyGet")
            attempt("other run",deny,lambda: stale.run(cmd),ts,"denyRun",cmd)
            attempt("other snapshot",deny,lambda: other.sandboxes.create(
                "stolen-py",snapshot="saved-py"),ts,"denySnapshot")
            attempt("no unauthorized writes",effects,py,p,ts)
        py.tokens.revoke(token.id)
        attempt("restore",restore,py,p,ts)
        attempt("snapshot removal",forget,py,ts)
        attempt("resize",resize,p,ts)
        attempt("sleep",sleep,p,ts)
        attempt("remove",remove,py,p,ts)


if __name__ == "__main__":
    attempt("fixture",main)
    print("unmatched observations",FAILED)
    sys.exit(bool(FAILED))
