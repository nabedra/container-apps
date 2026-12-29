import { randomUUID, X509Certificate } from "node:crypto";
import { setMaxListeners } from "node:events";
import { Agent, request } from "node:https";
import type { IncomingMessage, ClientRequest } from "node:http";
import { isIP, type Socket } from "node:net";
import { pipeline } from "node:stream/promises";
import { setTimeout as sleep } from "node:timers/promises";
import {
  AuthenticationError, ContainerAppsError, TransportError, UnavailableError, UnknownOutcomeError,
  invalid, malformed, wireError, written,
} from "./errors";
import { milliseconds, object, parse, type Duration } from "./values";

const retryDelays = [500, 1000, 2000, 4000];
const requestId = () => randomUUID().replaceAll("-", "");
const maxBody = 64 << 20;
const maxLine = 16 << 20;

function endpoint(input: string): string {
  const match = typeof input === "string" && /^(https:\/\/)?(\[[\da-f:.]+\]|[a-z0-9._-]+)(?::(\d{1,5}))?\/?$/i.exec(input);
  const bad = () => invalid("endpoint", "use an HTTPS origin or a host and optional port");
  if (!match) return bad();
  const [, scheme, host, port] = match;
  if (host.startsWith("[")) {
    if (isIP(host.slice(1, -1)) !== 6) return bad();
  } else if (host.length > 253 || host.split(".").some(s => !/^[\w](?:[\w-]{0,61}[\w])?$/.test(s)) ||
      (/^[\d.]+$/.test(host) && isIP(host) !== 4)) return bad();
  const n = port ? Number(port) : scheme ? 443 : 7400;
  if (n < 1 || n > 65535) return bad();
  const origin = "https://" + host.toLowerCase() + ":" + n;
  try {
    if (!host.startsWith("[") && new URL(origin).hostname !== host.toLowerCase()) return bad();
  } catch { return bad(); }
  return origin;
}

function credentials(input: string) {
  try {
    const key = input.trim();
    const [prefix, metadata, secret, ...extra] = key.split(".");
    const valid = (s: string) => /^[\w-]+={0,2}$/.test(s) && s.replace(/=+$/, "").length % 4 !== 1;
    if (prefix !== "nca_v1" || extra.length || !valid(metadata) || !valid(secret)) throw Error();
    const info = object(parse(Buffer.from(metadata, "base64url")));
    const { ca_certificate: ca, cluster_id: id, token_id: token } = info;
    if (info.version !== 1 || typeof id !== "string" || !id.trim() || typeof token !== "string" ||
        !token.trim() || typeof ca !== "string") throw Error();
    const cert = new X509Certificate(ca.trim().startsWith("-----BEGIN") ? ca : Buffer.from(ca, "base64"));
    if (!cert.ca) throw Error();
    const bytes = Buffer.from(secret, "base64url");
    if (!bytes.length) throw Error();
    const redact = [key, metadata, secret, bytes.toString("hex"), bytes.toString("hex").toUpperCase(),
      bytes.toString("base64")].map(s => s.replace(/=+$/, ""));
    return { key, ca: cert.toString(), id, redact };
  } catch {
    return invalid("apiKey", "supply an nca_v1 key with the cluster CA certificate");
  }
}

type Mode = "read" | "repeatable" | "once" | "guest" | "stream" | "download" | "upgrade";
type Payload = Buffer | AsyncIterable<Buffer>;
interface Call {
  method: "POST" | "GET" | "PUT" | "DELETE" | "PATCH";
  path: string;
  mode: Mode;
  payload?: Payload;
  contentType?: string;
  redact?: string[];
  signal?: AbortSignal;
}

interface Reply {
  response: IncomingMessage;
  tunnel?: Socket;
  body?: Buffer;
}

// Do not surface Node errors. They can carry raw HTTP packets or request headers.
export class Disconnected extends TransportError {
  constructor(readonly sent = true) { super("Connection to the cluster was interrupted"); }
}

async function collect(response: IncomingMessage): Promise<Buffer> {
  const data: Buffer[] = [];
  let size = 0;
  for await (const part of response) {
    size += part.length;
    if (size > maxBody) malformed("Controller response exceeds 64 MiB");
    data.push(part);
  }
  return Buffer.concat(data, size);
}

export class Transport {
  readonly endpoint: string;
  readonly timeout: number;
  readonly #auth;
  readonly #agent = new Agent({ keepAlive: true, maxFreeSockets: 8 });
  readonly #stop = new AbortController();
  #ready?: Promise<void>;
  #fatal?: ContainerAppsError;

  constructor(host: string, key: string, timeout: Duration) {
    this.endpoint = endpoint(host);
    this.#auth = credentials(key);
    this.timeout = milliseconds(timeout, "timeout");
    // The cluster owns a cancellation listener for each active request and forward.
    setMaxListeners(0, this.signal);
  }

  get clusterId() { return this.#auth.id; }
  get signal() { return this.#stop.signal; }

  check() {
    if (this.#fatal) throw this.#fatal;
    if (this.signal.aborted) throw new TransportError("The client is closed");
  }

  close() {
    this.#stop.abort();
    this.#agent.destroy();
  }

  #fail(error: ContainerAppsError): never {
    this.#fatal = error;
    this.close();
    throw error;
  }

  #checkCluster(reported: unknown) {
    if (reported !== this.clusterId) this.#fail(new AuthenticationError("Endpoint belongs to a different cluster"));
  }

  #error(data: unknown, res: IncomingMessage, redact: string[] = [], stream = false) {
    const id = res.headers["x-request-id"];
    const error = wireError(data, stream ? undefined : res.statusCode,
      typeof id === "string" ? id : undefined, [...this.#auth.redact, ...redact]);
    if (error.code === "incompatible_api") this.#fail(error);
    return error;
  }

  async #handshake() {
    try {
      const answer = await this.#send({ method: "GET", path: "/v3/info", mode: "read" });
      const info = object(parse(answer.body!));
      const major = typeof info.daemon_version === "string" && /^v?(\d+)/.exec(info.daemon_version);
      if (info.api_version !== 3 || (major && Number(major[1]) !== 1)) {
        this.#fail(new UnavailableError("Use an nca 1.x controller with API v3", { code: "incompatible_api" }));
      }
      this.#checkCluster(info.cluster_id);
    } catch (error) {
      this.#ready = undefined;
      if (error instanceof ContainerAppsError && error.status === 404) {
        this.#fail(new UnavailableError("This controller does not serve API v3", { code: "incompatible_api" }));
      }
      throw error;
    }
  }

  async #send(call: Call): Promise<Reply> {
    this.check();
    if (call.path !== "/v3/info") await (this.#ready ??= this.#handshake());
    const key = call.method !== "GET" ? requestId() : undefined;
    // The controller records lifecycle receipts. Guest writes have no receipt and must never replay.
    const single = ["guest", "download", "upgrade"].includes(call.mode);
    const deadline = performance.now() + 300000;
    const timeout = this.timeout === 30000 && call.path.startsWith("/v3/sandboxes") ? 65000 : this.timeout;
    let uncertain = false;
    let previous: ContainerAppsError | undefined;
    let unknown: UnknownOutcomeError | undefined;
    for (let attempt = 0; ; attempt++) {
      this.check();
      if (call.signal?.aborted) throw new TransportError("Operation cancelled");
      try {
        return await this.#attempt(call, key, Math.min(timeout, deadline - performance.now()));
      } catch (error) {
        this.check();
        if (call.signal?.aborted) throw new TransportError("Operation cancelled");
        if (error instanceof Disconnected) uncertain ||= error.sent;
        else if (error instanceof UnknownOutcomeError) unknown = error;
        else if (!(error instanceof UnavailableError && error.status === 503)) throw error;
        previous = error;
      }
      const delay = retryDelays[attempt] * (1 + Math.random() * 0.2);
      if (single || attempt >= retryDelays.length || performance.now() + delay >= deadline) break;
      const signal = call.signal ? AbortSignal.any([this.signal, call.signal]) : this.signal;
      await sleep(delay, undefined, { signal }).catch(() => this.check());
    }
    if (unknown) throw unknown;
    if (uncertain && (call.mode === "once" || call.mode === "guest")) {
      throw new UnknownOutcomeError("No confirmation from the cluster. Inspect the sandbox before repeating the write");
    }
    throw previous;
  }

  async #attempt(call: Call, key: string | undefined, timeout: number): Promise<Reply> {
    const { method, mode, path, payload, contentType } = call;
    const dedicated = ["stream", "guest", "download", "upgrade"].includes(mode);
    const headers: Record<string, string> = {
      Authorization: "Bearer " + this.#auth.key,
      "X-NCA-API-Version": "3", "X-Request-Id": "req_" + requestId(),
      "User-Agent": "nabedra-sandbox-node/1.3.0",
      Accept: mode === "stream" ? "application/x-ndjson" : dedicated ? "*/*" : "application/json",
    };
    if (key) headers["Idempotency-Key"] = key;
    if (mode === "upgrade") Object.assign(headers, { Connection: "Upgrade", Upgrade: "tcp" });
    if (payload) {
      headers["Content-Type"] = contentType ?? "application/json";
      if (Buffer.isBuffer(payload)) headers["Content-Length"] = String(payload.length);
    } else if (key) headers["Content-Length"] = "0";

    const signal = call.signal ? AbortSignal.any([this.signal, call.signal]) : this.signal;
    let req: ClientRequest | undefined;
    let sent = false;
    let timer: NodeJS.Timeout | undefined;
    let tunnel: Socket | undefined;
    try {
      const reply = await new Promise<Reply>((resolve, reject) => {
        const outgoing = req = request(this.endpoint + path, {
          method, headers, signal, agent: dedicated ? false : this.#agent,
          ca: this.#auth.ca, rejectUnauthorized: true, maxHeaderSize: 65536,
        });
        // Streaming uploads use an idle timeout so long transfers can keep making progress.
        timer = setTimeout(() => outgoing.destroy(), Math.max(1, timeout));

        outgoing.once("socket", socket => {
          if (outgoing.reusedSocket) sent = true;
          else socket.once("secureConnect", () => { sent = true; });
        });
        outgoing.once("error", reject);
        outgoing.once("response", response => resolve({ response }));
        outgoing.once("upgrade", (response, socket, head) => {
          socket.on("error", () => socket.destroy());
          if (head.length) socket.unshift(head);
          resolve({ response, tunnel: socket });
        });
        if (payload && !Buffer.isBuffer(payload)) {
          outgoing.once("socket", () => {
            clearTimeout(timer);
            outgoing.setTimeout(timeout, () => outgoing.destroy());
          });
          void pipeline(payload, outgoing).catch(reject);
        } else outgoing.end(payload);
      });
      const { response } = reply;
      tunnel = reply.tunnel;
      const cluster = response.headers["x-nca-cluster-id"];
      if (cluster !== undefined) this.#checkCluster(cluster);
      const status = response.statusCode!;
      if (tunnel) {
        if (mode !== "upgrade" || status !== 101 || response.headers.upgrade?.toLowerCase() !== "tcp" ||
            !response.headers.connection?.toLowerCase().split(/\s*,\s*/).includes("upgrade")) {
          malformed("Invalid TCP upgrade");
        }
        tunnel.setTimeout(0);
        return reply;
      }
      if (status >= 300 && status < 400) throw new TransportError("Controller redirects are refused", { status });
      if (status === 200 && (mode === "stream" || mode === "download")) {
        response.setTimeout(mode === "stream" ? 45000 : this.timeout, () => response.destroy());
        return reply;
      }
      reply.body = await collect(response);
      if (status < 200 || status >= 300) {
        let data;
        try { data = parse(reply.body); } catch { /* A non-JSON proxy error has only a status. */ }
        throw this.#error(data, response, call.redact);
      }
      if (mode === "upgrade" || mode === "download" || mode === "stream") malformed("Unexpected response status");
      return reply;
    } catch (error) {
      req?.destroy();
      tunnel?.destroy();
      if (error instanceof ContainerAppsError) throw error;
      const code = (error as NodeJS.ErrnoException)?.code ?? "";
      if (/CERT|TLS|SELF_SIGNED|UNABLE_TO_VERIFY|UNABLE_TO_GET/.test(code)) {
        throw new TransportError("TLS verification failed. Check the endpoint and cluster CA");
      }
      throw new Disconnected(sent);
    } finally { clearTimeout(timer); }
  }

  async json(method: Call["method"], path: string, mode: "read" | "once" | "repeatable" | "guest" = "read",
             data?: object, redact?: string[]): Promise<unknown> {
    const payload = data && Buffer.from(JSON.stringify(data));
    const { body } = await this.#send({ method, path, mode, payload, redact });
    if (!body?.length) return null;
    return mode === "once" || mode === "guest" ? written(() => parse(body)) : parse(body);
  }

  async upload(method: "PUT" | "POST", path: string, payload: Payload, tar = false): Promise<void> {
    await this.#send({ method, path, mode: "guest", payload,
      contentType: tar ? "application/x-tar" : "application/octet-stream" });
  }

  async download<T>(path: string, read: (type: string, source: IncomingMessage) => Promise<T>): Promise<T> {
    const { response } = await this.#send({ method: "GET", mode: "download", path });
    try {
      return await read(response.headers["content-type"]?.split(";")[0] ?? "", response);
    } catch (error) {
      if (response.aborted && !(error instanceof ContainerAppsError)) throw new Disconnected();
      throw error;
    } finally { response.destroy(); }
  }

  async connect(path: string, signal: AbortSignal): Promise<Socket> {
    const { tunnel } = await this.#send({ method: "GET", mode: "upgrade", path, signal });
    return tunnel!;
  }

  async *rows(path: string, signal?: AbortSignal) {
    const { response } = await this.#send({ method: "GET", mode: "stream", path, signal });
    let parts: Buffer[] = [];
    let length = 0;
    const read = () => {
      const data = Buffer.concat(parts, length);
      parts = [];
      length = 0;
      if (!data.toString().trim()) return;
      const row = object(parse(data));
      if ("error" in row && Object.keys(row).length === 1) throw this.#error(row, response, [], true);
      return row;
    };
    try {
      for await (const chunk of response) {
        const bytes: Buffer = chunk;
        let start = 0;
        while (start < bytes.length) {
          const index = bytes.indexOf(10, start);
          const part = bytes.subarray(start, index < 0 ? bytes.length : index);
          if ((length += part.length) > maxLine) malformed("Stream line exceeds 16 MiB");
          parts.push(part);
          if (index < 0) break;
          const row = read();
          if (row) yield row;
          start = index + 1;
        }
      }
      if (length) {
        let row;
        try { row = read(); } catch (error) {
          if (error instanceof TransportError) throw new Disconnected();
          throw error;
        }
        if (row) yield row;
      }
    } catch (error) {
      if (error instanceof ContainerAppsError) throw error;
      throw new Disconnected();
    } finally { response.destroy(); }
  }
}
