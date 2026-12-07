# PYCOR-001

## Code and performance review

- Verdict: PASS
- Source: `transport.py#_parse_endpoint and Transport.request; cluster.py#Cluster.connect`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The installed SDK at `5520195` returned the `nca cluster status` ID with the live voter first, second or third, a stopped voter and a deliberately unresolvable name. Three stopped voters gave `TransportError`, and a revoked token gave `AuthenticationError` during connect. In a separate scratch build that only attempts the first candidate, position one worked and positions two and three failed. TLS rejection before connect is also verified by PYSEC-001. [Three-voter run and exact measurements](https://github.com/nabedra/container-apps/actions/runs/47735960649).
- Outstanding: none
- Performance: The live success cases took 5.83 ms, 5.54 ms and 12.60 ms. Three stopped daemons refused the connection in 1.15 ms, under the 95-second bound.
