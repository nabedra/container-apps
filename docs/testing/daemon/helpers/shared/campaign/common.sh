#!/usr/bin/env bash
# Sourced by the campaign scripts: paths, the refusals (dirty tree, low disk) and small helpers.
# shellcheck shell=bash

CAMPAIGN_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$CAMPAIGN_DIR/../../../../../.." && pwd)
CG="${NCA_CG:-$HOME/nca110/bin/cg}"
MIN_FREE_GB="${NCA_CAMPAIGN_MIN_FREE_GB:-40}"

die() {
	echo "campaign: $*" >&2
	exit 2
}

# The exact command line of the calling script, shell-quoted, for run.json.
command_line() {
	printf '%q ' "$@"
}

# Refuses a dirty working tree (also untracked files). NCA_CAMPAIGN_ALLOW_DIRTY=1 is for working
# on the runner itself: every row then carries "+dirty" after the commit.
require_clean_tree() {
	local dirty
	dirty=$(git -C "$REPO" status --porcelain)
	if [ -n "$dirty" ]; then
		if [ "${NCA_CAMPAIGN_ALLOW_DIRTY:-0}" = 1 ]; then
			echo "campaign: WARNING: dirty tree allowed by NCA_CAMPAIGN_ALLOW_DIRTY=1; rows get '+dirty'" >&2
			return 0
		fi
		echo "$dirty" | head -10 >&2
		die "the working tree of $REPO is dirty; commit or stash first (refusing to run)"
	fi
}

# Refuses when the host disk (the Windows drive under /mnt/c, as cg does) or the disk of the
# out-dir has less than MIN_FREE_GB free.
require_disk() {
	local out=$1 d free
	for d in /mnt/c "$out"; do
		[ -d "$d" ] || continue
		free=$(df -BG --output=avail "$d" | tail -1 | tr -dc '0-9')
		if [ -n "$free" ] && [ "$free" -lt "$MIN_FREE_GB" ]; then
			die "only ${free} GB free on the disk of $d (need $MIN_FREE_GB); refusing to run"
		fi
	done
}

# The out-dir must be outside the repository (logs are large and would make the tree dirty).
require_out_outside_repo() {
	case "$1/" in
	"$REPO"/*) die "the out-dir $1 is inside the repository; use a directory outside it" ;;
	esac
}

abs_dir() {
	mkdir -p "$1" && (cd "$1" && pwd)
}
