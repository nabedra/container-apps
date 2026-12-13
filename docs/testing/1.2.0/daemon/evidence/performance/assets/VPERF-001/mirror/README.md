# VPERF-001 offline ingress mirror

The 1.1 daemon pulls its ingress images at startup even when the image layers are already cached. On the offline fixture, those pulls timed out against Docker Hub. The fixture's `mirror` action publishes the cached manifests to the existing registry and sets `http://172.31.237.29:5000` as the Docker Hub mirror on all four nested Docker engines. The registry and each test machine are attached only to the internal `nca-v3batch-net` bridge. [Fixture helper](../../../../../helpers/performance/VPERF-001/fixture.sh)

## Verification on 2026-12-12 UTC

At 17:23:53, all four nested engines reported the configured mirror. The local registry logged an HTTP 200 manifest `HEAD` for each canonical Docker Hub pull on m1 and m2. Both engines retained the image IDs from the original cached images.

| Image | Manifest digest from local registry | Image ID on m1 and m2 |
|---|---|---|
| `docker.io/library/caddy:2.10.2` | `sha256:b7c239fee65c44ac1dccfa76f88253f87e4d7a8ca27b92e419c86a967ecff171` | `sha256:aac61abc4024c323602ccb9ee38bd68b147601f518626b2a055e06944e01c510` |
| `docker.io/coredns/coredns:1.13.1` | `sha256:246e7333fde10251c693b68f13d21d6d64c7dbad866bbfa11bd49315e3f725a7` | `sha256:aa5e3ebc0dfed0566805186b9e47110d8f9122291d8bad1497e78873ad291139` |

Enrollment started at 17:24:17 with NCA 1.1.0, binary SHA-256 `93473f948270800860438c69840cbc844707b45c33c290805c5b3d830b59721f`. It reached four active machines and three voters. The registry logged the following requests during startup.

| UTC | Source | Request | HTTP |
|---|---|---|---|
| 17:24:21.464 | m1 (`172.31.237.11`) | `HEAD /v2/coredns/coredns/manifests/1.13.1` | 200 |
| 17:24:21.751 | m1 (`172.31.237.11`) | `HEAD /v2/library/caddy/manifests/2.10.2` | 200 |
| 17:24:22.560 | m2 (`172.31.237.12`) | `HEAD /v2/coredns/coredns/manifests/1.13.1` | 200 |
| 17:24:22.799 | m2 (`172.31.237.12`) | `HEAD /v2/library/caddy/manifests/2.10.2` | 200 |

By 17:24:29, `nca-caddy` and `nca-caddy-dns` were running with the same image IDs on both ingress machines. Caddy returned HTTP 200 from `http://127.0.0.1:2019/config/`. CoreDNS at `127.0.0.1:2053` returned `127.0.0.1` for the generated upstream sentinel on each machine.

At 17:24:49, `reset` had purged the cluster configuration, daemon state, API key and inner containers. All four machines and the internal registry remained available for timing, with the mirror settings retained.

The first configuration attempt exposed a race between reading and truncating m1's Docker configuration. The matching m2 configuration restored m1, and both `prepare` and `mirror` now read and validate the JSON before replacing it.

## Reproduce

Run in WSL from the repository root with the cached images and the 1.1 binary. Run `prepare` for a fresh fixture, or start with an existing reset fixture.

```bash
suite=docs/testing/1.2.0/daemon/helpers/performance/VPERF-001
baseline=/tmp/nca-v3batch-build.s2NN5wJo/nca-1.1
bash "$suite/fixture.sh" prepare
bash "$suite/fixture.sh" mirror
since=$(date -u +%FT%T.%NZ)
for machine in m1 m2; do
    for image in docker.io/library/caddy:2.10.2 docker.io/coredns/coredns:1.13.1; do
        docker exec "nca-v3batch-$machine" docker pull "$image"
        docker exec "nca-v3batch-$machine" docker image inspect --format '{{.Id}}' "$image"
    done
done
NCA_BIN=$baseline bash "$suite/fixture.sh" enroll
for machine in m1 m2; do
    node=nca-v3batch-$machine
    docker exec "$node" docker inspect --format '{{.Name}} {{.State.Running}} {{.Image}}' nca-caddy nca-caddy-dns
    docker exec "$node" curl -fsSo /dev/null -w 'Caddy admin HTTP %{http_code}\n' http://127.0.0.1:2019/config/
    sentinel=$(docker exec "$node" awk '$1 == "127.0.0.1" {print $2; exit}' /var/lib/nca/caddy/upstreams/hosts)
    docker exec "$node" docker run --pull=never --rm --network host busybox:stable nslookup -type=A "$sentinel" 127.0.0.1:2053
done
docker logs --since "$since" nca-v3batch-registry 2>&1 | grep '/manifests/'
bash "$suite/fixture.sh" reset
```
