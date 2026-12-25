#!/bin/bash
# Runs only on a dedicated NAT instance. One ENI carries both directions.
set -euo pipefail
test "$#" -gt 0
wan=$(ip -4 route show default | awk 'NR==1 {for(i=1;i<NF;i++) if($i=="dev") print $(i+1)}')
test -n "$wan"

# Keep the old rules until each table is complete. Restrict destinations before
# accepting established packets so even a forged connection cannot reach IMDS.
{
    echo '*filter'
    echo ':INPUT ACCEPT [0:0]'
    echo ':OUTPUT ACCEPT [0:0]'
    echo ':FORWARD DROP [0:0]'
    echo '-A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT'
    echo '-A FORWARD -d 169.254.0.0/16 -j DROP'
    echo '-A FORWARD -m conntrack --ctstate INVALID -j DROP'
    for cidr in "$@"; do
        # The SG allows the worker CIDRs for transit only.
        echo "-A INPUT -s $cidr -j DROP"
        echo "-A FORWARD -o $wan -s $cidr -m conntrack --ctstate NEW,ESTABLISHED,RELATED -j ACCEPT"
        echo "-A FORWARD -d $cidr -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT"
    done
    echo COMMIT
    echo '*nat'
    echo ':POSTROUTING ACCEPT [0:0]'
    for cidr in "$@"; do
        echo "-A POSTROUTING -o $wan -s $cidr -j MASQUERADE"
    done
    echo COMMIT
} | iptables-restore -w
sysctl -qw net.ipv4.ip_forward=1
sysctl -qw net.ipv4.conf.all.send_redirects=0 "net.ipv4.conf.$wan.send_redirects=0"
