#!/bin/sh
# The pod of COR-211: busybox httpd with the health CGI. It exits at once on SIGTERM.
trap 'exit 0' TERM INT
rm -f /tmp/said
cut -d' ' -f1 /proc/uptime >/tmp/started
httpd -f -p 8080 -h /www &
wait $!
