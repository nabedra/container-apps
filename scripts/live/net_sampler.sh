#!/bin/bash
# Runs inside a machine container: every 100 ms records the WireGuard peers, nft tables, the
# overlay authorization set, the routes on nca-wg and the Caddy upstreams; prints a line when any
# of them changes. Stops when /root/sample.stop exists.
rm -f /root/sample.stop
last=""
lasths=""
while [ ! -e /root/sample.stop ]; do
	ts=$(date +%s%3N)
	peers=$(wg show nca-wg dump 2>/dev/null | tail -n +2 | awk '{print substr($1,1,6) "=" $4}' | sort | tr '\n' ' ')
	hs=$(wg show nca-wg dump 2>/dev/null | tail -n +2 | awk '{print substr($1,1,6) "@" $5}' | sort | tr '\n' ' ')
	tables=$(nft list tables 2>/dev/null | awk '{print $3}' | sort | tr '\n' ' ')
	auth=$(nft list set inet nca_overlay_auth permitted 2>/dev/null | tr '\n' ' ' | grep -o 'elements = {[^}]*}' | sed -E 's/ (timeout|expires) [0-9a-z]+//g; s/elements = //' | tr -s ' ')
	[ -n "$auth" ] || auth=$(nft list set inet nca_overlay_auth permitted >/dev/null 2>&1 && echo "EMPTY" || echo "NOTABLE")
	routes=$(ip -4 route show dev nca-wg 2>/dev/null | awk '{print $1}' | sort | tr '\n' ' ')
	ups=$(curl -s -m 1 127.0.0.1:2019/config/apps/http/servers/nca_http/routes 2>/dev/null | grep -oE '"host":\["[a-z0-9]+|"dial":"[0-9.]+|no ready upstream' | sed -E 's/"host":\["//; s/"dial":"/>/; s/no ready upstream/>NONE/' | tr -d '\n')
	st="peers[$peers] tables[$tables] auth[$auth] routes[$routes] caddy[$ups]"
	if [ "$st" != "$last" ]; then
		echo "$ts $st"
		last=$st
	fi
	if [ "$hs" != "$lasths" ]; then
		echo "$ts handshakes[$hs]"
		lasths=$hs
	fi
	sleep 0.1
done
