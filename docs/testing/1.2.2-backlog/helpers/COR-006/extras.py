#!/usr/bin/env python3
"""COR-006, after the run: what the product does when a private ECR image with AWS credentials is declared.

    live client m2 python3 - < extras.py

A dry-run deploy (a preview, nothing committed) of an App whose image is ``PrivateImage(<ECR host>/x:1, credentials=IAM(...))``,
once with a (fake) access key pair and once with ``IAM()``, which means the machine's instance role. The controller resolves
the tag at once; the machines' firewall and the 404 metadata sink decide what that reaches. The key is not a key.
"""
import os

from nabedra_container_apps import App, Cluster, PrivateImage, Secret
from nabedra_container_apps.aws import IAM

ECR = "123456789012.dkr.ecr.eu-west-1.amazonaws.com"
with Cluster.from_env() as c:
    c.secrets.set("aws-fake-key", "this-is-not-an-aws-key")
    for label, cred in (("keys", IAM(access_key="AKIAFAKEFAKEFAKEFAKE", secret_key=Secret("aws-fake-key"))), ("role", IAM())):
        try:
            c.deploy(App("ecr-probe-" + label, image=PrivateImage(f"{ECR}/x:1", credentials=cred), port=None), dry_run=True)
            print(label, "accepted")
        except Exception as e:  # noqa: BLE001
            print(label, type(e).__name__, str(e)[:400])
