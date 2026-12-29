import { randomUUID } from "node:crypto";
import { createServer, type Server, type Socket } from "node:net";
import type { Runner } from "./commands";
import type { SandboxFiles } from "./files";
import { ContainerAppsError, invalid, TransportError } from "./errors";
import type { Transport } from "./transport";
import { integer, string } from "./values";

export class Forward {
  readonly host = "127.0.0.1";
  readonly remotePort: number;
  readonly port: number;
  readonly #listener: Server;
  readonly #clients = new Set<Socket>();
  readonly #client: Transport;
  readonly #path: string;
  readonly #onClose: () => void;
  readonly #close = () => this.close();
  #closed = false;

  /** @internal */
  constructor(client: Transport, path: string, remotePort: number, listener: Server, onClose: () => void) {
    this.#client = client;
    this.#path = path + "/connect?port=" + remotePort;
    this.remotePort = remotePort;
    this.#listener = listener;
    const address = listener.address();
    if (!address || typeof address === "string") throw new TransportError("Unable to listen on loopback");
    this.port = address.port;
    this.#onClose = onClose;
    listener.on("connection", socket => void this.#bridge(socket));
    listener.on("error", this.#close);
    client.signal.addEventListener("abort", this.#close, { once: true });
  }

  get localPort() { return this.port; }
  get closed() { return this.#closed; }

  async #bridge(socket: Socket) {
    const stop = new AbortController();
    this.#clients.add(socket);
    socket.once("close", () => {
      this.#clients.delete(socket);
      stop.abort();
    });
    socket.on("error", () => socket.destroy());
    try {
      // Authorize each connection separately. Keep the stream binary in both directions.
      const remote = await this.#client.connect(this.#path, stop.signal);
      if (socket.destroyed) { remote.destroy(); return; }
      remote.once("close", () => socket.destroy());
      socket.once("close", () => remote.destroy());
      socket.pipe(remote).pipe(socket);
    } catch { socket.destroy(); }
  }

  close() {
    if (this.#closed) return;
    this.#closed = true;
    this.#client.signal.removeEventListener("abort", this.#close);
    this.#listener.close();
    for (const socket of this.#clients) socket.destroy();
    this.#onClose();
  }

  [Symbol.dispose]() { this.close(); }
}

export async function forward(client: Transport, path: string, port: number, localPort: number, active: Set<Forward>) {
  client.check();
  integer(port, "port", 1, 65535);
  integer(localPort, "localPort", 0, 65535);
  const listener = createServer({ pauseOnConnect: true });
  try {
    await new Promise<void>((resolve, reject) => {
      listener.once("error", reject);
      listener.listen(localPort, "127.0.0.1", () => {
        listener.removeListener("error", reject);
        resolve();
      });
    });
    client.check();
    const handle = new Forward(client, path, port, listener, () => active.delete(handle));
    active.add(handle);
    return handle;
  } catch (error) {
    listener.close();
    throw error;
  }
}

export class Browser {
  readonly #forward: Forward;
  readonly cdpUrl: string;

  /** @internal */
  constructor(handle: Forward) {
    this.#forward = handle;
    this.cdpUrl = "http://" + handle.host + ":" + handle.port;
  }

  close() { this.#forward.close(); }
  [Symbol.dispose]() { this.close(); }
}

function coordinates(x: number, y: number) {
  return [String(integer(x, "x")), String(integer(y, "y"))];
}

function quote(arg: string) {
  return /^[\w@%+=:,./-]+$/.test(arg) ? arg : "'" + arg.replaceAll("'", "'\"'\"'") + "'";
}

export class Screen {
  readonly #runner: Runner;
  readonly #files: Pick<SandboxFiles, "read" | "write">;

  /** @internal */
  constructor(runner: Runner, files: Pick<SandboxFiles, "read" | "write">) {
    this.#runner = runner;
    this.#files = files;
  }

  async #run(...args: string[]) {
    const result = await this.#runner.run("DISPLAY=:0 " + args.map(quote).join(" "));
    if (result.exitCode !== 0) throw new ContainerAppsError(args[0] + " failed on display :0. Check the sandbox desktop and tools");
  }

  async screenshot(): Promise<Buffer> {
    const path = "/tmp/.nca-screen-" + randomUUID() + ".png";
    try {
      await this.#run("import", "-window", "root", path);
      const data = await this.#files.read(path, { binary: true });
      if (!data.subarray(0, 8).equals(Buffer.from("89504e470d0a1a0a", "hex"))) {
        throw new TransportError("The desktop did not return a PNG");
      }
      return data;
    } finally { await this.#run("rm", "-f", "--", path); }
  }

  click(x: number, y: number) {
    return this.#run("xdotool", "mousemove", ...coordinates(x, y), "click", "1");
  }

  async type(text: string) {
    // Never put typed credentials in the command history.
    const path = "/tmp/.nca-type-" + randomUUID();
    try {
      await this.#files.write(path, string(text, "text"));
      await this.#run("xdotool", "type", "--clearmodifiers", "--file", path);
    } finally { await this.#run("rm", "-f", "--", path); }
  }

  key(key: string) {
    if (!string(key, "key") || key.startsWith("-")) invalid("key", "supply a key name");
    return this.#run("xdotool", "key", "--clearmodifiers", key === "Enter" ? "Return" : key);
  }

  scroll(x: number, y: number, { down = 0, up = 0 } = {}) {
    integer(down, "down");
    integer(up, "up");
    if (!!down === !!up) invalid("down", "supply a positive step count for either up or down");
    return this.#run("xdotool", "mousemove", ...coordinates(x, y), "click", "--repeat",
      String(down || up), down ? "5" : "4");
  }
}
