#!/usr/bin/env bash
# The workflow also calls this entry point on tags predating sandboxes.
exec bash "$(dirname "$0")/publish_image.sh" aws "$1"
