#!/usr/bin/env bash
# EDGE-024 live: unsatisfiable volume resize. Both routes: POST ...:resize and the SDK's
# conditional PUT (VolumeHandle.resize -> PUT /v1/apps/APP/volumes/NAME with If-Match).
source "$HOME/wt/bbt-adm-scripts/live_common.sh"
O=$OUT/edge024
mkdir -p "$O"
API="python3 $HOME/wt/bbt-adm-scripts/api.py"
export NCA_TOKEN=$(cat "$OUT/admin.token") NCA_CA=$OUT/ca.pem

bp() { # APP SCOPE
	cat <<EOF
{"apps": [{"name": "$1",
 "volumes": [{"name": "disk", "type": "persistent", "scope": "$2", "size": "100Mi"}],
 "pods": [{"name": "v", "image": "busybox:stable", "replicas": 1,
   "mounts": [{"volume": "disk", "path": "/data"}],
   "command": ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"],
   "resources": {"cpu": 0.1, "memory": "32Mi"}}]}]}
EOF
}

vol_size() { $API GET "/v1/apps/$1/volumes/disk" | tail -n +2 | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("spec",d).get("size"))'; }

put_size() { # APP SIZE : SDK-style conditional PUT
	local app=$1 size=$2 etag spec
	read -r etag < <($API GET "/v1/apps/$app/volumes/disk" | head -1 | sed 's/.*etag=//')
	spec=$($API GET "/v1/apps/$app/volumes/disk" | tail -n +2 | python3 -c "import sys,json; d=json.load(sys.stdin); s=d.get('spec',d); s['size']='$size'; print(json.dumps(s))")
	$API PUT "/v1/apps/$app/volumes/disk" "$spec" --if-match "$etag" | head -3 | cut -c1-300
}

run_app() { # APP SCOPE LABEL
	local app=$1 scope=$2 label=$3 M C free big sha0 sha cid0 cid
	mx m1 sh -c "cat > /tmp/$app.json" < <(bp "$app" "$scope")
	nca_on m1 blueprint apply "/tmp/$app.json" >"$O/$label-apply.txt" 2>&1
	wait_until 180 "$app/v running" pod_count_is "$app" v 1 || { echo "pod not running" | tee -a "$O/$label.txt"; return; }
	read -r M C < <(find_ctr "$app" v 0)
	mx "$M" docker exec "$C" sh -c 'dd if=/dev/urandom of=/data/blob bs=1M count=60 2>/dev/null; sync; sha256sum /data/blob' >"$O/$label-sha0.txt"
	free=$(mx "$M" df -B1 --output=avail /var/lib/nca | tail -1 | tr -d ' ')
	big=$((free + 1073741824))
	cid0=$C
	{
		echo "label=$label machine=$M container=$C free_bytes=$free big=$big"
		echo "sha0 $(cat $O/$label-sha0.txt)"
		echo "size0 $(vol_size $app)"
	} | tee "$O/$label.txt"
	for attempt in "action 50Mi" "action $big" "put 50Mi" "put $big" "action 200Mi" "put 300Mi"; do
		set -- $attempt
		echo "--- $label: $1 $2" | tee -a "$O/$label.txt"
		if [ "$1" = action ]; then
			$API POST "/v1/apps/$app/volumes/disk:resize" "{\"size\":\"$2\"}" | head -3 | cut -c1-300 | tee -a "$O/$label.txt"
		else
			put_size "$app" "$2" | tee -a "$O/$label.txt"
		fi
		echo "size_after $(vol_size $app)" | tee -a "$O/$label.txt"
		cid=$(find_ctr "$app" v 0 | awk '{print $2}')
		echo "container_same=$([ "$cid" = "$cid0" ] && echo yes || echo NO:$cid) sha=$(mx "$M" docker exec "$cid" sha256sum /data/blob 2>&1 | head -c 70)" | tee -a "$O/$label.txt"
		# put the volume back to 100Mi when a refused-by-spec change was accepted
		case "$1 $2" in
		"put 50Mi" | "put $big") [ "$(vol_size $app)" != "100Mi" ] && { put_size "$app" 100Mi >/dev/null; echo "(reset to 100Mi: $(vol_size $app))" | tee -a "$O/$label.txt"; } ;;
		esac
	done
}

run_app vpod pod pod-running
run_app vapp app app-running

# scaled to 0: pod-scoped volume, refuse attempts with no instance running
echo "=== scaled to 0" | tee "$O/scaled0.txt"
nca_on m1 blueprint apply /tmp/vpod.json >/dev/null 2>&1
$API POST "/v1/apps/vpod/pods/v:scale" '{"replicas":0}' | head -2 | tee -a "$O/scaled0.txt"
sleep 8
M=$(awk -F'[ =]' '/machine=/{print $4}' "$O/pod-running.txt" | head -1)
echo "files: $(mx "$M" find /var/lib/nca -name blob 2>/dev/null | head -3 | tr '\n' ' ')" | tee -a "$O/scaled0.txt"
cur=$(vol_size vpod)
echo "size now $cur" | tee -a "$O/scaled0.txt"
[ "$cur" != "300Mi" ] && put_size vpod 300Mi >/dev/null
free=$(mx "$M" df -B1 --output=avail /var/lib/nca | tail -1 | tr -d ' ')
for attempt in "action 50Mi" "action $((free + 1073741824))" "put 50Mi" "put $((free + 1073741824))"; do
	set -- $attempt
	echo "--- scaled0: $1 $2" | tee -a "$O/scaled0.txt"
	if [ "$1" = action ]; then
		$API POST "/v1/apps/vpod/volumes/disk:resize" "{\"size\":\"$2\"}" | head -3 | cut -c1-300 | tee -a "$O/scaled0.txt"
	else
		put_size vpod "$2" | tee -a "$O/scaled0.txt"
	fi
	echo "size_after $(vol_size vpod)" | tee -a "$O/scaled0.txt"
	f=$(mx "$M" find /var/lib/nca -name blob 2>/dev/null | head -1)
	echo "blob_sha $(mx "$M" sha256sum "$f" 2>&1 | head -c 70)" | tee -a "$O/scaled0.txt"
	[ "$(vol_size vpod)" != "300Mi" ] && put_size vpod 300Mi >/dev/null
done
