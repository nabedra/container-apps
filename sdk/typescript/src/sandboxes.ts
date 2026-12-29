import { CommandCollection, Runner, Shell, type RunOptions } from "./commands";
import { Browser, Forward, Screen, forward } from "./desktop";
import { ContainerAppsError, invalid, malformed, NotFoundError, written } from "./errors";
import { SandboxFiles } from "./files";
import { creation, resources, type CreateOptions, type Resources } from "./options";
import type { Transport } from "./transport";
import { boolean, date, dnsName, duration, flag, integer, labels, number, object, optional, strings, text,
  type Duration, type Labels } from "./values";

const boxes = "/v3/sandboxes";
const snapshots = "/v3/sandbox-snapshots";

async function list<T>(client: Transport, path: string, filter: Labels | undefined, read: (item: unknown) => T) {
  const query = new URLSearchParams();
  for (const [k, v] of Object.entries(labels(filter)).sort()) query.append("label", k + "=" + v);
  const seen = new Set<string>();
  const result = [];
  while (true) {
    const data = object(await client.json("GET", path + (query.size ? "?" + query : "")));
    if (!Array.isArray(data.items)) malformed("Expected a list of items");
    for (const item of data.items) result.push(read(item));
    if (data.next_page_token == null) return result;
    const token = text(data.next_page_token);
    if (!token || seen.has(token)) malformed("Invalid or repeated page token");
    query.set("page_token", token);
    seen.add(token);
  }
}

function snapshot(value: unknown) {
  const row = object(value);
  return {
    id: text(row.id), name: text(row.name), labels: strings(row.labels),
    createdAt: date(row.created_at), size: number(row.size), stored: boolean(row.stored),
  };
}

export type SandboxSnapshot = ReturnType<typeof snapshot>;

export class SnapshotCollection {
  readonly #client: Transport;
  /** @internal */
  constructor(client: Transport) { this.#client = client; }

  list({ labels }: { labels?: Labels } = {}) { return list(this.#client, snapshots, labels, snapshot); }

  async remove(name: string): Promise<void> {
    await this.#client.json("DELETE", snapshots + "/" + dnsName(name), "repeatable");
  }
}

export class SandboxCollection {
  readonly #client: Transport;
  readonly snapshots: SnapshotCollection;

  /** @internal */
  constructor(client: Transport) {
    this.#client = client;
    this.snapshots = new SnapshotCollection(client);
  }

  async create(options: CreateOptions = {}): Promise<Sandbox> {
    const { body, redact } = creation(options);
    const result = await this.#client.json("POST", boxes, "once", body, redact);
    return written(() => new Sandbox(this.#client, result));
  }

  async get(name: string): Promise<Sandbox> {
    return new Sandbox(this.#client, await this.#client.json("GET", boxes + "/" + dnsName(name)));
  }

  list({ labels }: { labels?: Labels } = {}) {
    return list(this.#client, boxes, labels, row => new Sandbox(this.#client, row));
  }

  async remove(name: string): Promise<void> {
    await this.#client.json("DELETE", boxes + "/" + dnsName(name), "repeatable");
  }
}

function metadata(value: unknown) {
  const row = object(value);
  return {
    id: text(row.id), name: dnsName(text(row.name)), state: text(row.state),
    reason: optional(row.reason, text), machine: optional(row.machine, text),
    cpu: number(row.cpu), memory: number(row.memory), disk: number(row.disk),
    labels: strings(row.labels), createdAt: date(row.created_at), usedAt: date(row.used_at),
    restartedAt: optional(row.restarted_at, date), copiedAt: optional(row.copied_at, date),
    sleepAfter: duration(optional(row.sleep_after, number)), removeAfter: duration(optional(row.remove_after, number)),
  };
}

function fileMethods(client: Transport, path: string) {
  const files = new SandboxFiles(client, path);
  const list = files.list.bind(files);
  return Object.assign(list, { list, read: files.read.bind(files), write: files.write.bind(files),
    edit: files.edit.bind(files), upload: files.upload.bind(files), download: files.download.bind(files) });
}

/** Last retrieved metadata. Call refresh() to observe external changes without waking the machine. */
export class Sandbox extends Runner {
  readonly #client: Transport;
  readonly #path: string;
  readonly #forwards = new Set<Forward>();
  #info;
  #removed = false;
  readonly files;
  readonly read;
  readonly write;
  readonly edit;
  readonly upload;
  readonly download;
  readonly screen: Screen;

  /** @internal */
  constructor(client: Transport, value: unknown) {
    const info = metadata(value);
    const path = boxes + "/" + info.name;
    super(new CommandCollection(client, path));
    this.#path = path;
    this.#client = client;
    this.#info = info;
    this.files = fileMethods(client, path);
    this.read = this.files.read;
    this.write = this.files.write;
    this.edit = this.files.edit;
    this.upload = this.files.upload;
    this.download = this.files.download;
    this.screen = new Screen(this, this.files);
  }

  get id() { return this.#info.id; }
  get name() { return this.#info.name; }
  get state() { return this.#info.state; }
  get reason() { return this.#info.reason; }
  get machine() { return this.#info.machine; }
  get labels() { return this.#info.labels; }
  get createdAt() { return this.#info.createdAt; }
  get usedAt() { return this.#info.usedAt; }
  get restartedAt() { return this.#info.restartedAt; }
  get copiedAt() { return this.#info.copiedAt; }
  get cpu() { return this.#info.cpu; }
  get memory() { return this.#info.memory; }
  get disk() { return this.#info.disk; }
  get sleepAfter() { return this.#info.sleepAfter; }
  get removeAfter() { return this.#info.removeAfter; }

  #update(value: unknown) {
    const data = metadata(value);
    if (data.id !== this.id || data.name !== this.name) throw new NotFoundError("Sandbox no longer exists");
    this.#info = data;
  }

  async refresh(): Promise<this> {
    this.#update(await this.#client.json("GET", this.#path));
    return this;
  }

  start(command: string, options: RunOptions = {}) { return this.commands.launch(command, options, { background: true }); }
  shell() { return new Shell(this.commands); }
  async python(code: string, { timeout }: { timeout?: Duration } = {}) {
    return (await this.commands.launch(code, { timeout }, { python: true })).wait();
  }

  forward(port: number, { localPort = 0 } = {}) {
    return forward(this.#client, this.#path, port, localPort, this.#forwards);
  }

  async browser(): Promise<Browser> {
    if ((await this.run("nca-browser")).exitCode !== 0) {
      throw new ContainerAppsError("Cannot start Chromium. Use the default image or install nca-browser");
    }
    return new Browser(await this.forward(9222));
  }

  async url(port: number, { public: isPublic = false } = {}): Promise<string> {
    const body = { port: integer(port, "port", 1, 65535), public: flag(isPublic, "public") };
    const response = await this.#client.json("POST", this.#path + "/urls", "guest", body);
    const url = text(object(response).url);
    if (!url.startsWith("https://")) malformed("Expected an HTTPS link");
    return url;
  }

  async fork(name?: string): Promise<Sandbox> {
    const body = name === undefined ? {} : { name: dnsName(name) };
    const result = await this.#client.json("POST", this.#path + ":fork", "once", body);
    return written(() => new Sandbox(this.#client, result));
  }

  async save(name: string): Promise<SandboxSnapshot> {
    const result = await this.#client.json("POST", this.#path + ":save", "once", { name: dnsName(name) });
    return written(() => snapshot(result));
  }

  async resize(options: Resources): Promise<this> {
    const body = resources(options);
    if (!Object.keys(body).length) invalid("resize", "supply cpu, memory or disk");
    this.#update(await this.#client.json("POST", this.#path + ":resize", "repeatable", body));
    return this;
  }

  async sleep(): Promise<void> {
    this.#update(await this.#client.json("POST", this.#path + ":sleep", "repeatable", {}));
  }

  async remove(): Promise<void> {
    if (this.#removed) return;
    for (const handle of this.#forwards) handle.close();
    try {
      // Detect a replacement with the same name before context cleanup.
      await this.refresh();
      await this.#client.json("DELETE", this.#path, "repeatable");
    } catch (error) {
      if (!(error instanceof NotFoundError)) throw error;
    }
    this.#removed = true;
  }

  async [Symbol.asyncDispose]() { await this.remove(); }
}
