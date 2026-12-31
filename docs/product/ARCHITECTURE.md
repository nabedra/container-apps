# Architecture

One program, `nca`, runs on every machine. There is no separate control plane to host.

```text
 me: SDK, CLI or agent                     my users
        │ HTTPS :7400                         │ HTTP/HTTPS :80 :443
        ▼                                     ▼
 ┌─ controllers ───────────┐         ┌─ ingress machines ─┐
 │ keep the cluster state  │         │ nca                │
 │ one of them leads       │         └─────────┬──────────┘
 └───────────┬─────────────┘                   │
             │ each machine asks for its part  │ encrypted private network
             ▼                                 ▼
 ┌─ every machine ───────────────────────────────────────┐
 │ nca ──► Docker ──► pods                               │
 │     └─► Linux virtual machines on hosts with KVM      │
 └───────────────────────────────────────────────────────┘
```

**[Small](../designs/visor-app/system/aws-small.svg)** starts with all three roles on one host. Losing it stops the app.

**[Resilient](../designs/visor-app/system/aws-resilient.svg)** puts a controller and a private ingress worker in each of three AWS zones. A shared load balancer sends visitors to ingress. App copies run on workers. Two surviving zones need enough spare capacity and access to the app's data. [AWS results for 1.2.9](../testing/1.2.9/README.md) · [Local checks for 1.2.10](../testing/1.2.10/README.md).

Workers use existing outbound routes or the installer's gateway in each zone. The [EC2 NAT pool](../../aws-handler/README.md#private-workers) remains an optional way to share outgoing addresses.

## What happens when I deploy

1. Any controller takes the request and passes it to the leader.
2. A majority of voting controllers stores it. I get my answer.
3. The leader picks a machine for each pod.
4. That machine sees the new pod, pulls the image and starts it.
5. Once the pod is ready, ingress sends it traffic. Only then does an old pod stop. If the app has a disk, the old pod stops first, once the new image is on its machine. If the new version fails, the old one starts again.

## Who decides what

| Question | Who answers |
| --- | --- |
| Which controllers vote? | NCA aims for one vote below three machines and three votes from then on. Only trusted machines can vote |
| Is this change accepted? | A majority of the current voters |
| Where does a pod run, and how many are there? | The leader |
| Where does my agent work? | The leader chooses a host with KVM, the Linux feature that runs virtual machines. The guest keeps its own disk, programs and command output |
| Is a pod healthy? Should it restart? | The machine it runs on |
| Is another machine needed? | The leader asks. My job or webhook starts it |
| What does it cost? | Not NCA. It reports usage and I set the prices |

## What breaks, and what keeps working

| I lose | Still works | Stops |
| --- | --- | --- |
| A worker | Apps with pods elsewhere | Its own pods, for about a minute. Pods with a local disk wait for the machine |
| A sandbox host | Saved disks in the optional store | Programs in memory and changes since the last copy. Without the store the only disk is on the lost host |
| The leader, out of three controllers | Every app | New changes, for about 3 to 4 s |
| Most voters | Every app that is running | All changes, new pods on other machines and scaling |
| An ingress machine | Domains that also point at another one | Domains that only point at it |
| An EC2 NAT machine | Other routes and incoming traffic | Its connections break. Workers can reconnect once the controller restores their route |
| My usage receiver | Everything | Nothing. Reports wait and are sent again |

## Rules that never bend

- Deploying never removes an app. One I take out of my code keeps running until I remove it.
- A pod with a disk never runs in two places at once. NCA would rather wait.
- NCA never writes a secret to a log, an event or an export.

Details for agents are in the [API](../api/v3.md), the [plans](../../plans/) and the [testing records](../testing/).
