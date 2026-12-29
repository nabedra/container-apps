# The harness of the rollout checks

A cluster of Docker machines, an app whose behaviour variables set, visitors at a set rate, and a reader of what they got. Run it in Linux or WSL with Docker and Python 3.11 or newer. Nothing has to be installed.

```python
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, say, until
from nabedra_container_apps import Rollout

with Cluster("vstep001", sys.argv[1], Path(sys.argv[2])) as cluster:   # binary, new output directory
    cluster.ended(cluster.deploy("web", image="1", host="web.test", scale=4))
    load = cluster.visitors("web.test", get=200, visitors=2000)        # half to m1, half to m2, cookie jars
    new = cluster.deploy("web", image="2", host="web.test", scale=4,
                         rollout=Rollout([5, 20, 50], wait="60s", keep="60s"))
    ...
    visits = load.stop()
    began = visits.first("2").begin
    step = visits.between(began, began + 60)
    say(f"{step.share('2'):.1%} of the visitors, {len(visits.failed())} failed, {load.sum}")
```

| Part | What it gives |
| --- | --- |
| `Cluster(name, binary, out, machines=3, voters=3)` | m1 and m2 are ingress. The name (letters and digits) gives the prefix `nca-NAME-` and a free network, so different names run side by side. It is removed at the end, also after an exception, a signal or a `kill -9` |
| [app.py](app/app.py) | Images `"1"`, `"2"`, any number. Answers name version, image, pod and `COLOR`. `env={"FAIL": "500", "FAIL_SHARE": "0.3"}`, `close`, `hang`, `FAIL_AFTER`, `EXIT_AFTER`, `READY_AFTER`, `CACHE_CONTROL`, `MEMORY`, `LOG`. Addresses `/slow/5`, `/status/404`, `/public` |
| `cluster.tell(containers, FAIL=500, FAIL_FOR=20)` | Changes running pods, of all versions at the same moment, until their container starts again |
| `cluster.visitors(host, name=, get=, post=, visitors=, ...)` | [load.py](load.py): `who="cookie"`, `"nothing"` or `"header:X-User"`, `http="1"`, `"2"` or `"both"`, `connections="shared"`, `"own"` or `"new"`, `tls=True`, `path=`, `cookie=`, `header=`, `seconds=`. Its text lists the fields of a line. Several run at once under different names |
| `load.away("m1")`, `load.away()` | The visitors leave a killed ingress machine, as behind a load balancer, and come back to it |
| [visits.py](visits.py) | `between`, `where`, `share`, `visitors`, `mixed`, `switches`, `first`, `last`, `failed`, `save`, `table` |
| `deploy`, `spec`, `ended`, `status`, `pods`, `history`, `events`, `get`, `call` | The API. `call("POST", "/v3/apps/web:promote", {"to": 50})` returns any status without raising. `deploy` takes what the SDK's `App` takes, and `wire={...}` goes over it as JSON |
| `containers(app)` | The containers on the machines: machine, slot, generation, image, color, start time, restarts |
| `pods_log.find(e="request", image="2")` | What Docker did with each pod (`die`, `start`) and what the app logged, with its time. With `FAIL` or `LOG` the app logs every request it gets |
| `kill`, `start`, `drain`, `leader`, `on(machine, ...)`, `replace(machine, binary)` | The machines |
| `push(number, "web:latest", private=False)`, `login()` | An open registry and one with a login |

- All times are seconds since 1970 on one clock. A request belongs to the moment at which it began.
- While others build, a container took 9 to 14 s to stop instead of 0.3 s. Look at the load before blaming the product.
- `with timed():` around what is timed waits until the laptop's load is below 8 and no other check times something.
- A check that kills machines calls `room_to_boot()` first: with 13 machines on the laptop none boots any more.
- `load.sum` says how late the load sent: `late_p99` is 0.002 s on a quiet laptop, and above 0.1 s the laptop was slow.
- Forming a cluster takes 15 s on a quiet laptop. `python3 selftest.py NCA OUT` uses every part once.
- Written on it already: [VSTEP-001](../VSTEP-001/check.py), [VSTEP-007](../VSTEP-007/check.py) and [VSTEP-008](../VSTEP-008/check.py), each whole with its negative control. On 1.2.11 a drained pod comes back as VSTEP-007 says, a killed one does not come back.
- The cluster asks each ingress machine at another moment how many requests it has. For a load that scaling sees as constant, give each its own visitors: `cluster.visitors(host, to=f"m1={cluster.ip('m1')}")`.
- A cluster by hand: `machines.sh up NAME NCA`, and `machines.sh down NAME`.
- Evidence stays under 200 KB: `visits.table(began)` and `step.save("step.tsv.gz")`, not the whole load.
