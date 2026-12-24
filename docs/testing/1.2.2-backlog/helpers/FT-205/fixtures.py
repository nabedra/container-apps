"""Declarations of the FT-205 check, shared by the driver (WSL host) and the client (client container).

Every app runs the same tiny process: it prints one line per second and exits on SIGTERM. An image
differs from the previous one only by one layer that holds its tag, so each tag has its own digest.
The apps have no port, so a pod is ready after ten healthy seconds (docs/api/v3.md), which makes a
rollout of one pod last at least 10 s and one of four pods at least 40 s.
"""
import os

from nabedra_container_apps import App, Job

SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.237")
REPO = f"{SUBNET}.29:5000/live/ft205"
TICK = 'trap "exit 0" TERM; echo start $(cat /ft205-tag); while :; do echo "tick $(date +%s)"; sleep 1; done'
RUN_TICK = 'for i in $(seq 1 900); do echo "run-tick $i"; sleep 1; done'

A4 = "ft205-a4"                                   # the 4-pod app
BATCH = ["ft205-b1", "ft205-b2", "ft205-b3"]      # the 3-app batch, 2 pods each
BYSTANDERS = {"ft205-s1": 2, "ft205-s2": 1}       # never redeployed after the setup
JOB = "ft205-job"                                 # a manual job; its run is followed by two log streams
SCALES = {A4: 4, **{b: 2 for b in BATCH}}
ROLLED = [A4, *BATCH]


def app(app_id, tag, scale):
    return App(app_id, image=f"{REPO}:{tag}", command=["sh", "-c", TICK], port=None, scale=scale,
               reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="2s", env={"APP": app_id})


def job():
    return Job(JOB, image=f"{REPO}:by", command=["sh", "-c", RUN_TICK], reserved_cpu=0.1,
               reserved_memory="32Mi", timeout="30m")


def rolled(tag):
    """The 4-pod app and the 3 batch apps at image tag ``tag``."""
    return app(A4, tag, 4), [app(b, tag, 2) for b in BATCH]


def bystanders():
    return [app(a, "by", n) for a, n in BYSTANDERS.items()]
