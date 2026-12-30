import { lstat, mkdir } from "node:fs/promises";
import { dirname } from "node:path";
import { buffer } from "node:stream/consumers";
import { archive, extract, save, source } from "./archive";
import { invalid, malformed } from "./errors";
import type { Transport } from "./transport";
import { boolean, flag, number, string, text } from "./values";

export interface SandboxFile { name: string; directory: boolean; size: number }

export class SandboxFiles {
  readonly #client: Transport;
  readonly #path: string;

  /** @internal */
  constructor(client: Transport, path: string) {
    this.#client = client;
    this.#path = path + "/files";
  }

  #target(path: string) {
    if (!string(path, "path").startsWith("/") || path.includes("\0") || path.split("/").includes("..")) {
      invalid("path", "supply an absolute path inside the sandbox");
    }
    return this.#path + "?path=" + encodeURIComponent(path);
  }

  async list(path = "/"): Promise<SandboxFile[]> {
    const items = [];
    for await (const row of this.#client.rows(this.#target(path) + "&list=true")) {
      items.push({ name: text(row.name), directory: boolean(row.directory), size: number(row.size) });
    }
    return items;
  }

  async write(path: string, data: string | Uint8Array): Promise<void> {
    const bytes = data instanceof Uint8Array ? Buffer.from(data.buffer, data.byteOffset, data.byteLength)
      : Buffer.from(string(data, "data"));
    await this.#client.upload("PUT", this.#target(path), bytes);
  }

  read(path: string, options?: { binary?: false }): Promise<string>;
  read(path: string, options: { binary: true }): Promise<Buffer>;
  read(path: string, options: { binary?: boolean }): Promise<string | Buffer>;
  async read(path: string, { binary = false } = {}): Promise<string | Buffer> {
    flag(binary, "binary");
    return this.#client.download(this.#target(path), async (type, response) => {
      if (type === "application/x-tar") invalid("path", "use download for a directory");
      const bytes = await buffer(response);
      return binary ? bytes : new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes);
    });
  }

  async edit(path: string, changes: { old: string; new: string }): Promise<void> {
    const old = string(changes.old, "old");
    if (!old) invalid("old", "supply non-empty text to replace");
    const replacement = string(changes.new, "new");
    await this.#client.json("PATCH", this.#target(path), "guest", { old, new: replacement }, [old, replacement]);
  }

  async upload(local: string, destination: string): Promise<void> {
    const meta = await lstat(local);
    const folder = meta.isDirectory();
    if (!folder && !meta.isFile()) invalid("source", "upload a regular file or directory");
    const data = folder ? archive(local) : source(local, meta);
    await this.#client.upload("PUT", this.#target(destination) + "&tar=" + folder, data, folder);
  }

  async download(path: string, destination: string): Promise<void> {
    await this.#client.download(this.#target(path), async (type, response) => {
      await mkdir(dirname(destination), { recursive: true });
      if (type === "application/x-tar") await extract(destination, response);
      else if (type === "application/octet-stream") await save(destination, response);
      else malformed("Unexpected download content type");
    });
  }
}
