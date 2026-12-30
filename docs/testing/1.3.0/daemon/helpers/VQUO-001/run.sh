#!/usr/bin/env bash
# record.yml command, run once from the product checkout.
set -euo pipefail
out=${RECORD_OUT:?}
export LIVE_PREFIX=nca-vquo123 LIVE_SUBNET_PREFIX=172.31.240
export LIVE_WORK="${RUNNER_TEMP:?}/$LIVE_PREFIX" LIVE_OUT="$out"
export PYTHONDONTWRITEBYTECODE=1
base=docs/testing/1.2.0/daemon/helpers
driver=docs/testing/1.2.3/daemon/helpers
NCA_BIN=$(cat "$HOME/nca123/rel/CURRENT")
{
    git rev-parse HEAD
    "$NCA_BIN" --version
    sha256sum "$NCA_BIN" | cut -d' ' -f1
    rustc --version
    python3 --version
    uname -smr
    grep PRETTY_NAME /etc/os-release
    docker version --format 'Docker {{.Server.Version}}'
} | tee "$out/environment.txt"

# Keep the three-machine exercise independent of the integration binary.
set +e
(
    set -e
    source "$base/shared/live.sh"
    MACHINES=(m1 m2 m3)
    trap clean EXIT
    prepare
    echo "CPUs per machine $LIVE_CPUS, memory $LIVE_MEMORY" >>"$out/environment.txt"
    for machine in "${MACHINES[@]}"; do
        docker cp "$NCA_BIN" "$(ctr "$machine"):/usr/local/bin/nca"
        mx "$machine" sha256sum /usr/local/bin/nca >>"$out/environment.txt"
    done
    MX_TIMEOUT=240 nca_on m1 setup --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
        python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
    test -s "$KEY_FILE"
    MX_TIMEOUT=240 join_machine m2 m1 worker
    MX_TIMEOUT=240 join_machine m3 m1 worker
    three_active() {
        nca_on m1 machines | python3 -c 'import json,sys
items=json.load(sys.stdin)["items"]
sys.exit(len(items)!=3 or any(m["state"]!="active" for m in items))'
    }
    wait_until 180 "three active machines" three_active
    bash "$base/networking/prepare-image.sh"
    export PYTHONPATH="$driver/live-repeats:sdk/python/src"
    python3 - "$REGISTRY/live/python:3.11" <<'PY'
import http.client
import sys
import time
import vquo001 as q
from common import IPS
from nabedra_container_apps import Autoscale, Route

q.IMAGE = sys.argv[1]
q.main()
assert len(q.RESULTS) == 6 and all(item["in_bounds"] for item in q.RESULTS)

# The fake ingress now observes OverQuota. Read the actual HTTP status here.
c = q.CL
domain = "sleepy.example.test"
c.deploy(q.App("sleepy", image=q.IMAGE, command=["python", "-m", "http.server", "8080"],
               port=8080, health="/", labels={"account": "z"}, routes=[Route(domain, https=False)],
               reserved_cpu=.5, max_cpu=1, reserved_memory="128Mi", max_memory="1Gi",
               scale=Autoscale(min=0, max=1, scale_down_cooldown="12s"), stop_timeout="1s"))
q.wait_for(120, "sleepy ready", lambda: c.apps.status("sleepy").ready_pods == 1, every=.5)
def asleep():
    s = c.apps.status("sleepy")
    return s.desired_pods == s.running_pods == 0 and "sleeping" in (s.message or "")
q.wait_for(120, "sleepy asleep", asleep)
limit = c.quotas.set({"account": "z"}, pods=0)
q.say(f"sleepy ready then asleep, quota pods={limit.pods}")
def placements():
    return sum(e["data"].get("app_id") == "sleepy"
               for e in q.pages("/v3/events", {"types": "pod.scheduled"}))
before = placements()
http = http.client.HTTPConnection(IPS["m1"], 80, timeout=60)
http.request("GET", "/", headers={"Host": domain})
response = http.getresponse()
body = response.read(128).decode(errors="replace").strip()
http.close()
q.say(f"wake HTTP {response.status}, body {body!r}")
time.sleep(8)
after = placements()
s = c.apps.status("sleepy")
q.say(f"sleepy after 8 s, placements {before} -> {after}, running {s.running_pods}, desired {s.desired_pods}")
assert limit.pods == 0 and response.status == 503 and "quota" in body
assert before == after and s.running_pods == s.desired_pods == 0
PY
)
live_rc=$?
set -e
echo "live exit $live_rc" >>"$out/result.txt"

# Run the three existing tests once. Apply the original mutant only to a
# disposable archive and only after recording the unmodified binary's result.
temp=$(mktemp -d "$RUNNER_TEMP/quota.XXXXXXXX")
git archive HEAD daemon .cargo rust-toolchain.toml | tar -x -C "$temp"
patch=$PWD/$driver/VQUO-001/count-reserved-cpu.patch
cd "$temp"
export CARGO_PROFILE_TEST_DEBUG=0
compile() {
    cargo test --locked --manifest-path daemon/Cargo.toml --features integration-faults \
        --test v3_quota --no-run --message-format=json-render-diagnostics >"$temp/build.json"
    exe=$(python3 -c 'import json,sys
paths = [m["executable"] for m in map(json.loads, sys.stdin)
         if m.get("executable") and m["target"]["name"] == "v3_quota"]
assert len(paths) == 1
print(paths[0])' <"$temp/build.json")
    echo "$1 $(sha256sum "$exe" | cut -d' ' -f1)" >>"$out/environment.txt"
}
compile integration
test_rc=0
"$exe" --nocapture --test-threads=1 >"$out/integration.txt" 2>&1 || test_rc=$?
echo "integration exit $test_rc" >>"$out/result.txt"
git apply "$patch"
compile control
control_rc=0
"$exe" --nocapture --exact quota_bounds_what_a_group_holds >"$out/control.txt" 2>&1 || control_rc=$?
echo "control returned $control_rc" >>"$out/result.txt"
cat "$out/result.txt"
test "$control_rc" = 101
grep -F 'FAIL step 1: exactly 4 pods run (min 6, max 6, peak ever 6)' "$out/control.txt"
grep -F '3 passed; 0 failed' "$out/integration.txt"
test "$test_rc" = 0 && test "$live_rc" = 0
