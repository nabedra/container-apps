#!/bin/sh
# The pod of FT-202: busybox httpd that serves $BODY on / and the health CGI.
trap 'exit 0' TERM INT
cut -d. -f1 /proc/uptime >/tmp/started
printf '%s' "$BODY" >/www/index.html
httpd -f -p 8080 -h /www &
wait $!
