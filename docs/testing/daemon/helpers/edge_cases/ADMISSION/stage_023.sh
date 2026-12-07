#!/usr/bin/env bash
# EDGE-023 live: slow-then-hung readiness with retries=1, timeout 5s > interval 2s; liveness retries=1
# restart; retries=0 refused. Writes $OUT/edge023-*.log
source "$HOME/wt/bbt-adm-scripts/live_common.sh"
O=$OUT/edge023
mkdir -p "$O"
load_py m1 m2 m3

SRV=$(base64 -w0 <<'PY'
import http.server, socketserver, time, threading, select
T = time.time
n = [0]
lk = threading.Lock()
def log(m): print(f"{T():.3f} {m}", flush=True)
class H(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    def log_message(self, *a): pass
    def do_GET(self):
        with lk:
            n[0] += 1
            k = n[0]
        log(f"OPEN {k}")
        conn = self.connection
        if k == 1:
            time.sleep(4)
            log(f"CLOSE {k} slow-answered")
            self.send_response(200); self.send_header('Content-Length', '2'); self.end_headers(); self.wfile.write(b'ok')
            return
        end = T() + 30
        why = 'hang-expired'
        while T() < end:
            r, _, _ = select.select([conn], [], [], 0.05)
            if r:
                try: d = conn.recv(1)
                except Exception: d = b''
                if not d:
                    why = 'client-closed'
                    break
        log(f"CLOSE {k} {why}")
class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
log("START")
S(('', 8080), H).serve_forever()
PY
)
WATCH=$(base64 -w0 <<'PY'
import socket, time
while True:
    try: a = sorted({x[4][0] for x in socket.getaddrinfo('probe.hc.internal', None, socket.AF_INET)})
    except Exception: a = []
    print(f"{time.time():.3f} {len(a)} {','.join(a)}", flush=True)
    time.sleep(0.25)
PY
)
cat >"$O/bp.json" <<EOF
{"apps": [{"name": "hc", "pods": [
  {"name": "probe", "image": "python:3.11-alpine", "replicas": 1, "ports": [8080],
   "command": ["python", "-u", "-c", "import base64;exec(base64.b64decode('$SRV'))"],
   "readiness": {"type": "http", "path": "/ready", "port": 8080, "interval": "2s", "timeout": "5s", "retries": 1}},
  {"name": "watch", "image": "python:3.11-alpine", "replicas": 1, "depends_on": ["probe"],
   "command": ["python", "-u", "-c", "import base64;exec(base64.b64decode('$WATCH'))"]},
  {"name": "lv", "image": "busybox:stable", "replicas": 1,
   "command": ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"],
   "liveness": {"type": "exec", "command": ["sh", "-c", "if [ -f /tmp/fail ]; then rm -f /tmp/fail; exit 1; fi"], "interval": "2s", "timeout": "2s", "retries": 1}}
]}]}
EOF
mx m1 sh -c 'cat > /tmp/hc.json' <"$O/bp.json"
echo "apply: $(nca_on m1 blueprint apply /tmp/hc.json 2>&1 | head -c 300)" | tee "$O/apply.txt"
# The probe pod's own check is held by the instance becoming Ready after its 4 s first answer.
wait_until 120 "probe running" pod_count_is hc probe 1
wait_until 120 "watch running" pod_count_is hc watch 1
wait_until 120 "lv running" pod_count_is hc lv 1
read -r PM PC < <(find_ctr hc probe 0)
read -r WM WC < <(find_ctr hc watch 0)
read -r LM LC < <(find_ctr hc lv 0)
echo "probe $PM $PC watch $WM $WC lv $LM $LC" | tee "$O/containers.txt"
# Let the first slow check finish and the hang run for 70 s.
sleep 70
mx "$PM" docker logs "$PC" >"$O/probe.log" 2>&1
mx "$WM" docker logs "$WC" >"$O/watch.log" 2>&1
echo "--- probe.log head"; head -30 "$O/probe.log"
# instance state samples
echo "--- instance status now:"; nca_on m1 pod get hc/probe 2>&1 | head -c 800

# Liveness: one failing check restarts exactly once
echo "--- liveness"
mx "$LM" docker ps -a --filter "label=nca.alloc=hc/lv/0" --format '{{.ID}} {{.CreatedAt}} {{.Status}}' >"$O/lv-before.txt"
mx "$LM" docker inspect -f '{{.Id}} {{.State.StartedAt}} rc={{.RestartCount}}' "$LC" >>"$O/lv-before.txt"
T0=$(now)
mx "$LM" docker exec "$LC" touch /tmp/fail
echo "touch at $T0" >"$O/lv-run.txt"
for i in $(seq 1 40); do
	mx "$LM" docker ps -a --filter "label=nca.alloc=hc/lv/0" --format "$(now) {{.ID}} {{.Names}} {{.Status}}" >>"$O/lv-run.txt" 2>&1
	sleep 0.5
done
mx "$LM" docker inspect -f '{{.Id}} {{.State.StartedAt}} rc={{.RestartCount}}' "$(mx "$LM" docker ps -q --filter "label=nca.alloc=hc/lv/0" | head -1)" >>"$O/lv-after.txt"
cat "$O/lv-before.txt" "$O/lv-after.txt"
sort -u -k2,2 "$O/lv-run.txt" | head -5

# retries=0 refused
echo "--- retries=0"
cat >"$O/zero.json" <<'EOF'
{"apps": [{"name": "zr", "pods": [{"name": "p", "image": "busybox:stable", "replicas": 0,
  "readiness": {"type": "tcp", "port": 80, "interval": "2s", "timeout": "1s", "retries": 0}}]}]}
EOF
mx m1 sh -c 'cat > /tmp/zero.json' <"$O/zero.json"
nca_on m1 blueprint apply /tmp/zero.json >"$O/zero-apply.txt" 2>&1; echo "apply exit=$?" | tee -a "$O/zero-apply.txt"
nca_on m1 blueprint plan /tmp/zero.json >"$O/zero-plan.txt" 2>&1; echo "plan exit=$?" | tee -a "$O/zero-plan.txt"
cat "$O/zero-apply.txt" "$O/zero-plan.txt" | head -20
