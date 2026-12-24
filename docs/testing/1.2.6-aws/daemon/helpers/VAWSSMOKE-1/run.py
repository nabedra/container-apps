import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
import fixture  # noqa: E402


def check(c: fixture.Check) -> None:
    c.prepare()
    c.sentence("hops", c.hop_limit() == 1, f"the controller's metadata hop limit is {c.hop_limit()}")
    c.controller()
    c.sentence("controller", c.cluster.status(), "nca setup made a controller and the SDK reaches it")
    c.webhook(["machine.joined"])
    c.helper_image()
    c.sentence("image", True, "aws-handler of the commit built and pushed to the registry on the controller")

    invite = c.cluster.machines.invite()
    script = c.start_script(before="apt-get update -qq && apt-get install -y -qq docker.io >/dev/null")
    images = fixture.awsc("ec2", "describe-images", "--owners", "099720109477", "--filters",
                          "Name=name,Values=ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*")["Images"]
    image = max(images, key=lambda i: i["CreationDate"])["ImageId"]
    tags = [{"Key": k, "Value": v} for k, v in c.tags().items()]
    request = {
        "ImageId": image, "InstanceType": "m7i.large", "MinCount": 1, "MaxCount": 1, "SubnetId": c.subnet,
        "SecurityGroupIds": [fixture.GROUP], "InstanceInitiatedShutdownBehavior": "terminate",
        "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 20, "VolumeType": "gp3",
                                                                     "Encrypted": True, "DeleteOnTermination": True}}],
        "TagSpecifications": [{"ResourceType": r, "Tags": tags} for r in ("instance", "volume")],
        "UserData": script + "\n" + invite.bootstrap,
    }
    fixture.log(f"user data: {len(request['UserData'].encode())} bytes, start script {len(script.encode())}")
    began = time.time()
    with tempfile.NamedTemporaryFile("w", suffix=".json") as file:
        json.dump(request, file)
        file.flush()
        fixture.awsc("ec2", "run-instances", "--cli-input-json", f"file://{file.name}")

    seen = c.wait("EC2 shows the machine", 60, lambda: c.ec2.since(began))
    c.sentence("watch", seen, f"the EC2 watch saw {seen}")
    name = seen[0]
    said = c.wait("the machine reports", 240, lambda: c.facts(name))
    c.sentence("facts", said and "error" not in said, f"facts: {json.dumps(said)[:900]}")
    joined = c.wait("the machine joins", 360, lambda: c.joined(1))
    c.sentence("join", joined, f"joined after {time.time() - began:.0f} s")
    c.cluster.deploy(c.app("smoke"))
    ran = c.wait("a pod runs on the worker", 180, lambda: c.running("smoke"))
    c.sentence("pod", ran and ran[0].machine_id == joined[0].id, "a 1-CPU pod runs on the worker, not on the controller")
    hook = c.wait("the webhook hears machine.joined", 60, lambda: c.hooks("machine.joined"))
    c.sentence("webhook", hook, "the webhook received machine.joined over TLS")
    time.sleep(20)
    said = c.facts(name)
    c.sentence("tokens", said and said["tokens_in_user_data"] == 1,
               f"the reporter found {said and said['tokens_in_user_data']} join token(s) in the user data")
    console = c.wait("the console has text", 120, lambda: c.console(name), 15)
    c.sentence("console", console, f"console: {len(console or '')} characters")
    hits = c.secrets_seen()
    c.sentence("secrets", not hits, f"secrets found: {hits}")
    disks = c.disks(name)
    c.sentence("disks", disks, f"disk {disks[0]['Size']} GiB encrypted={disks[0]['Encrypted']} throughput={disks[0].get('Throughput')}")


fixture.run("VAWSSMOKE-1", ["hops", "controller", "image", "watch", "facts", "join", "pod", "webhook", "tokens",
                             "console", "secrets", "disks"], check, minutes=40)
