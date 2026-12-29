# Journeys

The [use cases](USE_CASES.md) in the order a person meets them. Each table says what should happen. The lines under it say what doesn't yet.

A journey counts as walked only when one run goes through every step. No journey has been walked yet. Most steps pass on their own.

## 1. First app online

| I do | I see | If it fails, I'm told |
| --- | --- | --- |
| Run `nca setup` on a Linux machine with Docker | The cluster exists. An API key, printed once | What the machine is missing, and nothing half-made is left |
| Deploy an app | Ready, and where each pod runs | Whether there is no room, the image can't be pulled or the program crashes |
| Point my domain at the machine | HTTPS works, with nothing else to do | Which DNS record or port is wrong |

Missing today
- When Let's Encrypt refuses a certificate, NCA reports nothing.

## 2. Grow and survive

| I do | I see | If it fails, I'm told |
| --- | --- | --- |
| Run `nca machine invite`, then `nca join` on a trusted host and paste the invitation | The machine joins. I can also use `nca join --invite-file invitation.txt` | Whether the invitation expired or the cluster is unreachable |
| Add a third trusted machine to a new cluster | NCA chooses three voters. Once all three are ready I can lose one and still deploy | `nca status` shows how many are ready and what blocks the others |
| Keep a host out of the vote with `nca machine invite --role worker` | It stays a worker even when a controller is missing | How many trusted hosts are still needed |
| Nothing. A machine dies | After about 60 s its pods run on the others | Which pods wait for a disk that was on it |
| Take a machine out | Its pods move first, then it leaves | Which disk would be lost |
| Nothing. A new version of NCA comes out | Every machine moves to it within a day or so. My apps and deploys never stop | Which machine couldn't update. It keeps working on the old version |
| Restore a backup on a new machine | My apps start again and the old machines are locked out | Which pods wait for a lost disk |

## 3. Ship a change and undo it

| I do | I see | If it fails, I'm told |
| --- | --- | --- |
| Preview the deploy | What will change, and nothing else | What is invalid, and where |
| Deploy | New pods are ready before old ones stop | The deploy failed and why. The old version still serves |
| Deploy with `Rollout([5, 20, 50], wait="10m")` | 5% of my visitors get the new version, then 20%, 50% and everybody. Who has it keeps it | What went wrong, such as how many requests broke. Everybody is back on the version before |
| Open the link in `nca app status web` | The new version, before any visitor if I start at 0% | That it has no ready pod yet |
| Run `nca app promote web` | The next step now, or the share I name | That no rollout is in progress |
| Run `nca app rollback web` | The version before is live again, within a second while it is kept | Why it can't go back |
| Push a new `latest`, then run `nca app redeploy web` | The newest image goes through the same steps | Why the image can't be pulled |

Missing today
- No run has gone through all of it. In 1.2.12 the steps, the link, `promote` and `rollback` passed on their own. `redeploy` is still being checked.

## 4. Host my customers' apps

| I do | I see | If it fails, I'm told |
| --- | --- | --- |
| Label each app with its customer | Usage arrives per customer, signed, every minute | Reports wait and are sent again. None is lost |
| Set each customer's limit | Pods over the limit wait | Which limit, and how much is used |
| Say which apps may talk | Everything else is blocked | |
| Set how many machines the cluster may use | Machines come and go within that range | That the cluster is at its maximum, or why AWS refused |
| [Give private workers internet access](../../aws-handler/README.md#private-workers) | They share one public machine at first. New workers can use more as traffic grows | The NAT job log shows which network setting or permission needs attention |

The [1.2.9 AWS checks](../testing/1.2.9/README.md) cover the previous installer.
The [1.2.10 checks](../testing/1.2.10/README.md) use simulated AWS services.

## 5. Move an app from Small to Resilient

| I do | What I verify before continuing | When to stop |
| --- | --- | --- |
| Keep Small serving. Build Resilient beside it with [the installer](../../aws-handler/stacks/) or my own tools | Different cluster IDs. One voting controller and one healthy ingress worker in each of three zones | A zone lacks a vote, an inbound path or approved outbound access |
| Deploy the same image by digest under a test domain | HTTPS works through the shared load balancer. Each zone has a ready copy. Any two zones can carry the peak | A route, dependency, capacity check or deploy fails |
| Keep one data owner | Both paths can use the same database. For a disk move, stop writes, revoke the old writer's access and verify the restored data before enabling the new writer | A writer could still change the old copy or data is missing |
| Shift traffic gradually with my traffic manager | Requests and deploys succeed on the new path. Old connections finish | Send traffic back while the original data owner is authoritative. After transferring writes, reconcile data before switching back |
| Retire Small after the rollback window | No requests, jobs or writes depend on it. Backups are recoverable | Keep resources still in use or owned by another team |

The [1.2.9 live cutover check](../testing/1.2.9/daemon/STATUS.md) passed. An automatic NCA update leaves the cluster layout unchanged.
