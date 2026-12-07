#!/usr/bin/env bash
# recreate m4 m5 as fresh uninitialised machines
source "$HOME/wt/bbt-gap-live/.agent/common.sh"
for m in m4 m5; do docker rm -f $(ctr $m) >/dev/null 2>&1; docker volume rm $(ctr $m)-docker >/dev/null 2>&1; done
$REPO/.agent/prov.sh "m4 m5"
