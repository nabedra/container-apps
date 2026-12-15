"""Deploy a small three-pod app on the live cluster and wait until it is ready."""
import os
from nabedra_container_apps import App, Cluster

image = os.environ["NCA_FIXTURE_IMAGE"]
app = App("edge003-app", image=image, port=None, scale=3, reserved_cpu=0.1, reserved_memory="32Mi",
          max_memory="64Mi", stop_timeout="1s", command=["sh", "-ec", "echo edge003-started; exec sleep 3600"])
with Cluster.from_env() as cluster:
    commit = cluster.deploy(app)
    print(commit.wait_ready(timeout="120s").state)
    for pod in cluster.apps.pods(app.id):
        print(pod.id, pod.ready)
