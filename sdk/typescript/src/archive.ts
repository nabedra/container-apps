import { randomUUID } from "node:crypto";
import { constants, type Stats } from "node:fs";
import { lstat, mkdir, open, opendir, readFile, rename, unlink } from "node:fs/promises";
import { dirname, join, relative, sep } from "node:path";
import ignore from "ignore";
import { Header } from "tar";
import { invalid, malformed } from "./errors";

async function stat(path: string) {
  try { return await lstat(path); }
  catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
  }
}

export async function* source(path: string, meta: Stats) {
  const file = await open(path, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
  try {
    const current = await file.stat();
    if (!current.isFile() || current.ino !== meta.ino || current.dev !== meta.dev) invalid("source", "file changed");
    let left = meta.size;
    while (left) {
      const buf = Buffer.allocUnsafe(Math.min(left, 65536));
      const { bytesRead } = await file.read(buf);
      if (!bytesRead) invalid("source", "file changed during upload");
      yield buf.subarray(0, bytesRead);
      left -= bytesRead;
    }
  } finally { await file.close(); }
}

type Rules = { dir: string; matcher: ignore.Ignore }[];
const posix = (root: string, path: string) => relative(root, path).split(sep).join("/");
const padding = (size: number) => (512 - size % 512) % 512;

function excluded(path: string, directory: boolean, rules: Rules): boolean {
  for (const { dir, matcher } of rules) {
    const result = matcher.test(posix(dir, path) + (directory ? "/" : ""));
    if (result.ignored || result.unignored) return result.ignored;
  }
  return false;
}

function header(path: string, type: "Directory" | "File" | "NextFileHasLongPath",
                size: number, mode: number, mtime: Date) {
  const block = Buffer.alloc(512);
  new Header({ type, path, mode, size, mtime, uid: 0, gid: 0 }).encode(block);
  return block;
}

async function* entries(root: string, dir: string, rules: Rules): AsyncGenerator<Buffer> {
  const pattern = join(dir, ".gitignore");
  if ((await stat(pattern))?.isFile()) {
    const matcher = ignore({ ignorecase: false }).add(await readFile(pattern, "utf8"));
    rules = [{ dir, matcher }, ...rules];
  }
  for await (const entry of await opendir(dir)) {
    if (entry.name.toLowerCase() === ".git") continue;
    const path = join(dir, entry.name);
    const meta = await lstat(path);
    const folder = meta.isDirectory();
    if (meta.isSymbolicLink() || excluded(path, folder, rules)) continue;
    if (!folder && !meta.isFile()) invalid("source", "upload regular files and directories only");
    let name = posix(root, path);
    if (Buffer.byteLength(name) > 99) {
      const data = Buffer.from(name + "\0");
      if (data.length > 65536) invalid("source", "path exceeds the guest archive limit");
      yield header("././@LongLink", "NextFileHasLongPath", data.length, 0o644, meta.mtime);
      yield data;
      yield Buffer.alloc(padding(data.length));
      name = "entry";
    }
    yield header(name, folder ? "Directory" : "File", folder ? 0 : meta.size, meta.mode & 0o777, meta.mtime);
    if (folder) yield* entries(root, path, rules);
    else {
      yield* source(path, meta);
      if (padding(meta.size)) yield Buffer.alloc(padding(meta.size));
    }
  }
}

export async function* archive(root: string) {
  yield* entries(root, root, []);
  yield Buffer.alloc(1024);
}

type Chunks = AsyncIterable<Buffer>;

export async function save(target: string, chunks: Chunks, executable = false) {
  const original = await stat(target);
  if (original && !original.isFile()) invalid("destination", "refusing to replace a link or special file");
  // Exclusive creation never writes through an existing link. Publish replacements only on success.
  const path = original ? join(dirname(target), ".nca-" + randomUUID()) : target;
  const file = await open(path, "wx", 0o600);
  try {
    try {
      for await (const chunk of chunks) await file.writeFile(chunk);
      if (executable) await file.chmod(0o700);
    } finally { await file.close(); }
    if (original) await rename(path, target);
  } catch (error) {
    await unlink(path).catch(() => {});
    throw error;
  }
}

async function directory(path: string) {
  const info = await stat(path);
  if (!info) await mkdir(path, { mode: 0o700 });
  else if (!info.isDirectory()) invalid("destination", "refusing to follow a link or replace a file");
}

function safeParts(path: string) {
  const parts = path.replace(/\/+$/, "").split("/");
  for (const part of parts) {
    if (!part || part === "." || part === ".." || /[\\\0]/.test(part)) malformed("Unsafe archive path");
    if (process.platform === "win32" && (/:|[. ]$/.test(part) ||
        /^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³]|conin\$|conout\$) *(?:\.|$)/i.test(part))) {
      malformed("Unsafe Windows archive path");
    }
  }
  return parts;
}

// Read only the guest's tar subset. Limit long-name extensions before allocating
// memory, and feed regular files to disk one network chunk at a time.
class Reader {
  readonly #source;
  #pending: Buffer = Buffer.alloc(0);

  constructor(data: Chunks) { this.#source = data[Symbol.asyncIterator](); }

  async *take(size: number) {
    while (size) {
      if (!this.#pending.length) {
        const chunk = await this.#source.next();
        if (chunk.done) malformed("Truncated archive");
        this.#pending = chunk.value;
      }
      const part = this.#pending.subarray(0, size);
      this.#pending = this.#pending.subarray(part.length);
      size -= part.length;
      yield part;
    }
  }

  async read(size: number) {
    const data = [];
    for await (const part of this.take(size)) data.push(part);
    return Buffer.concat(data, size);
  }

  async finish() {
    if ((await this.read(512)).some(Boolean)) malformed("Invalid archive terminator");
    while (true) {
      if (this.#pending.some(Boolean)) malformed("Unexpected data after archive");
      const chunk = await this.#source.next();
      if (chunk.done) return;
      this.#pending = chunk.value;
    }
  }
}

export async function extract(root: string, chunks: Chunks) {
  const reader = new Reader(chunks);
  await directory(root);
  let longName: string | undefined;
  while (true) {
    const block = await reader.read(512);
    if (!block.some(Boolean)) {
      if (longName !== undefined) malformed("Missing archive entry");
      return reader.finish();
    }
    let entry;
    try { entry = new Header(block); } catch { return malformed("Invalid archive header"); }
    const { size, type } = entry;
    if (!entry.cksumValid || size === undefined || !Number.isSafeInteger(size) || size < 0) malformed("Invalid archive header");
    if (type === "NextFileHasLongPath") {
      if (longName !== undefined || size > 65536) malformed("Invalid long name");
      longName = (await reader.read(size)).toString().replace(/\0+$/, "");
    } else {
      const parts = safeParts(longName ?? entry.path ?? "");
      longName = undefined;
      const name = parts.pop()!;
      let path = root;
      for (const part of parts) {
        path = join(path, part);
        await directory(path);
      }
      const target = join(path, name);
      if (type === "Directory" && !size) await directory(target);
      else if (type === "File" || type === "OldFile") await save(target, reader.take(size), !!((entry.mode ?? 0) & 0o111));
      else malformed("Expected only regular files and directories in the archive");
    }
    await reader.read(padding(size));
  }
}
