"""SEC-042 setup (runs in the client container, read from stdin): one manual job the deploy key can name."""
import os

from nabedra_container_apps import Cluster, Job

with Cluster.from_env() as cluster:
    job = Job("sec042job", image=os.environ["NCA_FIXTURE_IMAGE"], command=["sh", "-c", "exit 0"],
              reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
    d = cluster.deploy(job)
    try:
        d.wait_ready(timeout="60s")
    except Exception as e:  # a job registers at commit; the wait is only a courtesy
        print("wait:", type(e).__name__)
    print("job deployed", [j.id for j in cluster.jobs.list()])
