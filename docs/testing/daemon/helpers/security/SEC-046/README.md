# SEC-046 fixture preparation

`run.sh` creates five disposable nested-Docker machines and enrolls m1–m3 as
control-plane machines and m4–m5 as ordinary workers. It creates two disposable
password-protected Docker Distribution registries with fixture-only bcrypt
credentials and configures only the disposable inner engines to use HTTP.
Set `SEC046_EXERCISE` to the staged `exercise.py`; the launcher alone is not a
security test. It records hashes of the candidate, exercise, helper files and
daemon source before creating machines.

`peer_probe.py` is intended to run inside the worker's own inner Python
container with host networking, `/var/lib/nca` mounted read-only at `/fixture`,
and the probe mounted read-only. Supply JSON on stdin. The probe loads only
that worker's machine certificate, private key and public CA, validates the
server as `nca-peer`, and emits status and comparison booleans. A `view` request
also returns allocation records, so the exercise can use their exact assignment
tuples. Never persist the request or raw response, which may contain the test's
synthetic values.

The exercise checks pod and job receipts on each worker, cross-worker denial,
key-authority inspection, removal, rotation, restart and reassignment, and a
deliberately authorized alternate-worker control. Review its sanitized results
against the rubric; an absent, incomplete, or failed fixture is not a PASS.
