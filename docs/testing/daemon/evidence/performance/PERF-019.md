# PERF-019 — Route serves a new image after update

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: FAIL
- Source: New generation ready endpoints derive from committed rollout and view state; Caddy applies a new endpoint list. [proxy/mod.rs](../../../../../daemon/src/proxy/mod.rs)
- Verification: Live step 5 rolls to another nginx tag and later confirms readiness, without body-marker first/last timing. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: New digest first ≤6 s median/10 s max, old digest last ≤20/30 s; both medians ≤1.5x k3s.
- Outstanding: The paired last-old median ratio exceeded its ceiling. Both absolute nca timing gates and the paired first-new ratio passed.
- The fourth-container client sent 50 requests/s and verified both old backends before each measured switch. Across seven swaps, first-new digest min/median/max were 2.096317/3.096252/3.136465 s and last-old 5.995503/6.015465/7.015361 s. Both absolute timing bounds passed. It recorded 29 failed replies across the seven measured switches and checked both final Ready runtime digests. Hot-path comparator with bundled k3s ingress remains outstanding. [Cutover traces](https://github.com/nabedra/container-apps/actions/runs/47732064397/job/146343495045)
- The matched run reuses the same two image digests, fourth-container 50 rps trace, boot and response requirements for bundled Traefik. It changes the Deployment through `kubectl set image`; each fixture image selects its own known digest marker from immutable content and the driver verifies the runtime image IDs. [Paired Traefik cutover](https://github.com/nabedra/container-apps/actions/runs/47743320678)
- In the matched `a6664a0` run the nca first-new median/max were 2.116571/3.096202 s and last-old 6.015901/6.036916 s. Bundled Traefik measured 1.964581/2.305592 s first-new and 2.743080/2.943716 s last-old. The median ratios were 1.077365× and 2.193119× against ≤1.5×. Across seven trials each, nca counted 20 failed responses and k3s counted 177. [Paired digest cutover](https://github.com/nabedra/container-apps/actions/runs/47743320678/job/146379350293)

At `1d1da6a`, seven new matched cached-digest rollouts gave nca first-new median/max 2.075920/2.116676 s and last-old 4.016587/5.036489 s. Traefik measured 1.763570/2.422391 s first-new and 2.442050/2.922610 s last-old. First-new passed the relative limit at 1.177112×. Last-old improved to 1.644760× and still exceeded 1.5×. The job exited successfully because the pinned driver enforced only the nca absolute gates. [Matching cutover traces](https://github.com/nabedra/container-apps/actions/runs/47788133719/job/146523385287)

The isolated readiness-wake candidate at product revision d269ac1 completed seven more matching trials. First-new nca median/max were 2.095810/2.116542 s against 1.786828/2.303433 s. Last-old nca median/max were 5.016354/5.038911 s against 2.382065/2.803083 s. The first-new ratio was 1.172922×. The last-old ratio rose to 2.105885× and still missed the 1.5× gate. [Cutover traces](https://github.com/nabedra/container-apps/actions/runs/47792680808/job/146538599064)
