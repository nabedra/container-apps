# 1.3.0: sandboxes

A sandbox is a Linux machine of its own, made in one call, inside my cluster. It is for agents first, and for anything I would start an EC2 machine for.

**Implemented on `release/1.3.0`. Release remains blocked.** See the [observed results](../../docs/testing/1.3.0/README.md) and [agent use cases](../../docs/product/USE_CASES.md#agent-builder).

This design records the owner's [decisions](#8-decisions) on 2026-12-29 against `release/1.2.12` at `9717a5c2d`. The outputs below are examples. See the [build plan](sandboxes-build.md) for implementation details.

```python
with cluster.sandboxes.create() as box:
    print(box.run("uname -a && docker run --rm hello-world").output)
```

An app is an image that NCA keeps running and replaces when I deploy. A sandbox is a machine that I change by hand and that keeps what I did to it.

---

## 1. The owner of the cluster

Sandboxes need machines that can run virtual machines. On AWS that is one line I already write, with the right type:

```python
from nabedra_container_apps import Cluster, MachineScale, Sandboxes, aws

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=1, max=20),
        aws.Machines(["m8i.large", "m8i.2xlarge"]),   # Intel, 7th or 8th generation
        Sandboxes(
            domain="box.example.com",                 # optional: web addresses for sandboxes
            store=aws.Bucket("acme-sandboxes"),       # optional: they survive the loss of a machine
        ),
    )
```

Without `Sandboxes(...)` everything works except those two things. The bucket needs one AWS policy on the role of the controllers, as `aws.Volumes` does today.

`nca machines` says which machines can run them, and why not:

```text
ID                STATE   CPU  MEMORY  SANDBOXES
00000000000000a1  active  2    8Gi     no: turn on nested virtualization for this EC2 machine
00000000000000a2  active  8    32Gi    yes
```

Each team gets a key and a limit:

```sh
nca quota set team=ml --cpu 64 --memory 256Gi --pods 40
nca token create --scope sandbox --label team=ml --secret github --connects-to db
```

That key makes and uses sandboxes labelled `team=ml` and sees no others. It can hand them the secret `github` and the app `db`, and nothing else of the cluster.

---

## 2. A person

```sh
nca box new dev --cpu 4 --memory 16Gi --disk 100Gi
nca box ssh dev
```

`nca box` is short for `nca sandbox`. Without `--image` it is a full Ubuntu 24.04 with Docker, git, Python, Node and a browser.

### My own tools work

```sh
nca box ssh-config                    # once. Adds the *.box names to ~/.ssh/config

ssh dev.box
scp notes.md dev.box:
rsync -a ./app dev.box:/root/
code --remote ssh-remote+dev.box /root/app
```

No keys to copy, no port to open and no public address.

### Day to day

```sh
nca box run dev -- npm test           # one command. Exits with its exit code
nca box cp ./app dev:/root/app        # leaves out what .gitignore names
nca box forward dev 5432              # its port 5432 on my laptop
nca box url dev 3000                  # https://dev-3000.box.example.com, for whoever has the link
nca box url dev 3000 --public         # for everybody
nca box screen dev                    # its desktop, live in my browser

nca box resize dev --cpu 8 --memory 32Gi --disk 200Gi    # while it runs. The disk only grows
nca box fork dev dev-2                # an exact copy, running programs included
nca box save dev python-ml            # keep its disk under a name
nca box new other --from python-ml    # and start as many as I want from it

nca box list
nca box remove dev
```

### Instead of an EC2 machine

```sh
nca box new runner --cpu 4 --memory 8Gi --disk 200Gi --sleep-after never
ssh runner.box 'apt install -y postgresql && systemctl enable --now postgresql'
```

It has its own kernel, systemd, root, cron and Docker. It stays until I remove it.

---

## 3. An agent

### Any agent, without code

```sh
claude mcp add sandbox -- nca --context ml mcp
```

```json
{"mcpServers": {"sandbox": {"command": "nca", "args": ["--context", "ml", "mcp"]}}}
```

The agent sees ten tools: `create`, `fork`, `remove`, `run`, `python`, `read`, `write`, `edit`, `screen`, `url`.

```text
create   {"name": "fix-123", "setup": "git clone https://github.com/acme/shop /app && cd /app && npm ci"}
run      {"name": "fix-123", "command": "npm test", "cwd": "/app"}          → exit 1, 2 failed
edit     {"name": "fix-123", "path": "/app/cart.js", "old": "qty - 1", "new": "qty"}
run      {"name": "fix-123", "command": "npm test", "cwd": "/app"}          → exit 0
url      {"name": "fix-123", "port": 3000}                                  → https://fix-123-3000.box.example.com/?nca=...
```

`nca mcp --box fix-123` gives an agent that one sandbox and no way to make more.

### From my own code

```python
box = cluster.sandboxes.create(
    "fix-123",
    setup="git clone https://github.com/acme/shop /app && cd /app && npm ci",
)

r = box.run("npm test", cwd="/app", timeout="10m")
r.exit_code, r.stdout, r.stderr, r.output        # output: both, in the order they were printed

for line in box.run("npm run build", cwd="/app", stream=True):
    print(line.text)

server = box.start("npm run dev", cwd="/app")    # goes on without me
server.logs(tail=50); server.write("rs\n"); server.stop()
```

`setup` runs once. The next sandbox with the same image and the same `setup` starts from the result.

If my program dies, nothing in the sandbox does:

```python
box = cluster.sandboxes.get("fix-123")
box.commands.list()                              # what runs, what finished, and its output
```

### The one tool most agents need

```python
shell = box.shell()                              # remembers cd, variables and functions

def bash(command: str) -> str:
    """Run a command in the agent's own Linux machine."""
    r = shell.run(command, timeout="2m")
    return f"exit {r.exit_code}\n{r.output[-30_000:]}"
```

### Run code

```python
box.python("import pandas as pd; df = pd.read_csv('/app/sales.csv')")
r = box.python("df.groupby('month').total.sum().plot(); df.total.sum()")    # still has df
r.value, r.images, r.error                       # the last expression, charts as PNG, the traceback
```

### Files

```python
box.write("/app/.env", "MODE=test\n")
box.read("/app/package.json")
box.edit("/app/cart.js", old="qty - 1", new="qty")
box.upload("./shop", "/app")
box.download("/app/dist", "./dist")
```

### A browser

```python
browser = box.browser()                          # Chromium, inside the sandbox

with sync_playwright() as p:
    page = p.chromium.connect_over_cdp(browser.cdp_url).contexts[0].pages[0]
    page.goto("http://localhost:3000")
```

Or by looking and clicking, for models that use a computer:

```python
png = box.screen.screenshot()
box.screen.click(640, 380)
box.screen.type("running shoes")
box.screen.key("Enter")
box.screen.scroll(640, 380, down=3)
```

A site asks for a login or a code? I open `nca box screen fix-123`, do it myself and the agent goes on from there.

### Try five ideas from the same point

```python
tries = [box.fork() for _ in ideas]              # the server, the browser and the files, as they are now
for idea, copy in zip(ideas, tries):
    start_agent(copy, idea)                      # my agent, each with a machine of its own
```

### An agent that lives inside

```python
box = cluster.sandboxes.create(
    "worker-7",
    setup="npm install -g @anthropic-ai/claude-code",
    env={"ANTHROPIC_API_KEY": Secret("anthropic", only_for=["api.anthropic.com"])},
)
box.upload("./shop", "/app")
print(box.run("claude -p 'write the release notes'", cwd="/app").stdout)
```

### From TypeScript

```ts
import { Cluster } from "@nabedra/sandbox";

const box = await Cluster.fromEnv().sandboxes.create({ name: "fix-123" });
const { exitCode, output } = await box.run("npm test", { cwd: "/app" });
```

---

## 4. What it can reach

An agent runs code that nobody has read. So a new sandbox reaches the public internet and nothing of mine: no app, no other sandbox, no machine, no private address of my network and no AWS key of the machine it runs on.

```python
cluster.sandboxes.create(
    internet=["github.com", "api.github.com", "*.npmjs.org", "10.0.5.20:5432"],   # only these. False: nothing
    connects_to=["db"],                                                           # my app, at db.internal
    env={"GITHUB_TOKEN": Secret("github", only_for=["api.github.com", "github.com"])},
)
```

With `only_for` the sandbox never has the secret. It gets a stand-in, and the machine puts the real value into HTTPS requests to those names:

```python
box.run("echo $GITHUB_TOKEN").output             # nca-secret-7f3a91c2...
box.run('curl -s -H "Authorization: Bearer $GITHUB_TOKEN" https://api.github.com/user').output   # works
```

A `Secret` without `only_for` is the real value, as in an app.

---

## 5. When nobody uses it

It sleeps after 10 minutes without a running command, an open connection or real work on the CPU. The next command, SSH session or request wakes it where it was, with its programs still open. Nobody calls "resume".

```python
cluster.sandboxes.create("dev", sleep_after="1h", remove_after="30d")    # None: never
```

| | Its programs | Its disk | Holds CPU and memory of the cluster |
|---|---|---|---|
| `running` | run | there | yes |
| `asleep` | wait, and go on later. Connections to the outside are cut | there | no |
| `fork()` | copied | copied | yes, its own |
| `save()` | not kept | kept under a name, without programs or what they had in memory | no |
| Its machine fails, with a `store` | start again as after a power cut | at most 5 minutes old | on another machine |
| Its machine fails, without a `store` | lost | lost | no |

A sandbox I named stays until I remove it. One I didn't name goes a day after its last use.

---

## 6. Everything there is

```python
cluster.sandboxes.create(
    name=None, *, image=None, snapshot=None, setup=None,
    cpu=2, memory="4Gi", disk="20Gi",
    env={}, files={}, labels={}, internet=True, connects_to=[],
    sleep_after="10m", remove_after=...,
)
cluster.sandboxes.get(name)   .list(labels=...)   .remove(name)
cluster.sandboxes.snapshots.list()   .remove(name)

box.run   box.start   box.commands   box.shell   box.python
box.read  box.write   box.edit   box.upload  box.download  box.files
box.browser   box.screen   box.url   box.forward
box.fork  box.save    box.resize   box.sleep   box.remove
box.name  box.state   box.machine  box.labels  box.used_at  box.restarted_at
```

`image` is any container image, private ones too. `snapshot` is a name I saved. When something is wrong the error says what to do:

```text
no machine of this cluster can run sandboxes. Add an Intel type of the 7th or 8th generation to aws.Machines
dev waits: team=ml holds 62 of its quota of 64 cores and this sandbox needs 4
url: this cluster has no domain for sandboxes. Deploy Sandboxes(domain=...), or use nca box forward dev 3000
```

---

## 7. Does it replace them?

| | boat.dev | Daytona | EC2 | 1.3.0 |
|---|---|---|---|---|
| Runs in my own account | not found | if they enable it | yes | **yes** |
| A real machine: own kernel, systemd, Docker | yes | in its VM kind | yes | **yes** |
| Any container image | no | yes | no | **yes** |
| Sleeps by itself and wakes with its programs | by the clock, disk only | in its VM kind | no | **yes, by use** |
| Copy of a running one, with its programs | disk only | in its VM kind, programs not stated | no | **yes** |
| Secrets the agent can't read | not found | yes | no | **yes** |
| Reaches my private apps | not found | by VPN | yes | **yes, those I name** |
| SSH, VS Code, files, browser, screen | yes | yes | I set it up | **yes** |
| More CPU and memory while running | no | yes | no | **yes** |
| 60 fps desktop | yes | not found | I set it up | no |
| GPU, Windows, ARM | no | GPU and Windows | yes | no |
| Its own public IP, UDP from outside | some | not found | yes | no |

The first two columns come from [boat's](https://docs.boat.dev/) and [Daytona's](https://www.daytona.io/docs/) own pages, read on 2026-12-29. "Not found" means I didn't see it there.

**So: boat and Daytona, yes. EC2, for development, builds, bots and internal servers.** Not for GPUs, Windows, or a server that needs its own public address.

---

## 8. Decisions

By the owner, on 2026-12-29:

1. **TypeScript is in 1.3.0**, for sandboxes only, after the Python one has settled. Many agents are written in it.
2. **The bucket (`store`) is in 1.3.0.** It stays optional for each cluster. Without it a failed machine takes its sandboxes with it, and a machine that holds sleeping ones can't be given back to AWS.
3. **Terminal and screen inside nabedra.com come later.** A [cluster link](../../docs/api/v3.md#cluster-links) carries no open connections today, so they need a plan of their own. Listing, creating and removing sandboxes from the website works through the link as it is.

## 9. Use cases

The original proposal below became the [Agent builder group](../../docs/product/USE_CASES.md#agent-builder). The group also covers saving and recovering a sandbox on a replacement machine.

| | |
|---|---|
| Before | Nothing. NCA runs apps and jobs |
| After | **Agent builder**: I give my agents computers of their own, inside my cluster |
| | ⚪ My agent gets its own Linux machine with one call and runs commands, code and a browser there |
| | ⚪ What runs there can't reach my apps, my network or my keys unless I allow it |
| | ⚪ I open a terminal, VS Code or the screen of any sandbox and take over |
| | ⚪ A sandbox sleeps when nobody uses it and goes on where it was |
| | ⚪ I copy a running sandbox, so several agents try different ideas from the same point |
| | ⚪ I give each team a key and a limit, and they make their own |
| | ⚪ I use one as I would an EC2 machine: I change its size while it runs and keep it as long as I want |
| Why | An app is replaced at every deploy. An agent, or a person at work, needs a machine that keeps its changes |
