#!/usr/bin/env bash
# SEC-022: the help text of every `nca secret` subcommand (and of the removed `rotate`), from the CLI of this host.
set -u
mkdir -p "$W/out"
for sub in "" set rotate list get remove; do
	f=$W/out/help-secret${sub:+-$sub}.txt
	{ echo "\$ nca secret${sub:+ $sub} --help"; "$NCA_HOST_BIN" secret $sub --help 2>&1; echo "exit $?"; } >"$f"
done
{ echo '$ nca secret rotate NAME --value-stdin'; echo | "$NCA_HOST_BIN" secret rotate sec022-x --value-stdin 2>&1; echo "exit $?"; } >"$W/out/rotate-attempt.txt"
