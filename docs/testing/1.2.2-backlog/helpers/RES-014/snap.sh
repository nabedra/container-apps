#!/usr/bin/env bash
# RES-014: one snapshot of the three machines' engines. Usage: snap.sh OUT_DIR LABEL   (needs LIVE_PREFIX)
# Writes OUT_DIR/snap-LABEL-<m>.txt with sections: time; images (id, tags, size); image details (id, repo digests);
# dangling images; containers (id, name, image id, state, started, finished, restart count, labels); layer counts.
set -uo pipefail
out=$1; label=$2
for m in m1 m2 m3; do
  c=$LIVE_PREFIX-$m
  {
    echo "## time $(date +%s.%N)"
    echo "## images (-a, no-trunc): ID|repository:tag|size"
    docker exec "$c" docker images -a --no-trunc --format '{{.ID}}|{{.Repository}}:{{.Tag}}|{{.Size}}'
    echo "## image details: ID|repo digests|repo tags"
    docker exec "$c" sh -c 'for i in $(docker images -aq --no-trunc); do docker image inspect "$i" --format "{{.Id}}|{{.RepoDigests}}|{{.RepoTags}}"; done'
    echo "## dangling images (no repository, no tag): ID"
    docker exec "$c" docker images -a --no-trunc -q -f dangling=true
    echo "## containers: ID|name|image id|state|started|finished|exit|restarts|nca.alloc|nca.op"
    docker exec "$c" sh -c 'for i in $(docker ps -aq --no-trunc); do docker inspect "$i" --format "{{.Id}}|{{.Name}}|{{.Image}}|{{.State.Status}}|{{.State.StartedAt}}|{{.State.FinishedAt}}|{{.State.ExitCode}}|{{.RestartCount}}|{{index .Config.Labels \"nca.alloc\"}}|{{index .Config.Labels \"nca.op\"}}"; done'
    echo "## layers: layerdb entries, overlay2 directories, image content entries"
    docker exec "$c" sh -c 'ls /var/lib/docker/image/overlay2/layerdb/sha256 | wc -l; ls /var/lib/docker/overlay2 | wc -l; ls /var/lib/docker/image/overlay2/imagedb/content/sha256 | wc -l'
    echo "## docker system df"
    docker exec "$c" docker system df
  } >"$out/snap-$label-$m.txt" 2>&1
done
