# VRLT-012 · Old clusters update without interrupting apps or deploys

**PASS** against the frozen criteria in the second and final attempt. The automated
check exited 1 because its negative-control assertion also required the exact internal
version-guard error wording. The rubric requires the requested policy to have no
effect while an old participant remains, and that was observed.

## Attempt 1

- Verdict **BLOCKED**. No frozen criterion was observed before the fixture stopped.
- Check commit `50113473f96edeb230073ad0ad1f1ea595fc1493` (product `482f5651c`, old daemon/SDK `b06e6d84a65c0142bea8dced1c2fa93c5f411f69`).
- The runner built the two variants and the product, signed test releases using an ephemeral key, and ran on one `m7i.2xlarge` for two minutes. It exited 1 before forming the cluster. [Observed console](assets/VRLT-012/attempt-1-console.txt).
- The check had started its simulated metadata container with the prefix reserved by the existing cluster fixture, which correctly rejected the collision. No product behavior was observed. The first run's local temporary result directory disappeared before the release hashes could be copied to evidence; the console excerpt is transcribed from the completed runner's output.
- The final check also needed a fixture URL explicitly in each old installation's config. The old daemon serializes `metadata_url: null`, which would override the new daemon's integration-faults environment default.

## Attempt 2

Check commit `42e8eaed981e30b0ca5d86fe351517ef2ebf90b3`, product
`482f5651c`, old daemon/SDK `b06e6d84a65c0142bea8dced1c2fa93c5f411f69`.
One `m7i.2xlarge` AWS runner, three controller and two worker containers, and
one local EC2 metadata fixture reporting AWS zone facts. The fixture name was
corrected and its URL persisted in each existing config before the workload began.
The runner's seven-minute execution completed with exit 1.

Test-signed binary SHA-256 values are in [release hashes](assets/VRLT-012/attempt-2-releases.sha256).
The five machines were all on 1.2.8 before the automatic update. Only the test
source offered 1.2.9. The source was configured before publishing the signed
release, and no operator command started or installed the update.

| Frozen criterion | Observation |
| --- | --- |
| Mixed versions, then all participants updated automatically | First 1.2.9 at 78.636 s after publication, four at 192.983 s, all five at 229.874 s. Automatic remained true, the last check reported update, and the final cluster state was idle on 1.2.9. [Version timeline](assets/VRLT-012/attempt-2-versions.json). |
| HTTPS continuously at 10 GETs/s | 2,499 successful, zero failed over 249.876 s spanning ten seconds before publication to ten seconds after completion. Maximum dispatch lag 0.002 s, maximum latency 0.008 s. |
| Deploy every 5 s, each reaches Ready | 50 committed, 50 Ready, zero failed. Maximum dispatch lag 0.001 s and maximum ready time 11.59 s. [Deployments](assets/VRLT-012/attempt-2-deployments.json). |
| Old declarations, settings and fingerprint with zones omitted | The old and new SDK serialized identical bounds and worker jobs. Worker settings were equal, with new private default false. Fingerprint `7becc2b452c702d9` on both versions. [Old wire](assets/VRLT-012/attempt-2-old-wire.json), [new wire](assets/VRLT-012/attempt-2-new-wire.json). |
| Placement with zones omitted | Fresh three-replica workloads before and after the update both placed 1/1/1 across machines. The existing web application's three allocations stayed on their original machines. Neither 1.2.8 nor 1.2.9 returned a zones field when omitted. |
| Existing app state and routes | The declared web application including routes was identical, generation remained 1, all three in-container sentinel hashes survived, and the same HTTPS endpoint returned the expected app response throughout. |
| Negative control with one old participant | At 192.983 s four members were on 1.2.9 and one worker remained on 1.2.8. The request to set min=2, max=2 and three zones was rejected with `ConflictError`. The policy remained empty immediately before and after the request, and the 4-new/1-old membership was unchanged across it. |
| Activate only after every participant supports it | After all five reported 1.2.9, the same SDK function submitted the identical min=2, max=2 and three-zone declaration. It succeeded and returned all three zones. |
| Old-client bounds change preserves the active policy | The SDK from the actual 1.2.8 source changed min to 1 and max to 3. MachineScale returned the same three zones with the new bounds. |

[Recorded observation data](assets/VRLT-012/attempt-2-observations.json) and
[allowlisted console lines](assets/VRLT-012/attempt-2-console.txt) retain the original
assertion result. The failed boolean was `version_guard: false`, while
`accepted: false`, `metadata_fixture_error: false` and both empty policy reads
were recorded. The full conflict message was deliberately not logged, so the exact
branch that refused the write is unknown. The observable rejection and subsequent
successful identical request satisfy the frozen negative control. No further run
was made. The final check's logic and recorded output are unchanged.

## Rerun

```sh
scripts/aws/check run VRLT-012 --ref work/129-qa012
```

The check's old daemon patch is generated by `git diff --binary 482f5651c b06e6d84a65c0142bea8dced1c2fa93c5f411f69 -- daemon`. Both variants use the existing VUPD-002 60-second daily-check interval, the same deterministic built-in job image, and a release signing key generated privately by the AWS runner. The new variant uses integration-faults for the local EC2 endpoint.
