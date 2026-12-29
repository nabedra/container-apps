# @nabedra/sandbox

Use a Nabedra Container Apps sandbox from Node.js 20.11 or later. The SDK talks directly to
the controller over HTTPS. Set `NCA_ENDPOINT` and `NCA_API_KEY` in the process environment.
The key includes the certificate authority for the cluster. Keep the key private.

```sh
npm install @nabedra/sandbox
```

```ts
import { Cluster } from "@nabedra/sandbox";

const cluster = Cluster.fromEnv();
try {
  const box = await cluster.sandboxes.create();
  try {
    const { exitCode, output } = await box.run("uname -a");
    console.log(exitCode, output);
  } finally {
    await box.remove();
  }
} finally {
  cluster.close();
}
```

You can also use `new Cluster(endpoint, { apiKey, timeout: "30s" })`. A bare host uses port
7400 and an HTTPS URL defaults to 443. Closing the cluster disconnects clients and local
forwards. Commands and machines keep running. In TypeScript with explicit resource management,
`await using box = await cluster.sandboxes.create()` removes the box on scope exit.

## Start a machine

```ts
import { Cluster, Secret } from "@nabedra/sandbox";

const cluster = Cluster.fromEnv();
const box = await cluster.sandboxes.create({
  name: "fix-123",
  labels: { team: "ml" },
  setup: "mkdir -p /app",
  env: { GITHUB_TOKEN: new Secret("github", { onlyFor: ["api.github.com"] }) },
  internet: ["api.github.com"],
  sleepAfter: "1h",
  removeAfter: "30d",
});

const { exitCode, output } = await box.run("npm test", { cwd: "/app" });
```

Provide the project under `/app` before running its tests. The default machine has 2 CPUs,
4 GiB of memory and a 20 GiB disk. Sizes accept byte counts or strings such as `"1.5Gi"`.
A duration is a string such as `"10m"` or a number of seconds. Use `null` to disable a timer.
Machines sleep after ten idle minutes by default. Named machines stay until removed.
Generated names expire after a day of inactivity.

`image` accepts an image reference or a private image such as
`{ ref, credentials: { type: "login", username, password: new Secret("registry") } }`.
For Amazon ECR use `{ type: "aws_iam" }` as credentials for the machine role.
`files` and `env` accept strings and secret references. `connectsTo` names allowed cluster apps.
`internet` accepts a host list, `true` for public internet access or `false` for none.

## Run and reconnect

```ts
const stream = await box.run("npm run build", { cwd: "/app", stream: true });
for await (const part of stream) {
  process[part.stream].write(part.data);
}
console.log(stream.exitCode, stream.next);

const server = await box.start("cat");
await server.write("hello\n");
const command = box.commands.get(server.id);
console.log(await command.logs({ tail: 50 }));
await command.stop();
const result = await command.wait();
```

A nonzero exit or timeout returns a result with `exitCode`, `timedOut`, `stdout`, `stderr`
and combined `output` in arrival order. Stream chunks expose both raw `data` and decoded
`text`. Breaking out of a loop detaches the reader. Reconnect with
`command.stream({ fromOffset: part.next })` using the last byte position across both pipes.
`truncated` indicates a gap in retained output. Find earlier commands with
`await box.commands.list()`. Read `await command.output` for the combined logs so far.

```ts
const shell = box.shell();
await shell.run("cd /tmp");
console.log((await shell.run("pwd")).stdout);

await box.python("n = 6");
const { value, images, error } = await box.python("n * 7");
```

## Transfer files and use the desktop

```ts
await box.upload("./project", "/app");
await box.write("/app/mode", "dev");
await box.edit("/app/mode", { old: "dev", new: "test" });
const bytes = await box.read("/app/mode", { binary: true });
const entries = await box.files.list("/app");
await box.download("/app", "./copy");

const browser = await box.browser();
try {
  // Pass browser.cdpUrl to Playwright's chromium.connectOverCDP().
  await box.screen.click(640, 380);
  await box.screen.type("running shoes");
  await box.screen.key("Enter");
  await box.screen.scroll(640, 380, { down: 3 });
  const png = await box.screen.screenshot();
} finally {
  browser.close();
}
```

Directory uploads skip links, `.git` and ignored entries. `box.files(path)` lists a directory.
The same file operations are available on `box.files`. A forward from
`await box.forward(3000)` listens on the local loopback address at its `port`. Call
`close()` when finished. Anyone with the link from `await box.url(3000)` can use it.
Use `{ public: true }` to allow everyone.

## Manage machines and snapshots

```ts
const boxes = cluster.sandboxes;
const team = await boxes.list({ labels: { team: "ml" } });
const current = await boxes.get("fix-123");
await current.resize({ cpu: 4, memory: "8Gi", disk: "40Gi" });
const copy = await current.fork();
const snapshot = await copy.save("build-cache");
const restored = await boxes.create({ snapshot: snapshot.name });
await current.sleep();
await current.refresh();
console.log(current.state, current.machine, current.usedAt);
await restored.remove();
await copy.remove();
await boxes.snapshots.remove(snapshot.name);
await boxes.remove(current.name);
cluster.close();
```

A fork includes running programs. A snapshot holds the disk and appears in
`await boxes.snapshots.list()`. Metadata timestamps are JavaScript dates. `refresh()`
updates the handle without waking the machine.

Catch `ContainerAppsError` to inspect `code`, `status`, `requestId` and `path`. On
`UnknownOutcomeError`, inspect the sandbox before repeating the write. The SDK sends
guest mutations only once.

## Build from this directory

```sh
npm ci
npm pack
```

Install the resulting archive in another project with
`npm install /path/to/nabedra-sandbox-1.3.0.tgz`. The archive contains JavaScript, TypeScript
declarations, this guide and the license.
