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
| Add a machine with a one-time token | It is listed as active and can take pods | Whether the token expired or the machine can't be reached |
| Add two more controllers | Three controllers vote. Losing one no longer stops changes | Which one hasn't caught up |
| Nothing. A machine dies | After about 60 s its pods run on the others | Which pods wait for a disk that was on it |
| Take a machine out | Its pods move first, then it leaves | Which disk would be lost |
| Nothing. A new version of NCA comes out | Every machine moves to it within a day or so. My apps and deploys never stop | Which machine couldn't update. It keeps working on the old version |
| Restore a backup on a new machine | My apps start again and the old machines are locked out | Which pods wait for a lost disk |

## 3. Ship a change and undo it

| I do | I see | If it fails, I'm told |
| --- | --- | --- |
| Preview the deploy | What will change, and nothing else | What is invalid, and where |
| Deploy | New pods are ready before old ones stop | The deploy failed and why. The old version still serves |
| Roll back | The earlier version is live again | Why it can't go back |

Missing today
- The full rollback journey still needs a check on the current build.

## 4. Host my customers' apps

| I do | I see | If it fails, I'm told |
| --- | --- | --- |
| Label each app with its customer | Usage arrives per customer, signed, every minute | Reports wait and are sent again. None is lost |
| Set each customer's limit | Pods over the limit wait | Which limit, and how much is used |
| Say which apps may talk | Everything else is blocked | |
| Set how many machines the cluster may use | Machines come and go within that range | That the cluster is at its maximum, or why AWS refused |
| [Give private workers internet access](../../aws-handler/README.md#private-workers) | They share one public machine at first. New workers can use more as traffic grows | The NAT job log shows which network setting or permission needs attention |

Missing today
- Starting and stopping machines has only run against a simulated AWS.
