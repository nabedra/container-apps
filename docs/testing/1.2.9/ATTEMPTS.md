# AWS rollout attempts

The [frozen records](README.md) start with two attempts each. Log exceptions here before resuming a check or beginning a fix. Evidence records ordinary first runs. In the first VRLT-005 and VRLT-008 tracebacks, `<checkout>` replaces the local working directory.

| Record | Work already run | Decision before proceeding | Remaining after the planned work |
| --- | --- | --- | --- |
| VRLT-010 | Attempt 1 on `c4f731583`. Template lint ended at Resilient warnings with exit 4 before the Python check started. | Finish only the unstarted offline renderer and input checks in an isolated fixture. Do not repeat lint or contact AWS. | 1 |
| VRLT-004 | Attempt 1 stopped at import before any launch. The harness resolved the virtual environment interpreter to system Python. | One attempt left. Keep the environment interpreter path and run the failed launch fixture once. No product change. | 0 |
| VRLT-008 | Attempt 1 confused a nested Python command during host preparation with the node command. No traffic assertions ran. | One attempt left. Correct the simulator’s command selection and run the failed provider lifecycle scenario once. | 0 |
| VRLT-005 | Attempt 1 observed three simulated launches. Teardown stopped because the simulated workers lacked the handler ownership label. | One attempt left. Reconstruct the disposable fixture, add the missing worker label and finish teardown, snapshots and route refusal. | 0 |
| PYRLT-001 | Run 51954670204 reached the unknown-zone control but the daemon lacked its test metadata endpoint. | One attempt left. Check the serialized fixture configuration, set the fixture explicitly and run only the failed control. Preserve the first packaged comparisons. | 0 |
| VRLT-011 | Run 51955714536 stopped reading Docker registry configuration before NCA setup. | One attempt left. Handle the empty fixture configuration and run the failed scenario once. | 0 |
| VRLT-003 | The original build coordinator stopped before any machine launched. After successful build dispatch the first AWS attempt stopped in a legacy fixture at the removed install command. | One attempt left. Adapt the fixture to setup and join on 1.2.9, then run only this failed scenario once. | 0 |
| VRLT-012 | AWS attempt 1 stopped because the metadata container occupied the cluster fixture’s reserved name prefix. No cluster formed. | One attempt left. Isolate that container and use explicit metadata settings, current setup and join commands. Run the interrupted scenario once. | 0 |

## Second round

The owner authorized two fresh attempts on each of the ten open records. Keep the existing rubric, earlier evidence and all four passes. Only a new observation can change a verdict.

| Record | Left at start | Work authorized before the first attempt |
| --- | --- | --- |
| VRLT-002 | 2 | Spread a bounded runner job over the three existing subnets. Check the real voters, ingress workers, pod placement, replacement and partition control. |
| VRLT-003 | 2 | Repair the unavailable registry manifest in the isolated placement fixture. Run the previously unreached distribution, shortage, safety and rejection checks. |
| VRLT-004 | 2 | Check private EC2 launches once a real private route and safe cleanup are available. |
| VRLT-005 | 2 | Exercise the dedicated customer network and isolated route fault only after verifying ownership and rollback. |
| VRLT-006 | 2 | Exercise gateway creation and rollback when the runner can provision and account for the network. |
| VRLT-007 | 2 | Exercise the live ingress replacement sequence with a real delegated group. |
| VRLT-008 | 2 | Exercise real NLB health and draining on both paths when the test fixtures are available. |
| VRLT-009 | 2 | Run the three isolation drills when the approved runner can restore the isolated zones and track network costs. |
| VRLT-010 | 2 | Complete the previously blocked provider preflight and exercise installation and teardown when authorized infrastructure is available. |
| VRLT-013 | 2 | Verify actual migration when both test clusters, traffic control and single-writer storage are available. |

| Record | Left before next work | Observation or decision |
| --- | --- | --- |
| VRLT-010 | 1 | The offline provider preflight accepted the selected network and rejected an omitted subnet. Reserve the last attempt for the live test. |
| VRLT-009 | 2 | For the three live zone drills use the new three-subnet runner and isolated host-level network cuts on its own EC2 machines. Use real tagged zonal volumes. No customer network changes. |
| VRLT-013 | 2 | For operator-managed migration use the same three-zone runner, private ingress machines, a shared traffic manager and an independent durable data owner. No change to the live installer or NLB requirements in other records. |
| VRLT-004 | 2 | Verify the actual network reads from the runner’s helper role and check the three delegated subnet routes with the shipping validator. Stop before worker launch if the private path is absent. |
| VRLT-002 | 1 | Eight EC2 identities and three zones were verified. An additional wait for overall coverage timed out before the write checks. Capture actual health, scale and machine details, verify the required placements and run every independent quorum and refusal check. |
| VRLT-009 | 1 | AWS attached the first zonal disk, then the fixture requested initialization with the wrong credential. Use the supported external volume responder contract, verify each new disk before use, and run the unreached isolation drills. |
| VRLT-003 | 1 | Scale, shortage, limits, statuses, invalid zones and drain passed. The signed update retired a covered copy but showed no completed worker in 420 seconds. Investigate update preparation under an active zone policy. Fix only a demonstrated cause and rerun the missing update observation once. |
| VRLT-009 | 1 | Within the same pending second attempt, fix the zonal status report. The live cluster API confirmed three voters while the spread report used a vacant metadata key and returned 0/0. Keep voting, membership writes, worker counting and upgrades untouched. Verify the 3/3 → 2/3 → 3/3 transition in each drill. |
| VRLT-002 | 0 | All required observations passed, including voter replacement, three-zone pod placement and refusal with one vote. The command exited 1 on the separate zone-report inconsistency tracked in VRLT-009. |
| VRLT-004 | 1 | The helper preflight stopped before network reads because the fixture omitted the local SDK import path. Validate all imports in an isolated Linux checkout, then complete the delegated role and route check. |
| VRLT-003 | 0 | PASS. An occupied worker updated after its replacement was ready, retirement and stop. All three zones retained coverage. |
| VRLT-004 | 0 | The EC2 helper could see all three delegated subnets. AWS refused all three required network reads. No worker launch was attempted. |
| VRLT-009 | 0 | Three real voters, 3/3/3 ready replicas and all health checks were observed. The external responder stopped during disk preparation. No isolation ran. The final inventory had no remaining test volumes or machines. |
