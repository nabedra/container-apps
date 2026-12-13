#!/usr/bin/env python3
"""VRUN-004: who may configure or change an infrastructure job, and who may answer its requests.

Keys (all real, from the fixture): admin; read; deploy scoped to one ordinary job and one infrastructure job;
a user-issued infrastructure key; the key of a live provisioning (`capacity.needed`) attempt, which is the
wrong action for a storage request and for every change of configuration; and, for the storage request, the
infrastructure key that answers it. Every request is sent to a randomly chosen voter (leader or follower).

Operations (preview and commit of each batch where it is a deploy): image, command, files, literal and secret
bindings, timeout, reservation, placement and grants of the infrastructure job, the same kinds of change of an
ordinary job as a control, a new responder claim, a new infrastructure webhook, pause, removal and trigger of the
infrastructure job, worker versus controller machine actions, and the answers to an outstanding volume request.

Oracle (frozen table, LAUNCH.md): Admin all; Read none of the writes and no previews; Deploy preview and commit
only for existing allowlisted ordinary workloads, image/command/non-secret configuration changes, nothing about
responders, secrets, lifecycle, machines or keys; Infrastructure key handshake, reads, worker invitations and
worker drain/removal, answers to pending volume requests; Responder attempt a subset of that for its own request.
Every refusal must be 403 and leave the durable state unchanged; the admin commits must change exactly what they
ask for; a previewed batch changes nothing.
"""

import json
import random
from uuid import uuid4

from nabedra_container_apps import App, Job, Secret, Volume, Webhook

import matrix
from callbacks import poll
from protected import check_keys
from v3_fixture import IMAGE, VOTERS, WORK, Http, MutableTag, code, emit, key_for, sdk, spec
from vrun4_lib import Rec, attempt_key_of, canaries_of, fingerprint, remove_job, token_id_of
from responder_routes import LOOP, digest, quiet_tables

ROLES = ("admin", "read", "deploy", "infrastructure", "responder")


def main():
    admin = Rec("m2")
    admin_key = key_for()
    prefix = f"ri-{uuid4().hex[:6]}"
    ord_name, inf_name, vol_name = f"{prefix}-ord", f"{prefix}-inf", f"{prefix}-vol"
    secret_a, secret_b = f"{prefix}-sa", f"{prefix}-sb"
    workload = {"image": IMAGE, "reserved_cpu": 0.1, "reserved_memory": "32Mi", "stop_timeout": "1s"}
    cluster = sdk()
    rng = random.Random(3189)
    minted, canaries = [], [admin_key]
    tag = MutableTag(f"{prefix}-img")
    tag.set(1)
    disk = f"{prefix}-disk"
    failures = []
    try:
        cluster.secrets.set(secret_a, uuid4().hex)
        cluster.secrets.set(secret_b, uuid4().hex)
        base_ord = Job(ord_name, image=IMAGE, command=["true"], reserved_cpu=0.1, reserved_memory="32Mi",
                       stop_timeout="1s")
        base_inf = dict(on=["capacity.needed"], infrastructure=True, timeout="25m", command=LOOP, **workload)
        cluster.deploy(base_ord, Job(inf_name, **base_inf), Job(vol_name, on=["volume.*"], infrastructure=True,
                                                               timeout="25m", command=LOOP, **workload))
        cluster.deploy(App(f"{prefix}-short", port=None, command=["sleep", "1800"],
                           requires={"vrun4-no-machine": "x"}, **workload))
        cluster.deploy(App(disk, port=None, command=["sleep", "1800"],
                           volumes={"/data": Volume("disk", type="persistent", size="64Mi")}, **workload))
        keys = {"admin": admin_key}
        for scope in ("read", "infrastructure"):
            token = cluster.tokens.create(scope=scope, expires_in="90m")
            keys[scope] = token.value
            minted.append(token.id)
        scoped = None
        try:
            token = cluster.tokens.create(scope="deploy", expires_in="90m",
                                          workloads=[f"job/{ord_name}", f"job/{inf_name}"])
            keys["deploy"] = token.value
            minted.append(token.id)
            scoped = "allowlist names an ordinary and an infrastructure job"
        except Exception as error:
            emit("deploy key cannot name an infrastructure job", error=type(error).__name__, message=str(error)[:200])
            token = cluster.tokens.create(scope="deploy", expires_in="90m", workloads=[f"job/{ord_name}"])
            keys["deploy"] = token.value
            minted.append(token.id)
            scoped = "allowlist names the ordinary job only"
        cap = poll(lambda: attempt_key_of(inf_name), 150)
        vol = poll(lambda: attempt_key_of(vol_name), 60)
        keys["responder"] = cap["key"]
        for label, value in (("deploy", keys["deploy"]), ("responder", cap["key"]), ("volume attempt", vol["key"]),
                             ("infrastructure", keys["infrastructure"]), ("read", keys["read"])):
            canaries += canaries_of(value)
        request = vol["event"]["data"]["request_id"]
        emit("keys", scope_of_deploy_key=scoped, roles=list(ROLES), responder_event=cap["event"]["type"],
             responder_machine=cap["node"], responder_fingerprint=fingerprint(cap["key"]),
             storage_request=request, token_ids={r: token_id_of(k) for r, k in keys.items()})
        ignore = quiet_tables(admin, "m2")
        emit("tables that change by themselves, excluded from the comparisons", tables=ignore)

        callers = {}

        def call(role, method, path, body=None):
            voter = rng.choice(VOTERS)
            if (role, voter) not in callers:
                callers[(role, voter)] = Rec(voter, keys[role], tls_key=admin_key)
            http = callers[(role, voter)]
            return voter, *http.call(method, path, body)

        def batch(item, dry_run):
            return {"resources": [item], "dry_run": dry_run}

        def job_item(job_name, base, **changes):
            fields = dict(base)
            fields.update({k: v for k, v in changes.items() if k not in ("requires", "connects_to")})
            item = spec("job", Job(job_name, **fields))
            for extra in ("requires", "connects_to"):
                if extra in changes:
                    item["spec"][extra] = changes[extra]
            return item

        ord_base = dict(image=IMAGE, command=["true"], reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
        deploy_ops = [  # (label, item, status of the deploy key, status of admin)
            ("ordinary job: image", job_item(ord_name, ord_base, image=tag.image), 200, 200),
            ("ordinary job: command", job_item(ord_name, ord_base, command=["sh", "-c", "true"]), 200, 200),
            ("ordinary job: literal env", job_item(ord_name, ord_base, env={"MODE": "check"}), 200, 200),
            ("ordinary job: secret env binding", job_item(ord_name, ord_base, env={"S": Secret(secret_a)}), 403, 200),
            ("ordinary job: secret file projection", job_item(ord_name, ord_base, files={"/x/s": Secret(secret_a)}), 403, 200),
            ("infrastructure job: image", job_item(inf_name, base_inf, image=tag.image), 403, 200),
            ("infrastructure job: command", job_item(inf_name, base_inf, command=["sh", "-c", "sleep 3600"]), 403, 200),
            ("infrastructure job: literal file", job_item(inf_name, base_inf, files={"/x/note": "literal"}), 403, 200),
            ("infrastructure job: literal env", job_item(inf_name, base_inf, env={"MODE": "check"}), 403, 200),
            ("infrastructure job: secret env binding", job_item(inf_name, base_inf, env={"S": Secret(secret_a)}), 403, 200),
            ("infrastructure job: secret file projection", job_item(inf_name, base_inf, files={"/x/s": Secret(secret_a)}), 403, 200),
            ("infrastructure job: other secret", job_item(inf_name, base_inf, env={"S": Secret(secret_b)}), 403, 200),
            ("infrastructure job: timeout", job_item(inf_name, base_inf, timeout="26m"), 403, 200),
            ("infrastructure job: reservation", job_item(inf_name, base_inf, reserved_cpu=0.2), 403, 200),
            ("infrastructure job: placement requirement", job_item(inf_name, base_inf, requires={"a": "b"}), 403, 400),
            ("infrastructure job: grant", job_item(inf_name, base_inf, connects_to=[f"{prefix}-peer"]), 403, 400),
            ("second infrastructure job claiming capacity.needed", job_item(f"{prefix}-dup", base_inf), 403, 409),
            ("infrastructure webhook", spec("webhook", Webhook(f"{prefix}-hook", url="https://webhook.invalid/h",
                                                               events=["volume.resize"], secret=Secret(secret_a),
                                                               infrastructure=True)), 403, 409),
        ]
        raw_ops = [  # (label, method, path, body, admin status or None to skip)
            ("pause the infrastructure job", "POST", f"jobs/{inf_name}:pause", {}, 200),
            ("resume the infrastructure job", "POST", f"jobs/{inf_name}:resume", {}, 200),
            ("trigger the infrastructure job", "POST", f"jobs/{inf_name}/runs", {}, None),
            ("remove the infrastructure job", "DELETE", f"jobs/{inf_name}", None, None),
            ("invite a controller", "POST", "machines:invite", {"role": "controller", "expires_in": 600000}, 201),
            ("drain a controller", "POST", "machines/0000000000000001:drain", {}, None),
            ("remove a controller", "DELETE", "machines/0000000000000001", None, None),
            ("drain an unknown worker", "POST", "machines/0000000000000099:drain", {}, 404),
            ("mint a key", "POST", "tokens", {"scope": "read", "expires_in": 600000}, 201),
        ]

        def expected(role, label, deploy_status, admin_status, raw):
            if role == "admin" and label in ("pause the infrastructure job", "resume the infrastructure job"):
                # a pause that would leave an outstanding request without its responder fails atomically (409)
                return {200, 409}
            if role == "admin":
                return {admin_status}
            if not raw and label in ("infrastructure job: placement requirement", "infrastructure job: grant"):
                return {400, 403}  # the batch is invalid for everyone: no authorization signal, state must not change
            if role == "deploy" and not raw:
                return {deploy_status}
            if role == "infrastructure" and label == "drain an unknown worker":
                return {404}
            return {403}

        table = []

        def run_role(role):
            for label, item, deploy_status, admin_status in deploy_ops:
                for dry_run in (True, False):
                    want = expected(role, label, deploy_status, admin_status, False)
                    before = digest(admin, "m2", ignore)
                    voter, status, reply, request_id = call(role, "POST", "deploy", batch(item, dry_run))
                    after = digest(admin, "m2", ignore)
                    check_keys(reply, canaries)
                    unchanged = before == after
                    may_change = not dry_run and status == 200 and role in ("admin", "deploy")
                    row = {"role": role, "operation": label, "mode": "preview" if dry_run else "commit",
                           "voter": voter, "expected": sorted(want), "observed": status, "code": code(reply),
                           "state_unchanged": unchanged, "request_id": request_id}
                    table.append(row)
                    emit("deploy", **row)
                    if status not in want or not (unchanged or may_change):
                        failures.append(row)
                    if may_change:
                        shown = admin.call("GET", f"jobs/{item['spec']['id']}") if item["kind"] == "job" else None
                        emit("accepted change is visible", role=role, operation=label,
                             job_status=shown[0] if shown else None)
            for label, method, path, body, admin_status in raw_ops:
                if role == "admin" and admin_status is None:
                    continue
                want = expected(role, label, 403, admin_status, True)
                before = digest(admin, "m2", ignore)
                voter, status, reply, request_id = call(role, method, path, body)
                after = digest(admin, "m2", ignore)
                if not (role == "admin" and status == 201):  # only an administrator may be handed a credential
                    check_keys(reply, canaries)
                if status == 201 and isinstance(reply, dict) and reply.get("id"):
                    minted.append(reply["id"])
                    canaries.extend(canaries_of(reply["value"]) if reply.get("value") else [])
                unchanged = before == after
                row = {"role": role, "operation": label, "mode": "request", "voter": voter,
                       "expected": sorted(want), "observed": status, "code": code(reply),
                       "state_unchanged": unchanged, "request_id": request_id}
                table.append(row)
                emit("request", **row)
                if status not in want or not (unchanged or (role == "admin" and status in (200, 201))):
                    failures.append(row)

        # the refused roles first: the state is the baseline every time
        for role in ("read", "deploy", "infrastructure", "responder"):
            run_role(role)
            if role == "infrastructure":
                # worker versus controller, with effect: a worker invitation passes and is confirmed
                voter, status, invite, request_id = call(role, "POST", "machines:invite",
                                                         {"role": "worker", "expires_in": 600000})
                confirm = call(role, "POST", f"tokens/{invite['id']}:confirm", {}) if status == 201 else None
                if status == 201:
                    minted.append(invite["id"])
                    canaries.extend(canaries_of(invite["value"]))
                emit("worker invitation by the infrastructure key", invite_status=status,
                     confirm_status=confirm[1] if confirm else None, request_id=request_id)
                if status != 201 or not confirm or confirm[1] != 200:
                    failures.append({"role": role, "operation": "worker invitation", "observed": status})

        # the outstanding storage request: refused to every key that may not answer it, then answered
        before = digest(admin, "m2", ignore)
        answers = []
        for role in ("read", "deploy", "responder"):
            voter, status, reply, request_id = call(role, "POST", f"volumes/{request}:failed", {"message": "no"})
            check_keys(reply, canaries)
            answers.append({"role": role, "observed": status, "request_id": request_id})
            if status != 403:
                failures.append({"role": role, "operation": "answer a storage request", "observed": status})
        unchanged = before == digest(admin, "m2", ignore)
        voter, status, reply, request_id = call("infrastructure", "POST", f"volumes/{request}:failed",
                                                {"message": "answered by the infrastructure key"})
        volume = admin.ok("GET", f"volumes?app_id={disk}")["items"]
        emit("storage request", refused=answers, refusals_left_state_unchanged=unchanged,
             infrastructure_answer=status, reply=reply, volume_after=volume[0]["state"] if volume else "removed",
             request_id=request_id)
        if status != 200 or not unchanged:
            failures.append({"operation": "storage answer", "observed": status, "unchanged": unchanged})
        # admin last: its commits change the jobs the other keys were refused on
        run_role("admin")
        by_role = {}
        for row in table:
            by_role.setdefault(row["role"], {"requests": 0, "as_expected": 0})
            by_role[row["role"]]["requests"] += 1
            by_role[row["role"]]["as_expected"] += row["observed"] in row["expected"]
        emit("summary", requests=len(table), by_role=by_role, failures=len(failures), first_failures=failures[:8])
        WORK.joinpath("roles-matrix.json").write_text(json.dumps(table, indent=1))
        assert not failures, failures[:3]
    finally:
        for token in minted:
            admin.call("DELETE", f"tokens/{token}")
        for resource in (f"webhooks/{prefix}-hook", f"apps/{disk}", f"apps/{prefix}-short"):
            admin.call("DELETE", resource)
        for item in admin.call("GET", f"volumes?app_id={disk}")[1].get("items", []):
            admin.call("POST", f"volumes/{item['request_id']}:failed", {"message": "fixture cleanup"})
        poll(lambda: not admin.ok("GET", f"volumes?app_id={disk}")["items"], 40)
        for name in (ord_name, inf_name, vol_name, f"{prefix}-dup"):
            remove_job(admin, name)
        for name in (secret_a, secret_b):
            admin.call("DELETE", f"secrets/{name}")
        cluster.close()
        with (WORK / "canaries.jsonl").open("a") as handle:
            handle.write(json.dumps({"label": "roles matrix keys", "values": canaries[1:]}) + "\n")
        emit("cleanup", prefix=prefix)


if __name__ == "__main__":
    main()
