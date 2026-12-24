# VAWS-004 — BLOCKED

First counted attempt on 24 December 2026. Product and check commit
`08020760125db7b76626bce822d9e1593b94384d`. The AWS harness at `7dd29dcde`
used one `m7i.xlarge` test host with four CPUs and 15 GB of RAM. The host
reported failure after 67 seconds and was terminated. No workers ran.

All five binaries downloaded successfully. The fixture checked the versions
and signed releases for old, r1, r2 and control. SHA-256 values follow.

| Build | Downloaded binary | Binary in signed release |
| --- | --- | --- |
| Plain product | `991c11c3f9c7af5b35ac34ef2a9123bd83f2cd2c46ab431ecd0ddc8b07e43618` | — |
| Old, 1.2.5 at `5deee38c` | `963fdb31d44f769350f47ca3b09485e07d525cefb509152490ffa4e54580485a` | `6d41ac9f2d5dd3cafe251f844faf5430fe5a3ff714c802c8a3fcae07d423a2ca` |
| r1, 1.2.6 | `367fe25c16f8c4ee7f263ed846d9bf0ace97b75be6016f51d05ce4a7066e829f` | `661ad32ebf8d015c9ffd7ecda79937114cd7afd12d3068a49d72aa88ab6605fc` |
| r2, 1.2.7 | `471003798311c6838a1e48865b9801851ace0fd32034c60693691030e5c57220` | `aa9c89c5cb4c11762a39f7f174dd69516b24a4937d227dbafa6aed8485adb98b` |
| Control, 1.2.7 | `13962ef14493c70807116f88912c66d6a0dcac63459cf3edd387e9c2b80b7be6` | `f19ad2f38918699a092e329613d7f8fd1784f4b76bca120f8cfd69d84ee15249` |

The first `holds` invocation in [aws.sh](../../helpers/VAWS-004/aws.sh)
ran `images.py digests`. On line 79 it requested the pinned base image's
configuration blob. The request on line 57 followed a redirect and returned
HTTP 400. With no computed digest to compare, `holds` reported a stale patch.
The failure occurred before the cluster started. Sentences 1–8 and the negative
control remain unobserved, including signature verification by the controllers.

One attempt remains. Before running it, verify that the fixture can read the
pinned base image configuration and layer from a cold cache on the test host,
and let the digest check report download failures directly.

```bash
AWS_PROFILE=nca-test scripts/aws/check run VAWS-004 --ref 08020760125db7b76626bce822d9e1593b94384d
```
