"""RES-015: read the last lines of one pod with the SDK. Run in the client container:
python3 - APP POD_ID < logs.py"""
import sys

from nabedra_container_apps import Cluster

app_id, pod_id = sys.argv[1:3]
with Cluster.from_env() as cluster:
    with cluster.apps.logs(app_id, pod_id=pod_id, tail=3) as lines:
        for line in lines:
            print(line.message[:20])
