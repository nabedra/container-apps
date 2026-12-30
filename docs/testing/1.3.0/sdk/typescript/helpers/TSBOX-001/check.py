"""TSBOX-001. One paired observation per case, including three live denials. `check.py PROJECT boot` is the dry run."""
from contextlib import closing, contextmanager
from dataclasses import asdict, fields
from datetime import datetime
from http.cookies import SimpleCookie
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess as sp
import sys
import time
import traceback
from urllib.parse import urlsplit, parse_qs
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
PROJECT = Path(sys.argv[1])
DAEMON = HERE.parents[3]/"daemon/helpers"
sys.path[:0] = [str(PROJECT), str(DAEMON/"VBOX-019"), str(DAEMON/"shared-ec2"), str(HERE.parents[6]/"sdk/python/src")]
import fixture
import check as edge
from sanitize import clean
from nabedra_container_apps import Cluster, App

ENDPOINT = "10.90.23.1:7400"
LABELS = {"team": "ml"}
OTHER = {"team": "other"}
BLOB = bytes(range(256))
PNG = b"\x89PNG\r\n\x1a\n"
SITE = """<title>shop</title><body style="height:4000px">
<input style="position:fixed;inset:0;width:98vw;height:80vh">
<script>window.clicks=0;window.enters=0;window.wheels=0;
addEventListener('click',()=>clicks++);
addEventListener('keydown',e=>{if(e.key=='Enter')enters++});
addEventListener('wheel',()=>wheels++);</script>"""
ENV = {"MODE":"first","MPLBACKEND":"Agg","OPENBLAS_NUM_THREADS":"1"}
FIRST_CELL = "import matplotlib.pyplot as plt; data = [12,30]"
TIMES = ("created_at","used_at","restarted_at","copied_at")
ADMIN = re.compile("apps?|jobs?|machines?|deploy")
WRONG = []  # the name of every value that differed or was not the expected one
COMPARED = []


def show(value):
    if isinstance(value,bytes):
        return f"{len(value)} bytes {hashlib.sha256(value).hexdigest()[:12]}"
    if isinstance(value,list) and any(isinstance(x,bytes) for x in value):
        return [show(x) for x in value]
    return clean(repr(value))[:600]


def alike(a,b):
    # As JSON, so that 1, 1.0 and True stay three different values.
    return len({json.dumps(x,sort_keys=True,default=bytes.hex) for x in (a,b)}) == 1


def expect(name,value,want=True):
    if not alike(value,want):
        print("UNEXPECTED",name,"|",show(value),"| wanted",show(want))
        WRONG.append(name)


def same(name,p,t,*want):
    """Compare what both SDKs gave. A difference is named with both values, and the case goes on."""
    COMPARED.append(name)
    if not alike(p,t):
        print("DIFFERS",name,"| Python",show(p),"| TypeScript",show(t))
        WRONG.append(name)
    for value in want:
        expect(name,p,value)
    return p


def attempt(name, call, *args):
    print("begin", name)
    mark = len(WRONG)
    result = None
    try:
        result = call(*args)
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print("stopped", name, type(exc).__name__, getattr(exc, "status", None), clean(str(exc))[:300],
              [(Path(f.filename).name, f.lineno) for f in frames[-4:]])
        WRONG.append(name+" stopped")
    print("unmatched" if WRONG[mark:] else "matched", name)
    return result


class RemoteError(Exception):
    def __init__(self, details):
        self.kind, self.status, self.code, self.message, self.path = details
        super().__init__(self.message)


def failure(exc):
    # The two sides use the names py and ts for the same thing.
    text = re.sub(r"\bts\b","py",getattr(exc,"message",str(exc)))
    return [getattr(exc,"kind",type(exc).__name__)]+[getattr(exc,k,None) for k in ("status","code")]+[
        text,getattr(exc,"path",None)]


def both(call,ts,op,*args):
    """Always run both sides, so that a failure of one leaves the guests alike. Give [value, failure] of each."""
    rows = []
    for do in (call,lambda: ts(op,*args)):
        try:
            rows.append((do(),None))
        except Exception as exc:
            rows.append((None,failure(exc)))
    return rows


@contextmanager
def typescript(key):
    env = dict(os.environ, NCA_ENDPOINT=ENDPOINT, NCA_API_KEY=key)
    with open("node.log","a") as log:
        proc = sp.Popen(["node", PROJECT/"client.mjs"], env=env, stdin=sp.PIPE, stdout=sp.PIPE,
                        stderr=log, text=True)

    def call(op, *args):
        print(json.dumps([op, *args]), file=proc.stdin, flush=True)
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("Node ended during "+op+": "+Path("node.log").read_text()[-600:])
        answer = json.loads(line)
        if "error" in answer:
            raise RemoteError(answer["error"])
        return answer["ok"]
    try:
        yield call
    finally:
        proc.stdin.close()
        proc.wait(timeout=15)


def client(key):
    return Cluster(ENDPOINT, api_key=key, timeout="120s")


def snake(name):
    return re.sub("[A-Z]",lambda m: "_"+m[0].lower(),name)


def public(obj):
    return sorted(x for x in dir(obj) if not x.startswith("_"))


def pending(name, py, ts, labels):
    opts = {"labels":labels}
    p = py.sandboxes.create("py", **opts)
    state,reason = ts("pending","ts",opts)
    print("pending",p.state,p.reason,[state,reason])
    same(name+".state",p.state,state,"pending")
    same(name+".reason",p.reason,reason)
    words = ("team=other","quota","sandbox needs") if labels else ("no machine","aws.Machines")
    expect(name+" says what to do",all(w in p.reason for w in words))


def clear(py,ts):
    py.sandboxes.remove("py")
    ts("removeName","ts")
    same("list after remove(name)",[b.name for b in py.sandboxes.list()],ts("list",{}),[])


def unavailable():
    token = fixture.api("tokens", {"scope":"admin"})
    fixture.api("tokens/"+token["id"]+":confirm",{})
    with client(token["value"]) as py, typescript(token["value"]) as ts:
        attempt("no eligible machine",pending,"no eligible machine",py,ts,{})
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


def names(py,p,ts):
    """The operations and properties a caller finds, by name."""
    seen = ts("names")
    for name,obj in {"cluster.sandboxes":py.sandboxes,"cluster.sandboxes.snapshots":py.sandboxes.snapshots,
                     "box":p,"box.screen":p.screen,"command":p.commands.get("x")}.items():
        found = same(name+" members",public(obj),sorted(map(snake,seen[name])))
        print(name,"has",*found)
    cluster = sorted(map(snake,seen["cluster"]))
    print("TypeScript cluster has",*cluster)
    expect("TypeScript cluster has no administration",[x for x in cluster if ADMIN.match(x)],[])
    # The same filter does find it in Python, which offers all of it.
    found = [x for x in public(py) if ADMIN.match(x)]
    print("the filter finds in Python",*found)
    expect("the filter can find administration",{"apps","jobs","machines","deploy"} <= set(found))


def like(name,p,t):
    """Every property but identity and time."""
    mine = [k for k in public(p) if not callable(getattr(p,k)) and k not in ("commands","screen")]
    t = {snake(k):v for k,v in t.items()}
    same(name+" properties",mine,sorted(t))
    for k in mine:
        if k not in ("id","name",*TIMES):
            same(f"{name}.{k}",getattr(p,k),t.get(k))
    expect(name+" has its own id",bool(p.id and t["id"]) and p.id != t["id"])
    return mine,t


def stored(box):
    """What the controller kept of a request. It holds the options that no result returns, such as internet."""
    with closing(sqlite3.connect("file:ready/data/state.db?mode=ro",uri=True)) as db:
        return json.loads(db.execute("SELECT record FROM sandbox WHERE id=?",(box,)).fetchone()[0])["spec"]


def requests(name,a,b,**want):
    same(name+" stored options",sorted(a),sorted(b))
    for k in a:
        same(f"{name} stored {k}",a[k],b.get(k))
    for k,v in want.items():
        expect(f"{name} stored {k}",a.get(k),v)
    print(name,"stored internet",a["internet"],"connects_to",a["connects_to"],"options compared",sorted(a))


def meta(name,p,t,want,*,generated=False):
    mine,theirs = like(name,p,t)
    for side,get in (("Python",lambda k: getattr(p,k)),("TypeScript",theirs.get)):
        wire = fixture.api("sandboxes/"+get("name"))
        for k in mine:
            value = get(k)
            if k in TIMES and value is not None:
                stamp = datetime.fromisoformat(value) if isinstance(value,str) else value
                value = round(stamp.timestamp()*1000)
            if k not in ("sleep_after","remove_after"):  # these two change from milliseconds to 10m
                expect(f"{name}.{k} of {side} against v3",value,wire[k])
        expect(f"{name} of {side} was used after its creation",wire["used_at"] >= wire["created_at"])
    if generated:
        expect(name+" has two generated names",p.name != theirs["name"])
    else:
        expect(name+" has the given names",[p.name,theirs["name"]],["py","ts"])
    got = [p.state,p.machine,p.cpu,p.memory,p.disk,p.labels,p.sleep_after,p.remove_after]
    expect(name,got,want)
    print("metadata",got,"IDs and dates checked against v3, restarted and copied set",
          p.restarted_at is not None,p.copied_at is not None)


def defaults(py,ts):
    # The signing fixture repoints this tag to BusyBox.
    image = Path("repository").read_text().strip() + ":default"
    p = py.sandboxes.create(image=image)
    t = ts("create",{"image":image})
    try:
        meta("generated defaults",p,t,["running","0000000000000001",2,4<<30,20<<30,{},"10m","1d"],generated=True)
        requests("generated defaults",stored(p.id),stored(t["id"]),internet=True,connects_to=[],env={},files={},setup=None)
        run("explicit image",p,ts,"/bin/busybox true && test ! -f /app/package.json",0)
    finally:
        p.remove()
        ts("remove")


def snippet(py,ts):
    p = py.sandboxes.create("fix-123")
    r = p.run("npm test",cwd="/app")
    a = stored(p.id)
    py.sandboxes.remove("fix-123")
    t,code,output = ts("snippet")
    requests("named defaults",a,stored(t["id"]),image=None,internet=True,connects_to=[])
    ts("removeName","fix-123")
    print("snippet",r.exit_code,code,"sample marker","sample-ok" in output)
    like("named defaults",p,t)
    same("snippet name",p.name,t["name"],"fix-123")
    expect("named defaults",[p.state,p.sleep_after,p.remove_after],["running","10m",None])
    same("snippet.exit_code",r.exit_code,code,0)
    same("snippet.output",r.output,output)
    expect("snippet ran the project","sample-ok" in output)


def result(name,p,t):
    """Every field of a result but its ID. Both types must have the same fields."""
    mine = {f.name:getattr(p,f.name) for f in fields(p)}
    theirs = {snake(k):v for k,v in t.items()}
    same(name+" fields",sorted(mine),sorted(theirs))
    expect(name+" ids",all(isinstance(x.pop("id",None),str) for x in (mine,theirs)))
    mine["images"] = list(mine["images"])
    if "images" in theirs:
        theirs["images"] = [bytes(image["data"]) for image in theirs["images"]]
    for k,v in mine.items():
        same(f"{name}.{k}",v,theirs.get(k))
    return p


def pair(name,call,ts,op,*args):
    (p,a),(t,b) = both(call,ts,op,*args)
    if a or b:
        same(name+" failure",a,b)
        raise RuntimeError(f"no result to compare: Python {show(a)}, TypeScript {show(b)}")
    return result(name,p,t),t


def run(name,p,ts,cmd,*want,**options):
    r,_ = pair(name,lambda: p.run(cmd,**options),ts,"run",cmd,options)
    for code in want:
        expect(name+" exit",r.exit_code,code)
    return r


def reread(name,py,ts,r,t):
    """Both SDKs read the same two commands. This tells a difference of the guests from one of the SDKs."""
    for box,command in (("py",r.id),("ts",t["id"])):
        result(f"{name}, command of {box}",py.sandboxes.get(box).commands.get(command).wait(),ts("reread",box,command))


def command(py,p,ts):
    cmd = "printf '%s\\n' \"$MODE\"; sleep .3; echo second >&2; sleep .3; echo third; exit 9"
    r,t = pair("command",lambda: p.run(cmd,cwd="/case",timeout="2m"),ts,"run",cmd,{"cwd":"/case","timeout":"2m"})
    print("command",r.exit_code,repr(r.stdout),repr(r.stderr),repr(r.output))
    expect("command",[r.exit_code,r.timed_out,r.truncated,r.stdout,r.stderr,r.output],
           [9,False,False,"first\nthird\n","second\n","first\nsecond\nthird\n"])
    reread("command",py,ts,r,t)


def timeout(p,ts):
    r = run("timeout",p,ts,"echo before; exec sleep 60",timeout="2s")
    print("timeout",r.exit_code,r.timed_out,repr(r.output))
    expect("timeout",[r.timed_out,r.output],[True,"before\n"])
    expect("timeout exit is not zero",r.exit_code not in (0,None))


def stream(p,ts):
    cmd = "echo start; sleep .4; echo done >&2"
    lines = p.run(cmd,stream=True)
    rows = [[x.id == lines.id,x.stream,x.offset,x.next,x.data.hex(),x.text,isinstance(x.at,datetime)] for x in lines]
    t,*end = ts("stream",cmd)
    print("stream",rows,lines.exit_code)
    same("stream pieces",len(rows),len(t),2)
    for n,(a,b) in enumerate(zip(rows,t)):
        for k,x,y in zip(("own id","stream","offset","next","data","text","at is a date"),a,b):
            same(f"stream[{n}].{k}",x,y)
    for k,x,y in zip(("exit_code","timed_out","truncated","next"),
                     (lines.exit_code,lines.timed_out,lines.truncated,lines.next),end):
        same("stream."+k,x,y)
    expect("stream",[lines.exit_code,[x[5] for x in rows]],[0,["start\n","done\n"]])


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
    same("start logs",wait_logs(job,"ready",tail=50),ts("start",cmd),"ready\n")
    with client(key) as fresh:
        box = fresh.sandboxes.get("py")
        row = next(r for r in box.commands.list() if r.id == job.id)
        attached = box.commands.get(job.id)
        attached.write("hello\n")
        ack = wait_logs(attached,"ack-hello",from_offset=6)
        attached.stop()
        r = attached.wait(from_offset=6)
        observed = [box.id == p.id,row.command == cmd,row.background,row.exit_code,row.first,row.next,row.timed_out,
                    isinstance(row.at,datetime),ack,r.output,r.exit_code,r.timed_out,attached.output]
    t = ts("resume",cmd)
    print("reconnected",observed,t)
    labels = ("same box","command","background","exit_code before stop","first","next","timed_out","at is a date",
              "acknowledgement","output from 6","exit_code","timed_out after stop","whole output")
    wanted = [True,True,True,None,0,6,False,True,"ack-hello\n","ack-hello\n",r.exit_code,False,"ready\nack-hello\n"]
    for k,x,y,z in zip(labels,observed,t,wanted,strict=True):
        same("resume."+k,x,y,z)
    expect("a stopped command has an exit code",r.exit_code not in (0,None))


def shell(p,ts):
    a = "cd /case && item=cart && greet() { echo found; }"
    b = 'pwd; echo "$item"; greet'
    session = p.shell()
    first,second = session.run(a),session.run(b)
    x,y = ts("shell",a,b)
    result("shell first",first,x)
    result("shell second",second,y)
    print("shell",repr(second.output))
    expect("shell",[first.exit_code,second.exit_code,second.output],[0,0,"/case\ncart\nfound\n"])


def cell(name,py,p,ts,code):
    r,t = pair(name,lambda: p.python(code),ts,"python",code)
    print(name,"exit",r.exit_code,"next",r.next,"stdout",show(r.stdout),"stderr",show(r.stderr),"value",show(r.value),
          "images",show(list(r.images)),"error",show(r.error))
    reread(name,py,ts,r,t)
    return r


def python_import(py,p,ts):
    r = cell("python import",py,p,ts,FIRST_CELL)
    expect("python import",[r.exit_code,r.output,r.error,r.value],[0,"",None,None])


def python_chart(py,p,ts):
    r = cell("python chart",py,p,ts,"plt.plot(data); sum(data)")
    expect("python state reuse and sum",[r.exit_code,r.value,r.error],[0,42,None])
    expect("python chart is one PNG",[i.startswith(PNG) for i in r.images],[True])


def python_error(py,p,ts):
    r = cell("python traceback",py,p,ts,"1/0")
    expect("python traceback","ZeroDivisionError" in (r.error or "") and "Traceback" in r.error)
    expect("python traceback has no value and image",[r.value,len(r.images)],[None,0])


def python_after(py,p,ts):
    r = cell("python after the error",py,p,ts,"print('kept'); data")
    expect("python state after the error",[r.exit_code,r.stdout,r.value],[0,"kept\n",[12,30]])


def noticed(p,ts):
    """Control: the comparison must name exactly the fields that differ, in live and in changed results."""
    mark,compared = len(WRONG),len(COMPARED)
    (r,a),(t,b) = both(lambda: p.python("import sys; print('x'); 1"),ts,"python","import sys; print('x',file=sys.stderr); 2")
    assert not a and not b
    result("control",r,t)
    found = WRONG[mark:]
    del WRONG[mark:]
    print("control, live: named",found)
    assert found == ["control.stdout","control.stderr","control.value"]
    t = ts("reread","py",r.id)
    changed = dict(exitCode=1,timedOut=True,next=t["next"]+1,truncated=True,stdout="y",stderr="y",output="y",value=1.5,
                   images=[{"data":list(PNG)}],error="y")
    assert result("control",r,t) and not WRONG[mark:] and changed.keys() == t.keys()-{"id"}
    for k,v in changed.items():
        result("control",r,{**t,k:v})
    result("control",r,{k:v for k,v in t.items() if k != "truncated"})
    found = WRONG[mark:]
    del WRONG[mark:]
    print("control, one changed or missing field each: named",found)
    assert found == ["control."+snake(k) for k in changed]+["control fields","control.truncated"]
    del COMPARED[compared:]


def files(p,ts):
    p.write("/case/raw",BLOB)
    ts("write",BLOB.hex())
    same("read binary",p.read("/case/raw",binary=True).hex(),ts("read"),BLOB.hex())
    p.edit("/case/text",old="one",new="two")
    same("edit and read",p.read("/case/text"),ts("edit"),"two")
    Path("upload").mkdir()
    Path("upload/proof").write_bytes(BLOB)
    p.upload("upload","/case/copy")
    ts("upload")
    rows = [asdict(f) for f in p.files("/case/copy")]
    print("binary bytes",len(BLOB),"entries",rows)
    same("files",rows,ts("files"),[{"name":"proof","directory":False,"size":256}])
    p.download("/case/copy","out-py")
    ts("download")
    same("download",*(Path(x,"proof").read_bytes() for x in ("out-py","out-ts")),BLOB)


def service(p,ts):
    cmd = "cd /case && exec python3 -u -m http.server 3000"
    job = p.start(cmd)
    same("service logs",wait_logs(job,"Serving HTTP"),ts("service",cmd))


def tunnel(p,ts):
    seen = []
    with p.forward(3000) as f:
        for host,port in [(f.host,f.port),ts("forward")]:
            with urlopen(f"http://{host}:{port}/",timeout=15) as res:
                seen.append([host,res.status,res.read().decode()])
    same("forward",*seen,["127.0.0.1",200,SITE])
    same("forward closed",f.closed,ts("disconnect"),True)


def desktop(p,ts):
    def cdp(url,action):
        return json.loads(sp.check_output(["node",HERE/"desktop.mjs",url,action],timeout=30,stderr=sp.DEVNULL))
    with p.browser() as b:
        addr = ts("browser")
        try:
            same("browser page",cdp(b.cdp_url,"open"),cdp(addr,"open"),"shop")
            a = p.screen.screenshot()
            p.screen.click(640,380)
            p.screen.type("running shoes")
            p.screen.key("Enter")
            p.screen.scroll(640,380,down=3)
            t = bytes(ts("screen")["data"])
            x,y = cdp(b.cdp_url,"events"),cdp(addr,"events")
            print("screen",show(a),show(t),"click enter wheel typed",x,y)
            same("screenshot header and size",a[:24].hex(),t[:24].hex())
            expect("screenshot is a PNG",a.startswith(PNG))
            for k,m,n in zip(("clicks","enters","wheels","typed"),x,y):
                same("screen."+k,m,n)
            expect("screen",[x[0],x[1],x[2] >= 1,x[3]],[1,1,True,"running shoes"])
        finally:
            ts("detach")


def refused(name,call,ts,op,*args,status):
    """Both SDKs must give the same error."""
    (_,a),(_,b) = both(call,ts,op,*args)
    print(name,"Python",show(a),"TypeScript",show(b))
    for k,x,y in zip(("class","status","code","message","path"),a or [None]*5,b or [None]*5):
        same(f"{name}.{k}",x,y)
    expect(name+" refused",a is not None and a[1] in status)
    return a


def no_domain(p,ts):
    a = refused("url without a domain",lambda: p.url(3000),ts,"url",3000,False,status=[400])
    expect("url without a domain says what to do","Sandboxes(domain=" in a[3] and "forward py 3000" in a[3])


def urls(p,ts,ca):
    fixture.api("deploy",{"resources":[{"kind":"sandboxes","spec":{"domain":edge.zone.DOMAIN}}]})
    edge.until(lambda: len(ca.certs) == 2 or ca.failed,150)
    assert not ca.failed
    cert = ca.certs[-1]
    edge.wait_cert("py-3000.links.test",cert)
    for public in (False,True):
        seen = []
        for name,link in (("py",p.url(3000,public=public)),("ts",ts("url",3000,public))):
            url = urlsplit(link)
            host = name+"-3000.links.test"
            shape = [url.scheme,url.netloc == host,url.path,url.fragment,sorted(parse_qs(url.query))]
            first = cookie = None
            if not public:
                first,headers,_ = edge.request(host,cert,path="/?"+url.query)
                cookie, = SimpleCookie(headers["Set-Cookie"]).values()
                shape.append(headers["Location"])
                cookie = cookie.key+"="+cookie.value
            status,_,body = edge.request(host,cert,cookie=cookie)
            print("link public",public,"HTTP",first,status,"marker",body == SITE.encode())
            seen.append([*shape,first,status,body == SITE.encode()])
        want = ["https",True,"/",""]+([[],None,200,True] if public else [["nca"],"/",303,200,True])
        same(f"link public={public}",*seen,want)


def fork(p,ts):
    cmd = ("test -s /case/raw && curl --max-time 10 -fs http://localhost:3000/ | grep -q '<title>shop' "
           "&& echo child >/case/child && cat /case/child")
    with p.fork() as child:
        r = child.run(cmd)
    unique,t,c = ts("fork",cmd)
    print("live fork",child.state,t["state"],r.exit_code,c["exitCode"])
    like("fork",child,t)
    expect("fork",[child.id != p.id,unique,child.state],[True,True,"running"])
    expect("fork output",result("fork command",r,c).output,"child\n")
    run("parent after fork",p,ts,"test ! -e /case/child",0)


def save(py,p,ts):
    def row(s):
        return {f.name:getattr(s,f.name) for f in fields(s)}
    x = row(p.save("saved-py"))
    y = {snake(k):v for k,v in ts("save","saved-ts").items()}
    print("saved bytes",x["size"],y["size"],"labels",x["labels"],"stored",x["stored"])
    same("snapshot fields",sorted(x),sorted(y))
    for k in ("labels","stored","size"):
        same("snapshot."+k,x[k],y[k])
    expect("snapshot",[x["name"],y["name"],x["id"] != y["id"],x["labels"],x["stored"],x["size"] > 0],
           ["saved-py","saved-ts",True,LABELS,False,True])
    same("snapshots of another label",py.sandboxes.snapshots.list(labels=OTHER),ts("snapshots",OTHER),[])
    a = [row(s) for s in sorted(py.sandboxes.snapshots.list(labels=LABELS),key=lambda s: s.name)]
    b = [{snake(k):v for k,v in s.items()} for s in sorted(ts("snapshots",LABELS),key=lambda s: s["name"])]
    expect("each SDK lists what it saved",[a[0] == x,b[1] == y],[True,True])
    for s in b:
        s["created_at"] = datetime.fromisoformat(s["created_at"])
    for s in a+b:
        s["created_at"] = round(s["created_at"].timestamp()*1000)
    same("snapshot count",len(a),len(b),2)
    for v,w in zip(a,b):
        for k in v:
            same(f"listed {v['name']}.{k}",v[k],w[k])


def restore(py,p,ts):
    cmd = "test -s /case/raw && ! curl --max-time 4 -fs http://localhost:3000 && sha256sum /case/raw"
    with py.sandboxes.create(snapshot="saved-py") as child:
        r = child.run(cmd)
    unique,t,c = ts("restore",cmd)
    print("restored",child.state,t["state"],r.exit_code,c["exitCode"])
    like("restore",child,t)
    expect("restore",[child.id != p.id,unique,child.state],[True,True,"running"])
    result("restore command",r,c)
    expect("restored file",[r.exit_code,r.stdout.split()[:1]],[0,[hashlib.sha256(BLOB).hexdigest()]])


def effects(py,p,ts):
    run("no forbidden file",p,ts,"test ! -e /case/forbidden",0)
    same("no stolen sandbox",sorted(b.name for b in py.sandboxes.list()),ts("list",{}),["py","ts"])


def forget(py,ts):
    py.sandboxes.snapshots.remove("saved-py")
    ts("forget")
    same("snapshots after removal",py.sandboxes.snapshots.list(),ts("snapshots",{}),[])


def resize(p,ts):
    opts = dict(cpu=3,memory="5Gi",disk="21Gi")
    meta("resize",p.resize(**opts),ts("resize",opts),
         ["running","0000000000000001",3,5<<30,21<<30,LABELS,"1h","30d"])
    run("file after resize",p,ts,"test -s /case/raw",0)


def sleep(p,ts):
    p.sleep()
    observed = [p.state,p.refresh().state]
    print("sleep",observed)
    same("sleep",observed,ts("sleep"),["asleep","asleep"])


def restarted(p,ts):
    """Another CPU model can't read the saved memory: the sandbox starts from its disk, and restarted_at says so."""
    for box in (p.id,ts("refresh")["id"]):
        Path("ready/data/sandboxes/boxes",box,"checkpoint/cpu").write_text("another model")
    r = run("first command after the restart",p,ts,"cat /case/text; pgrep -fc '[h]ttp.server'")
    expect("the file stayed and the server did not",r.stdout,"two0\n")
    p.refresh()
    meta("restart",p,ts("refresh"),["running","0000000000000001",3,5<<30,21<<30,LABELS,"1h","30d"])
    expect("restarted_at is set",p.restarted_at is not None)


def remove(py,p,ts):
    p.remove()
    ts("remove")
    same("list after remove",[b.name for b in py.sandboxes.list()],ts("list",{}),[])


def prepared(py,ts,p,t):
    meta("created",p,t,["running","0000000000000001",2,4<<30,20<<30,LABELS,"1h","30d"])
    requests("created",stored(p.id),stored(t["id"]),internet=["example.com"],connects_to=["db"],env=ENV)
    for labels,want in [(LABELS,["py","ts"]),(OTHER,[])]:
        same(f"list {labels}",sorted(b.name for b in py.sandboxes.list(labels=labels)),ts("list",labels),want)
    r = run("setup ran once for both",p,ts,"cat /case/nonce",0)
    expect("setup wrote its number",len(r.output.strip()),36)


def boot():
    """No assertion of the record. The image boots, and a slow guest imports Matplotlib without its notice."""
    fixture.before_ready = lambda: None
    with edge.servers(), fixture.controller() as key, client(key) as py, typescript(key) as ts:
        warmup(py)
        seen = []
        for name,prepare in (("shipped list","ls -l /root/.cache/matplotlib"),("list removed","rm -r /root/.cache/matplotlib")):
            # A fresh guest each time: a second import reads warm files and is quick.
            with py.sandboxes.create("dry",env=ENV) as box:
                print(box.run(". /etc/os-release; echo $PRETTY_NAME; python3 --version; node --version; "+prepare).output)
                sp.run(["systemctl","set-property","--runtime",f"nca-sandbox@{box.id}.service","CPUQuota=10%"],check=True)
                began = time.monotonic()
                r = box.python(FIRST_CELL)
                print(f"slow guest, {name}: exit {r.exit_code}, {time.monotonic()-began:.1f} s, next {r.next}, stderr {r.stderr!r}")
                seen.append([r.exit_code,"font cache" in r.stderr])
        expect("only without the list a slow import prints a notice",seen,[[0,False],[0,True]])
        print("Node client lists",ts("list",{}))


def main():
    fixture.before_ready = unavailable
    with edge.servers() as ca, fixture.controller() as key, client(key) as py, typescript(key) as ts:
        warmup(py)
        attempt("plan snippet and named defaults",snippet,py,ts)
        attempt("generated defaults",defaults,py,ts)
        py.quotas.set(OTHER,cpu=1)
        attempt("quota",pending,"quota",py,ts,OTHER)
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
                        setup="mkdir -p /case && cat /proc/sys/kernel/random/uuid >/case/nonce",env=ENV,
                        files={"/case/text":"one","/case/index.html":SITE},internet=["example.com"])
            print("begin setup")
            p = py.sandboxes.create("py",**opts,connects_to=["db"],sleep_after="1h",remove_after="30d")
            t = ts("create",dict(opts,name="ts",connectsTo=["db"],sleepAfter="1h",removeAfter="30d"))
            attempt("setup reuse, metadata, lists",prepared,py,ts,p,t)
            attempt("names of operations and properties",names,py,p,ts)
            attempt("command",command,py,p,ts)
            attempt("timeout",timeout,p,ts)
            attempt("stream",stream,p,ts)
            attempt("start resume write stop wait",resume,p,ts,key)
            attempt("shell",shell,p,ts)
            for fn in (python_import,python_chart,python_error,python_after):
                attempt(fn.__name__.replace("_"," "),fn,py,p,ts)
            attempt("control: the comparison names what differs",noticed,p,ts)
            for fn in (files,service,tunnel,no_domain,desktop,fork):
                attempt(fn.__name__,fn,p,ts)
            attempt("links",urls,p,ts,ca)
            attempt("save and snapshot lists",save,py,p,ts)
            cmd = "touch /case/forbidden"
            hidden = dict(status=[403,404])
            attempt("other get",lambda: refused("other get",lambda: other.sandboxes.get("py"),ts,"denyGet",**hidden))
            attempt("other run",lambda: refused("other run",lambda: stale.run(cmd),ts,"denyRun",cmd,**hidden))
            attempt("other snapshot",lambda: refused("other snapshot",lambda: other.sandboxes.create(
                "stolen-py",snapshot="saved-py"),ts,"denySnapshot",**hidden))
            attempt("no unauthorized writes",effects,py,p,ts)
        py.tokens.revoke(token.id)
        attempt("restore",restore,py,p,ts)
        attempt("snapshot removal",forget,py,ts)
        attempt("resize",resize,p,ts)
        attempt("sleep",sleep,p,ts)
        attempt("restart from disk",restarted,p,ts)
        attempt("remove",remove,py,p,ts)


if __name__ == "__main__":
    dry = sys.argv[2] == "boot"
    attempt("dry run" if dry else "fixture",boot if dry else main)
    print(len(COMPARED),"values compared between the SDKs")
    print("wrong",WRONG)
    sys.exit(bool(WRONG))
