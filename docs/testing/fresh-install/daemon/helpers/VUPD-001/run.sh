source "$(dirname "$0")/env.sh"
test "$(git rev-parse HEAD)" = "$(cat "$HOME/build/ref")"
test -z "$(git status --porcelain --untracked-files=no)"
docker image inspect nca-live-machine:1 python:3.11-slim-bookworm registry:2.8.3 busybox:stable >/dev/null
test -z "$(docker ps -a --filter name="$FIX_PREFIX" -q)"
test -z "$(docker network ls --filter name="$FIX_PREFIX" -q)"
test -z "$(docker volume ls --filter name="$FIX_PREFIX" -q)"
docker network ls -q | xargs -r docker network inspect --format '{{range .IPAM.Config}}{{println .Subnet}}{{end}}' | python3 -c 'import sys,ipaddress as ip; assert not any(ip.ip_network(x.strip()).overlaps(ip.ip_network(sys.argv[1])) for x in sys.stdin if x.strip())' "$FIX_SUBNET.0/24"
mkdir "$RECORD_OUT"
cat > "$HOME/nca127/bin/clusters" <<'EOF'
#!/bin/bash
docker ps --format '{{.Names}}' | grep -c -- '-m1$' || :
EOF
cat > "$HOME/nca127/bin/quiet" <<'EOF'
#!/bin/bash
until awk '{exit !($1 < 8)}' /proc/loadavg && [ "$("$HOME/nca127/bin/clusters")" -lt 8 ]; do sleep 15; done
EOF
chmod 700 "$HOME/nca127/bin/"*
test ! -e docs/testing/1.2.6/daemon/.vupd-to127
dir=$(python3 -B "$SHARED/vupd.py" VUPD-001 to127)
python3 - "$dir" <<'PY'
from pathlib import Path
import sys
d=Path(sys.argv[1])
p=d/"VUPD-001/final/run.sh"
s=p.read_text()
a,b=s.index("laptop() {"),s.index("sample_load() {")
p.write_text(s[:a]+'laptop() { date; uptime; docker ps -q | wc -l; }\n'+s[b:])
p=d/"shared/final/cluster.sh"
s=p.read_text().replace('source "$ROOT/docs/testing/1.2.0/daemon/helpers/shared/live.sh"','source "$SHARED/live-local.sh"')
p.write_text(s)
s=Path("docs/testing/1.2.0/daemon/helpers/shared/live.sh").read_text()
s=s.replace('ROOT=$(cd "$HELPERS/../../../../../.." && pwd)','ROOT=$(cd "$HELPERS/../../../../../../.." && pwd)')
s=s.replace('    printf \'%s\\n\' "$repository" >"$WORK/registry-push-ref"','    if docker image inspect "$repository" >/dev/null 2>&1; then return 1; fi\n    printf \'%s\\n\' "$repository" >"$WORK/registry-push-ref"')
assert 'if docker image inspect "$repository"' in s
(d/"shared/final/live-local.sh").write_text(s)
PY
trap 'bash "$dir/shared/final/cluster.sh" down >"$RECORD_OUT/cleanup.txt" 2>&1 || :' EXIT
bash "$dir/VUPD-001/aws.sh" >"$RECORD_OUT/check.log" 2>&1
sha256sum "$HOME/nca127/rel/updF/"{A,B} "$HOME/nca127/rel/f-u1/A-control" | awk '{n=split($2,a,"/");print $1,a[n]}'
