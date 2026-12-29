# VBOX-001 · PARTIAL_PASS

On 2026-12-29 all 120 starts returned the expected unique marker as root
at `46e0a0fa09eb114663b0cc013a6116b4f677f8db`. Both groups met the
one-second limit. The delayed image control is inconclusive.

[Commands and fixture](../../helpers/VBOX-001/README.md) ·
[Samples, boot IDs and hashes](assets/VBOX-001/run.txt) ·
[Runner result](assets/VBOX-001/done.json) ·
[EC2 and cleanup](assets/VBOX-001/ec2.json)

| Group | Replies | One-minute load | p95 rank | p95 | Maximum |
| --- | ---: | ---: | ---: | ---: | ---: |
| Sequential, removed after each | 100/100 | 4.66 | 95 | 471.137 ms | 560.873 ms |
| Concurrent, requests within 3.393 ms | 20/20 | 2.68 | 19 | 938.441 ms | 938.586 ms |

The Python SDK timed each create call through the first command reply
over HTTPS. The controller had the signed default Ubuntu disk cached
and LinuxNet policy installed. All guest boot IDs differed from each
other and the host. Output from batch 4 and 18 interleaved in the log.
The two reply times were 933.481 and 934.675 ms. The check ranked the
returned values in memory independently of the printed lines.

The first guest in each group ran Ubuntu 24.04 with systemd as PID 1.
Root enabled and started a service that wrote a marker. Each guest
initialized a Git repository, ran Python and Node, rendered 42 in headless
Chromium, printed the Docker hello-world greeting from a loaded image
and produced the marker scheduled in cron.

**Control still open.** Docker did not have the requested image locally.
Create returned HTTP 409 `conflict` after 88.344 ms. The registry recorded
no delayed layer delivery and there was no command result. The runner
reported failure. The captured status alone cannot distinguish a registry
fixture error from a product refusal. A future control needs a verified
registry, a trace of manifest and layer requests, and a successful command
after the two-second delay. No rerun was made. The shared converter fix
and this measurement used the two attempts.

One on-demand m8i.8xlarge in us-east-1 provided nested KVM, 32 logical
CPUs and 128 GiB RAM. Each VM requested one CPU, 3 GiB RAM and an 8 GiB
disk on a 210 GiB XFS volume. The host ran Ubuntu 26.04, Linux
7.0.0-1021-aws, systemd 259 and Docker 29.1.3. The optimized controller
used the VBOX-024 private release trust root. Its SHA-256 was
`a51569594c87b16ff63aa04bf2dc8044b88222c94f1a5c4864ba37a0515ea99a`.
The runner reported five minutes and $0.19 against a 30-minute cap.
EC2 confirmed termination. No run volumes or temporary S3 objects remained.
