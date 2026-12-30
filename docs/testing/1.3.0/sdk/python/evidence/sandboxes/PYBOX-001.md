# PYBOX-001 · PARTIAL_PASS

One run on 2026-12-29 at `e852f1af8b0b1091a5d71bcf1bdc27b2e21b96b5`.
All five copies kept the live server and browser. Another team's key
received HTTP 404 on all three attempts. The runner reported failure
because both deployments returned HTTP 400 and the domain stayed unset.
The test build lacked the AWS helper image. No rerun was made.

[Helper and commands](../../helpers/PYBOX-001/README.md) ·
[Observations and hashes](assets/PYBOX-001/run.txt) ·
[Build input](assets/PYBOX-001/build.txt) ·
[Runner result](assets/PYBOX-001/done.json) ·
[EC2 cleanup](assets/PYBOX-001/ec2.json)

## What remains open

Both deployments used `MachineScale(min=1, max=20)` and the two published
EC2 types. The second added the sandbox domain and bucket. Both returned
`400 invalid`. The log omitted the message. The compiler recorded an unset
`NCA_AWS_IMAGE` for the controller build. The [release workflow](https://github.com/nabedra/container-apps/blob/e852f1af8b0b1091a5d71bcf1bdc27b2e21b96b5/.github/workflows/release.yml#L156)
supplies this value. Both calls require the built-in AWS image, and
[deployment](../../../../../../../daemon/src/api/admin/batch.rs#L241)
[rejects a missing image](../../../../../../../daemon/src/builtin.rs#L76)
before the helper runs. This fixture omission explains both errors.
No evidence points to a permission problem with an EC2 worker or bucket.
The private URL returned 400 for lack of a domain, so the public URL
was never requested. A future check needs a release-equivalent build
with the matching AWS helper digest and only the two deployments and
positive URL cases. No product change is indicated by these responses.

The rubric asks for section 4 to work “as written”. The plan labels
`github.com`, `*.npmjs.org` and `10.0.5.20:5432` as “only these” but
expects `https://api.github.com/user` to work. The exact hostname rule
takes precedence for safety. A secret's allowed recipients cannot expand
network access. With the published list, the guest saw a stand-in and
curl to the unlisted host exited 35. The listed host authenticated, the
wildcard matched and the private port returned its marker. To make
the published curl example succeed, its list would have to name the API
host explicitly. The check kept the original list.

## Observed

- One generated sandbox ran Linux and Docker hello-world with exit 0.
  Leaving the context restored the original list. Its labels were empty
  and removal was set to one day. Named `fix-123` had `team=ml` and no
  removal timer. Both matched v3 for ID, name, machine 1, running state,
  labels, 2 CPUs, 4 GiB memory, 20 GiB disk, creation and use times and
  null restart and copy times. Both reported ten-minute sleep timers.
- The custom timers read back as one hour and 30 days. An explicit image
  started with both timers disabled and returned its seeded file.
  A second named sandbox reused the first setup's unique marker. Label
  filters selected the expected sandboxes and excluded the other team.
- The shop test exited 1 with separate stdout and stderr in the expected
  combined order. The streamed build exited 0. The background command
  logged readiness, acknowledged input and stopped with exit 137.
  A fresh client recovered all three histories. The shell kept its
  directory, variable and function. Python kept its data frame, returned
  42 and produced a 22,920-byte PNG without an error.
- Write, read, edit, upload, file listing and download matched the shop
  fixture. Forwarding returned the exact page. Without a domain the URL
  error suggested forwarding. Playwright 1.66.1 opened the page in guest
  Chromium. The desktop yielded a 15,935-byte PNG and the page saw one
  click, the expected text, one Enter and three wheel events.
- Five distinct children were running together. Each read the live site,
  found the existing tab through Chromium's debugging interface, read the
  uploaded file and wrote its own marker. The original had no such marker.
  The offline agent fixture returned the expected notes after its HTTPS
  endpoint authenticated the restricted secret.
- The filtered snapshot list contained the 20 GiB local disk. A new
  sandbox restored the file without the live server. The other team
  could neither get the box, execute a command nor start from the snapshot.
  Neither the forbidden file nor a new box appeared. Snapshot removal,
  resize to 3 CPUs, 5 GiB and 21 GiB, explicit sleep and both removal
  methods succeeded. Zero guests remained.

The six guests needed 24 GiB before host overhead, exceeding the laptop's
23 GiB WSL allocation. One on-demand m8i.4xlarge in us-east-1 provided
16 logical CPUs, 64 GiB and nested KVM. Ubuntu 26.04 ran Linux
7.0.0-1021-aws, systemd 259 and Docker 29.1.3 on a 256 GiB gp3 disk
with a 210 GiB XFS filesystem for the cluster. The running controller
used a temporary release trust root. Its SHA-256 was
`efc923c9bc61e30855679d33a12c1c3fbb7d4359f530c98fabc06dbf75c2b314`.
App runtime and ingress were doubles. The proxy, firewall and guests
were real. Git, agent and HTTPS services were isolated fixtures.

The local Nabedra caller verified the nca-test stack and region. AWS
denied `GetServiceQuota` to that caller, then accepted the single
16-vCPU launch. The runner reported eight minutes and $0.16 against
a $0.822 maximum. EC2 confirmed termination. Zero run volumes and
temporary S3 objects remained.
