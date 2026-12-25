#!/bin/bash
set -euo pipefail
cat >/usr/local/sbin/nca-nat <<'RULES'
@RULES@
RULES
cat >/usr/local/sbin/nca-counters <<'PYTHON'
@COUNTERS@
PYTHON
cat >/etc/systemd/system/nca-nat.service <<'SERVICE'
[Unit]
After=network-online.target
Wants=network-online.target
[Service]
ExecStartPre=/bin/bash /usr/local/sbin/nca-nat @CIDRS@
ExecStart=/usr/bin/python3 -I /usr/local/sbin/nca-counters
Restart=always
RestartSec=10
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/run
ProtectHome=yes
PrivateTmp=yes
CapabilityBoundingSet=CAP_NET_ADMIN CAP_NET_RAW
[Install]
WantedBy=multi-user.target
SERVICE
if ! command -v iptables-save >/dev/null; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get -o Acquire::Retries=3 update
    apt-get -o Acquire::Retries=3 install -y iptables
fi
systemctl daemon-reload
systemctl enable --now nca-nat
