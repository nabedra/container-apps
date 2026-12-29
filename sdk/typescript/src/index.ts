/// <reference types="node" preserve="true" />
import { invalid } from "./errors";
import { SandboxCollection } from "./sandboxes";
import { Transport } from "./transport";
import type { Duration } from "./values";

export { Secret } from "./options";
export {
  AuthenticationError, ConflictError, ContainerAppsError, ForbiddenError, NotFoundError,
  TransportError, UnavailableError, UnknownOutcomeError, ValidationError,
} from "./errors";
export type { Command, CommandCollection, CommandOutput, CommandResult, CommandStream,
  LogOptions, RunOptions, Shell, StreamOptions } from "./commands";
export type { Browser, Forward, Screen } from "./desktop";
export type { SandboxFile } from "./files";
export type { CreateOptions, PrivateImage, Resources } from "./options";
export type { Sandbox, SandboxCollection, SandboxSnapshot, SnapshotCollection } from "./sandboxes";
export type { Duration, Labels } from "./values";

/** A sandbox-only client for a single cluster. Closing it detaches local connections. */
export class Cluster {
  readonly #client: Transport;
  readonly sandboxes: SandboxCollection;

  constructor(endpoint: string, { apiKey, timeout = "30s" }: { apiKey: string; timeout?: Duration }) {
    this.#client = new Transport(endpoint, apiKey, timeout);
    this.sandboxes = new SandboxCollection(this.#client);
  }

  static fromEnv(): Cluster {
    const { NCA_ENDPOINT, NCA_API_KEY } = process.env;
    if (!NCA_ENDPOINT?.trim()) invalid("NCA_ENDPOINT", "set the cluster endpoint");
    if (!NCA_API_KEY?.trim()) invalid("NCA_API_KEY", "set the cluster API key");
    return new Cluster(NCA_ENDPOINT, { apiKey: NCA_API_KEY });
  }

  get endpoint() { return this.#client.endpoint; }
  get clusterId() { return this.#client.clusterId; }
  get closed() { return this.#client.signal.aborted; }
  close() { this.#client.close(); }
  [Symbol.dispose]() { this.close(); }
}
