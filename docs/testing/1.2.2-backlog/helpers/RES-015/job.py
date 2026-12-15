"""RES-015: one manual job run that prints 4,000,000 bytes (40,000 numbered lines of 100 bytes); print what
`jobs.runs.logs` returns. With a third argument `hold` the container then stays up 40 s, so that its
`HostConfig.LogConfig` can be read. Run in the client container: python3 - JOB IMAGE [hold] < job.py"""
import json
import sys

from nabedra_container_apps import Cluster, Job

job_id, image = sys.argv[1:3]
hold = len(sys.argv) > 3 and sys.argv[3] == "hold"
code = "import sys, time\nfor i in range(1, 40001):\n    sys.stdout.write('%012d %s\\n' % (i, 'x' * 86))\n"
if hold:
    code += "sys.stdout.flush()\ntime.sleep(40)\n"
with Cluster.from_env() as cluster:
    cluster.deploy(Job(job_id, image=image, command=["python3", "-c", code], reserved_cpu=0.2, reserved_memory="128Mi", max_memory="256Mi"))
    run = cluster.jobs.run(job_id)
    run = cluster.jobs.runs.wait(run.id, timeout="120s")
    with cluster.jobs.runs.logs(run.id) as lines:
        msgs = [m.message for m in lines]
    print(json.dumps({"run": run.id, "state": str(run.state), "lines": len(msgs),
                      "first": msgs[0][:12] if msgs else None, "last": msgs[-1][:12] if msgs else None,
                      "bytes_at_100_per_line": 100 * len(msgs)}))
