#!/usr/bin/env python3
"""The workload, through the SDK: app.py ENDPOINT KEY_FILE IMAGE CERT_DIR | app.py ENDPOINT KEY_FILE IMAGE --extra DOMAIN

The first form uploads the certificate of up.nca.test and deploys the app with its four routes. Its pods
stay on the machines labelled edge=1, the two ingress machines, so that switching the third machine off
moves no pod. The second form is the positive control of sentence (4): one more app with one new domain,
deployed after the load ended, which must make the cluster order a certificate at the authority."""
import pathlib
import sys

from nabedra_container_apps import App, Cluster, Route

endpoint, key_file, image = sys.argv[1:4]
key = pathlib.Path(key_file).read_text().strip()


def app(name, routes, replicas):
    return App(name, image=image, port=8080, scale=replicas, routes=routes, requires={"edge": "1"},
               reserved_cpu=0.5, max_cpu=2, reserved_memory="64Mi", max_memory="256Mi")


with Cluster(endpoint, api_key=key, timeout="60s") as cluster:
    if sys.argv[4] == "--extra":
        cluster.deploy(app("extra", [Route(sys.argv[5], https=True)], 1)).wait_ready(timeout="180s")
    else:
        certs = pathlib.Path(sys.argv[4])
        cluster.certificates.add(certs / "up.pem", certs / "ca.pem", certs / "up.key")
        routes = [Route("a.nca.test", https=True), Route("b.nca.test", https=True),
                  Route("up.nca.test", https=True), Route("in.nca.test", https="internal")]
        print("web", cluster.deploy(app("web", routes, 4)).wait_ready(timeout="180s").state)
        for pod in cluster.apps.pods("web"):
            print("pod", pod.id, "on", pod.machine_id, "ready", pod.ready)
