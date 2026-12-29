import { randomUUID } from "node:crypto";
import { setTimeout as sleep } from "node:timers/promises";
import { invalid, malformed, UnavailableError, written } from "./errors";
import { Disconnected, Transport } from "./transport";
import { base64, boolean, date, flag, integer, milliseconds, number, object, optional, parse, string, text, type Duration } from "./values";

export interface RunOptions { cwd?: string; timeout?: Duration }
export interface LogOptions { fromOffset?: number; tail?: number }
export interface StreamOptions extends LogOptions { follow?: boolean }
export interface CommandOutput {
  id: string;
  stream: "stdout" | "stderr";
  offset: number;
  next: number;
  at: Date;
  data: Buffer;
  text: string;
}

interface Status {
  id: string;
  exitCode: number | null;
  timedOut: boolean;
  next: number;
  truncated: boolean;
  value: unknown;
  images: Buffer[];
  error: string | null;
}

export interface CommandResult extends Status {
  stdout: string;
  stderr: string;
  output: string;
}

type Pipe = CommandOutput["stream"];

/** A single reader. Breaking out of the loop detaches without stopping the command. */
export class CommandStream implements AsyncIterable<CommandOutput>, Status {
  readonly id: string;
  next: number;
  truncated = false;
  exitCode: number | null = null;
  timedOut = false;
  value: unknown = null;
  images: Buffer[] = [];
  error: string | null = null;
  readonly #iterator;
  readonly #stop = new AbortController();

  /** @internal */
  constructor(client: Transport, path: string, command: Command,
              { fromOffset = 0, tail, follow = true }: StreamOptions) {
    this.id = command.id;
    this.next = integer(fromOffset, "fromOffset");
    if (tail !== undefined) {
      integer(tail, "tail");
      if (this.next) invalid("tail", "choose tail or fromOffset");
    }
    this.#iterator = this.#read(client, path + "/output", command, tail, flag(follow, "follow"));
  }

  [Symbol.asyncIterator]() { return this.#iterator; }

  async close() {
    this.#stop.abort();
    await this.#iterator.return();
  }

  async [Symbol.asyncDispose]() { await this.close(); }

  #python(data: Buffer) {
    const result = object(parse(data));
    if (!Array.isArray(result.images) || !("value" in result)) malformed("Invalid Python result");
    this.value = result.value;
    this.images = result.images.map(base64);
    this.error = optional(result.error, text);
  }

  async *#read(client: Transport, path: string, command: Command, tail: number | undefined, follow: boolean):
      AsyncGenerator<CommandOutput, void> {
    const signal = AbortSignal.any([client.signal, this.#stop.signal]);
    const decoder = () => new TextDecoder("utf-8", { ignoreBOM: true });
    const pipes = { stdout: decoder(), stderr: decoder() };
    const last = new Map<Pipe, Date>();
    let failures = 0;
    while (!signal.aborted) {
      const cursor = tail === undefined ? "from=" + this.next : "tail=" + tail;
      // The server replays the separate Python document in full on each attachment.
      const result: Buffer[] = [];
      let size = 0;
      try {
        for await (const row of client.rows(path + "?" + cursor + (follow ? "&follow=true" : ""), signal)) {
          if (row.id !== this.id) malformed("Unexpected command ID");
          if (row.op === "result") {
            const data = base64(row.data);
            if ((size += data.length) > 16 << 20) malformed("Python result exceeds 16 MiB");
            result.push(data);
          } else if (row.op === "end") {
            const end = number(row.next);
            const exit = optional(row.exit_code, number);
            if ((tail === undefined && end !== this.next) || (follow && exit === null)) {
              malformed("Inconsistent final offset or exit code");
            }
            this.timedOut = command.timedOut = boolean(row.timed_out);
            this.exitCode = command.exitCode = exit;
            this.next = command.next = end;
            if (size) this.#python(Buffer.concat(result, size));
            for (const [stream, at] of last) {
              const text = pipes[stream].decode();
              if (text) yield { id: this.id, stream, at, offset: end, next: end, data: Buffer.alloc(0), text };
            }
            return;
          } else {
            if (row.op !== "chunk" || size) malformed("Unexpected command output frame");
            const stream = row.stream;
            const offset = number(row.offset);
            const data = base64(row.data);
            if ((stream !== "stdout" && stream !== "stderr") || offset < this.next || !data.length) {
              malformed("Invalid output stream, offset or length");
            }
            if (tail === undefined && offset > this.next) {
              this.truncated = true;
              pipes.stdout = decoder();
              pipes.stderr = decoder();
            }
            const at = date(row.at);
            last.set(stream, at);
            tail = undefined;
            failures = 0;
            this.next = offset + data.length;
            yield { id: this.id, stream, at, offset, next: this.next, data, text: pipes[stream].decode(data, { stream: true }) };
          }
        }
        throw new Disconnected();
      } catch (error) {
        client.check();
        if (signal.aborted) return;
        if (failures >= 4 || !(error instanceof Disconnected || error instanceof UnavailableError)) throw error;
        await sleep(500 * 2 ** failures++, undefined, { signal }).catch(() => client.check());
      }
    }
    client.check();
  }

  /** @internal */
  async collect(): Promise<CommandResult> {
    const transcript = { stdout: "", stderr: "", output: "" };
    for await (const chunk of this) {
      transcript[chunk.stream] += chunk.text;
      transcript.output += chunk.text;
    }
    const { id, exitCode, timedOut, next, truncated, value, images, error } = this;
    return { id, exitCode, timedOut, next, truncated, value, images, error, ...transcript };
  }
}

export class Command {
  readonly id: string;
  readonly #client: Transport;
  readonly #path: string;
  command: string | null = null;
  background: boolean | null = null;
  at: Date | null = null;
  first = 0;
  next = 0;
  exitCode: number | null = null;
  timedOut = false;

  /** @internal */
  constructor(client: Transport, path: string, id: string) {
    if (!/^[\w.:-]{1,255}$/.test(string(id, "id")) || id === "." || id === "..") invalid("id", "invalid command ID");
    this.id = id;
    this.#client = client;
    this.#path = path + "/" + encodeURIComponent(id);
  }

  stream(options: StreamOptions = {}) { return new CommandStream(this.#client, this.#path, this, options); }
  wait({ fromOffset = 0 } = {}) { return this.stream({ fromOffset }).collect(); }
  async logs(options: LogOptions = {}) { return (await this.stream({ ...options, follow: false }).collect()).output; }
  get output() { return this.logs(); }

  async write(data: string | Uint8Array): Promise<void> {
    const bytes = data instanceof Uint8Array ? Buffer.from(data.buffer, data.byteOffset, data.byteLength)
      : Buffer.from(string(data, "data"));
    for (let i = 0; i < bytes.length; i += 32768) {
      await this.#client.upload("POST", this.#path + "/input", bytes.subarray(i, i + 32768));
    }
  }

  async stop(): Promise<void> { await this.#client.json("DELETE", this.#path, "guest"); }
}

export class CommandCollection {
  readonly #client: Transport;
  readonly #path: string;

  /** @internal */
  constructor(client: Transport, path: string) {
    this.#client = client;
    this.#path = path + "/commands";
  }

  get(id: string) { return new Command(this.#client, this.#path, id); }

  async list(): Promise<Command[]> {
    const result = [];
    for await (const row of this.#client.rows(this.#path)) {
      const item = this.get(text(row.id));
      item.command = text(row.command);
      item.background = boolean(row.background);
      item.at = date(row.at);
      item.first = number(row.first);
      item.next = number(row.next);
      item.exitCode = optional(row.exit_code, number);
      item.timedOut = boolean(row.timed_out);
      result.push(item);
    }
    return result;
  }

  /** @internal */
  async launch(command: string, options: RunOptions, mode: { shell?: string; background?: true; python?: true }) {
    if (!string(command, "command") || command.includes("\0")) invalid("command", "supply non-empty text without NUL");
    const { timeout, cwd } = options;
    const body = {
      command, ...mode, cwd: cwd === undefined ? undefined : string(cwd, "cwd"),
      timeout: timeout === undefined ? undefined : milliseconds(timeout, "timeout"),
    };
    const response = await this.#client.json("POST", this.#path, "guest", body, [command]);
    const item = written(() => this.get(text(object(response).id)));
    item.command = command;
    item.background = mode.background ?? false;
    return item;
  }
}

export class Runner {
  readonly commands: CommandCollection;
  readonly #session?: string;

  /** @internal */
  constructor(commands: CommandCollection, persistent = false) {
    this.commands = commands;
    if (persistent) this.#session = randomUUID().replaceAll("-", "");
  }

  run(command: string, options?: RunOptions & { stream?: false }): Promise<CommandResult>;
  run(command: string, options: RunOptions & { stream: true }): Promise<CommandStream>;
  run(command: string, options: RunOptions & { stream?: boolean }): Promise<CommandResult | CommandStream>;
  async run(command: string, options: RunOptions & { stream?: boolean } = {}) {
    const stream = flag(options.stream === undefined ? false : options.stream, "stream");
    const handle = await this.commands.launch(command, options, { shell: this.#session });
    return stream ? handle.stream() : handle.wait();
  }
}

export class Shell extends Runner {
  /** @internal */
  constructor(commands: CommandCollection) { super(commands, true); }
}
