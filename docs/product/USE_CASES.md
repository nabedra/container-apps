# Use cases

What I want from NCA. One sentence each.

🟢 seen working · 🟡 partly, and the note says what is missing · ⚪ not built · no mark: just written, not checked yet

The IDs link to the proof. You don't need to open them.

## Self-hosted operator

I run my own apps on Linux machines I control.

- 🟡 I start with one machine and add more. The control plane runs on my machines. *The 1.2.5 setup check did not finish its negative control.* [VSET-001], [COR-007], [COR-010]
- 🟢 I add machines without picking roles and NCA chooses which ones keep the cluster running. *On AWS, NCA waited for all three configured zones to serve traffic before promoting a worker. Zone placement requires at least three zones.* [VCTL-001–008], [PYCTL-001]
- 🟢 I can start small, then deploy the same app to a cluster that keeps serving and accepting changes when a zone fails. *Small and Resilient kept their cluster IDs on repeat installation. The same app served HTTPS on new and existing AWS networks. All 9,000 requests succeeded as we isolated each zone in turn, and each deployment finished within 12 seconds.* [VRLT-001–013], [PYRLT-001]
- 🟢 I deploy with one call and wait until the app is ready. [PYV-005]
- 🟢 If an update fails, the last healthy version keeps serving requests. *In the tests no version that broke right after its start took over, and an app with a disk went back to the version before by itself.* [VNET-003], [VROLL-002], [VROLL-005]
- 🟢 I release a new version to a few visitors first, then to more, and go back at once if something breaks. [VSTEP-001–008], [PYSTEP-001]
- 🟢 I try a new version in production before any visitor sees it. [VSTEP-003]
- 🟢 If a machine dies, its pods start again on the others. An app with several pods keeps answering meanwhile. [FT-022], [FT-028]
- 🟢 My app grows and shrinks with CPU use, memory use or simultaneous requests, and I can set a minimum or maximum pod count. [VSC-001], [VSC-002], [PYSC-001]
- 🟢 My public app can sleep at zero pods and answer the first request to its web address. [VZERO-001], [VZERO-002]
- 🟢 My private app can sleep at zero pods and answer the first request from an app I allow. [VZERO-003]
- 🟢 My app is ready within 1 second of the deploy when a machine has room and already holds the image. [VSTART-001]
- 🟡 I point my domain at the cluster once. NCA gets and renews my Let's Encrypt certificate. *Seen once, in an AWS pilot. A renewal has never been observed, nor a domain served by several ingress machines.*
- 🟢 I can bring my own certificate. I add it once, every matching domain uses it, and I renew it the same way. [VCERT-001], [VCERT-002], [VCERT-003]
- 🟢 I can use private images and secrets without writing a password in my code. [VIMG-001], [COR-215]
- 🟢 I can run a job on a schedule or by hand, and see every run. [VRUN-001], [VRUN-002]
- 🟡 My app keeps its files through restarts and updates, and an external disk follows it between machines, with NCA creating that disk for me on AWS. *AWS disks and shared files passed. We still need to verify that two machines cannot write to the same private disk after a network failure.* [REC-020], [VVOL-001], [VAWS-003], [VAWS-004]
- 🟢 If I lose the cluster, a backup brings back my apps and secrets. It doesn't hold my apps' files. [REC-027], [REC-028]
- 🟡 NCA updates itself. It checks every day, and my apps and deploys never stop. I can also start an update by hand. *If a controller is lost for good while an update is open, the update waits until someone steps in. Apps and deploys go on. 1.3.2 is meant to end that wait, but failed one of its 13 test cases: a controller was updated while another one was still joining.* [VUPD-001], [VUPD-002], [VUPD-003], [VUPD-004], [VUPD-005], [VUPD-006], [VUPD-007], [VUPD-008], [VUPD-009]

## Platform builder

I use NCA to host apps for many customers.

- 🟢 I can find my apps by their labels and change a copy of an app’s settings without affecting the original. [VLBL-001], [PYREP-001]
- 🟢 I can link a private cluster to my platform and control it from there. [VLINK-001], [VLINK-002], [VLINK-003], [VLINK-004], [VLINK-005], [VLINK-006], [VLINK-007]
- 🟢 I decide which apps can reach each other, even when they share a machine. [VNET-001 of 1.2.0][VNET-001]
- 🟡 I can cap CPU, memory and pod count per customer across all their apps. *The live cluster enforced the tested limits. The in-process cluster never reported its expected size, so the remaining cases and control could not run.* [VQUO-001]
- 🟡 I can bill each customer from signed usage reports. A report sent twice has the same ID, so I never charge twice. *The live cluster delivered 20 verified batches with the expected total. The in-process checks and control stopped during setup.* [VUSE-001], [VUSE-002]
- 🟢 With one line on AWS or my own job or webhook elsewhere, more machines start when my apps don't fit and idle ones stop within the minimum and maximum I set. [VMS-001], [VMS-002], [VRUN-004], [VAWS-001], [VAWS-002], [VAWS-004], [VAWS-005]
- 🟡 My private workers can reach the internet through a shared pool of EC2 machines that grows with traffic, without an AWS NAT Gateway. *The controller and Linux forwarding ran locally. EC2 was simulated, so a live deployment and its permissions remain unverified.* [PYNAT-001], [VNAT-001], [VNAT-002]

## Agent builder

I give my agents computers of their own inside my cluster.

- 🟢 My agent gets its own Linux machine in one call and runs commands, code and a browser there. *All 120 first commands answered, 95% of them within 0.44 seconds one after another and 0.86 seconds for twenty at once. An agent repaired an app using MCP alone, and both SDKs passed.* [VBOX-001, 002, 009, 011–013, 017, 020, 023–025][boxes], [PYBOX-001], [TSBOX-001]
- 🟢 I decide which apps, network destinations and secrets each sandbox can use. *Two hosts enforced network grants. Each sandbox had its own user and could open nothing of its neighbour. A restricted secret was found nowhere in the guest, also after a wake and in a copy.* [VBOX-005, 006, 021][boxes]
- 🟢 I can take over a sandbox from a terminal, VS Code or its desktop. *A terminal, file copies and VS Code worked from Linux, macOS and Windows. A person took over the desktop and handed it back, and the program driving the browser went on in the same tab.* [VBOX-009, 010, 019][boxes]
- 🟢 My sandbox sleeps when nobody uses it and picks up where it left off when I return. *It slept after ten minutes without use. The next command found its programs open within half a second, or within two seconds when its memory had to come from the disk.* [VBOX-003, 016][boxes]
- 🟢 I copy a running sandbox so several agents can try different ideas from the same point. *Five live copies kept the server, the browser page and the files, and each went its own way. The original paused for less than 0.6 seconds in 19 of 20 copies.* [VBOX-004][boxes], [PYBOX-001]
- 🟡 I give each team a key and a resource limit so they can create their own sandboxes. *Teams saw only their own sandboxes, all three limits held and every signed usage window matched. The older checks of quotas and usage reports for apps are still partial.* [VBOX-007, 018, 020][boxes], [VQUO-001], [VUSE-001]
- 🟢 I can resize my machine while it runs and keep it for as long as I want. *CPU and memory grew in about two seconds while every request was answered. A named sandbox was still there on day 31 of a simulated clock. Two automatic updates stopped neither the apps nor a running sandbox.* [VBOX-001, 015, 016, 022][boxes], [VUPD-001]
- 🟢 I save a sandbox for later and can recover its disk on another machine if its host fails. *Three independent machines kept their files. Host recovery passed on EC2 with a test store and a custom provider.* [VBOX-008, 014, 025][boxes]

[boxes]: ../testing/1.3.0/daemon/STATUS.md
[PYBOX-001]: ../testing/1.3.0/sdk/python/STATUS.md
[TSBOX-001]: ../testing/1.3.0/sdk/typescript/STATUS.md
[VSTEP-001–008]: ../testing/1.2.12/daemon/STATUS.md
[VSTEP-003]: ../testing/1.2.12/daemon/evidence/rollouts/VSTEP-003.md
[PYSTEP-001]: ../testing/1.2.12/sdk/python/STATUS.md
[VCTL-001–008]: ../testing/1.2.10/daemon/STATUS.md
[PYCTL-001]: ../testing/1.2.10/sdk/python/STATUS.md
[VRLT-001–013]: ../testing/1.2.9/daemon/STATUS.md
[PYRLT-001]: ../testing/1.2.9/sdk/python/STATUS.md
[PYNAT-001]: ../testing/1.2.8/sdk/python/evidence/nat/PYNAT-001.md
[VNAT-001]: ../testing/1.2.8/daemon/evidence/nat/VNAT-001.md
[VNAT-002]: ../testing/1.2.8/daemon/evidence/nat/VNAT-002.md
[VLBL-001]: ../testing/1.2.7/daemon/evidence/correctness/VLBL-001.md
[PYREP-001]: ../testing/1.2.7/sdk/python/evidence/correctness/PYREP-001.md
[VSET-001]: ../testing/1.2.5/daemon/evidence/merged-fixes/VSET-001.md
[COR-007]: ../testing/1.2.5/daemon/evidence/recheck/COR-007.md
[COR-010]: ../testing/daemon/evidence/correctness/COR-010.md
[PYV-005]: ../testing/1.2.0/sdk/python/evidence/correctness/PYV-005.md
[VNET-003]: ../testing/1.2.0/daemon/evidence/networking/VNET-003.md
[VROLL-002]: ../testing/1.3.0-rollouts/daemon/evidence/VROLL-002-1.3.1.md
[VROLL-005]: ../testing/1.3.0-rollouts/daemon/evidence/rollouts/VROLL-005-1.3.1.md
[FT-022]: ../testing/1.2.2-backlog/evidence/FT-022.md
[FT-028]: ../testing/1.2.2-backlog/evidence/FT-028.md
[VSC-001]: ../testing/1.2.11/daemon/evidence/scaling/VSC-001.md
[VSC-002]: ../testing/1.2.11/daemon/evidence/scaling/VSC-002.md
[PYSC-001]: ../testing/1.2.11/sdk/python/evidence/scaling/PYSC-001.md
[VZERO-001]: ../testing/1.2.5/daemon/evidence/recheck/VZERO-001.md
[VZERO-002]: ../testing/1.2.2/daemon/evidence/sleep_and_wake/VZERO-002.md
[VZERO-003]: ../testing/1.2.10/daemon/evidence/sleep_and_wake/VZERO-003.md
[VSTART-001]: ../testing/1.2.5/daemon/evidence/merged-fixes/VSTART-001.md
[VUPD-001]: ../testing/1.3.0/daemon/evidence/self_update/VUPD-001.md
[VUPD-002]: ../testing/1.2.4/daemon/evidence/self_update/VUPD-002.md
[VUPD-003]: ../testing/1.2.4/daemon/evidence/self_update/VUPD-003.md
[VUPD-004]: ../testing/1.2.4/daemon/evidence/self_update/VUPD-004.md
[VUPD-005]: ../testing/1.2.4/daemon/evidence/self_update/VUPD-005.md
[VUPD-006]: ../testing/1.3.1/daemon/evidence/self_update/VUPD-006.md
[VUPD-007]: ../testing/1.3.1/daemon/evidence/mixed_versions/VUPD-007.md
[VUPD-008]: ../testing/1.3.2/daemon/evidence/lost_controllers/VUPD-008.md
[VUPD-009]: ../testing/1.3.2/daemon/evidence/self_update/VUPD-009.md
[VCERT-001]: ../testing/1.2.1/daemon/evidence/certificates/VCERT-001.md
[VCERT-002]: ../testing/1.2.1/daemon/evidence/certificates/VCERT-002.md
[VCERT-003]: ../testing/1.2.1/daemon/evidence/certificates/VCERT-003.md
[VIMG-001]: ../testing/1.2.2/daemon/evidence/private_images/VIMG-001.md
[COR-215]: ../testing/daemon/evidence/correctness/COR-215.md
[VRUN-001]: ../testing/1.2.0/daemon/evidence/jobs/VRUN-001.md
[VRUN-002]: ../testing/1.2.0/daemon/evidence/jobs/VRUN-002.md
[REC-020]: ../testing/1.2.2-backlog/evidence/REC-020.md
[VVOL-001]: ../testing/1.2.0/daemon/evidence/storage/VVOL-001.md
[REC-027]: ../testing/1.2.2-backlog/evidence/REC-027.md
[REC-028]: ../testing/1.2.2-backlog/evidence/REC-028.md
[VLINK-001]: ../testing/1.2.5/daemon/evidence/cluster_link/VLINK-001.md
[VLINK-002]: ../testing/1.2.5/daemon/evidence/cluster_link/VLINK-002.md
[VLINK-003]: ../testing/1.2.5/daemon/evidence/cluster_link/VLINK-003.md
[VLINK-004]: ../testing/1.2.5/daemon/evidence/cluster_link/VLINK-004.md
[VLINK-005]: ../testing/1.2.5/daemon/evidence/cluster_link/VLINK-005.md
[VLINK-006]: ../testing/1.2.5/daemon/evidence/cluster_link/VLINK-006.md
[VLINK-007]: ../testing/1.2.5/daemon/evidence/performance/VLINK-007.md
[VNET-001]: ../testing/1.3.0/daemon/evidence/networking/VNET-001.md
[VQUO-001]: ../testing/1.3.0/daemon/evidence/quota/VQUO-001.md
[VUSE-001]: ../testing/1.3.0/daemon/evidence/usage_webhook/VUSE-001.md
[VUSE-002]: ../testing/1.2.5/daemon/evidence/merged-fixes/VUSE-002.md
[VAWS-001]: ../testing/1.2.6-aws/daemon/STATUS.md
[VAWS-002]: ../testing/1.2.6-aws/daemon/STATUS.md
[VAWS-003]: ../testing/1.2.6-aws/daemon/STATUS.md
[VAWS-004]: ../testing/1.2.6-aws/daemon/STATUS.md
[VAWS-005]: ../testing/1.2.6-aws/daemon/STATUS.md
[VMS-001]: ../testing/1.2.2/daemon/evidence/machine_scale/VMS-001.md
[VMS-002]: ../testing/1.2.2/daemon/evidence/machine_scale/VMS-002.md
[VRUN-004]: ../testing/1.2.0/daemon/evidence/jobs/VRUN-004.md
