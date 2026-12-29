import { invalid } from "./errors";
import { bytes, dnsName, integer, labels, milliseconds, string, type Duration, type Labels } from "./values";

/** A reference to a cluster secret. onlyFor restricts substitution to HTTPS requests to these hosts. */
export class Secret {
  readonly name: string;
  readonly onlyFor?: readonly string[];

  constructor(name: string, { onlyFor }: { onlyFor?: readonly string[] } = {}) {
    this.name = dnsName(name, "name", 63);
    if (onlyFor !== undefined) {
      if (!Array.isArray(onlyFor) || !onlyFor.length) invalid("onlyFor", "supply at least one HTTPS host");
      for (const host of onlyFor) {
        const name = string(host, "onlyFor").replace(/^\*\./, "");
        if (name.length > 253) invalid("onlyFor", "invalid host");
        for (const part of name.split(".")) dnsName(part, "onlyFor", 63);
      }
      this.onlyFor = Object.freeze([...onlyFor]);
    }
    Object.freeze(this);
  }
}

export interface PrivateImage {
  ref: string;
  credentials: { type: "login"; username: string; password: Secret }
    | { type: "aws_iam"; accessKey?: string; secretKey?: Secret; region?: string };
}

export interface Resources {
  cpu?: number;
  memory?: string | number;
  disk?: string | number;
}

export interface CreateOptions extends Resources {
  name?: string;
  image?: string | PrivateImage;
  snapshot?: string;
  setup?: string;
  env?: Readonly<Record<string, string | Secret>>;
  files?: Readonly<Record<string, string | Secret>>;
  labels?: Labels;
  internet?: boolean | readonly string[];
  connectsTo?: readonly string[];
  sleepAfter?: Duration | null;
  removeAfter?: Duration | null;
}

function reference(value: Secret) {
  if (!(value instanceof Secret) || value.onlyFor) invalid("image.credentials", "use an unrestricted Secret reference");
  return { secret: value.name };
}

function imageFields(image: string | PrivateImage, redact: string[]) {
  const ref = typeof image === "string" ? image : image?.ref;
  if (!string(ref, "image") || ref.length > 512 || !/^[a-zA-Z0-9._:/[\]-]+(?:@sha256:[a-f0-9]{64})?$/.test(ref)) {
    invalid("image", "supply an OCI image reference");
  }
  if (typeof image === "string") return { image };
  const auth = image.credentials;
  if (auth?.type === "login") {
    if (!string(auth.username, "image.credentials.username") || auth.username.length > 256 || /\s/.test(auth.username)) {
      invalid("image.credentials.username", "supply a registry username");
    }
    return { image: ref, image_credentials: { type: auth.type, username: auth.username, password: reference(auth.password) } };
  }
  if (auth?.type !== "aws_iam" || !/^\d{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com\//.test(ref)) {
    invalid("image.credentials", "supply a registry login or use aws_iam with an Amazon ECR image");
  }
  if ((auth.accessKey === undefined) !== (auth.secretKey === undefined)) {
    invalid("image.credentials", "supply accessKey and secretKey together");
  }
  if (auth.accessKey !== undefined) redact.push(string(auth.accessKey, "image.credentials.accessKey"));
  return { image: ref, image_credentials: {
    type: auth.type, region: auth.region ?? null, access_key: auth.accessKey ?? null,
    secret_key: auth.secretKey === undefined ? null : reference(auth.secretKey),
  } };
}

function values(field: string, input: CreateOptions["env"] = {}, redact: string[]) {
  if (typeof input !== "object" || !input || Array.isArray(input)) invalid(field, "supply a map");
  return Object.fromEntries(Object.entries(input).map(([key, value]) => {
    if (value instanceof Secret) return [key, { secret: value.name, only_for: value.onlyFor }];
    redact.push(string(value, field));
    return [key, value];
  }));
}

export function resources({ cpu, memory, disk }: Resources) {
  const result: Resources = {};
  if (cpu !== undefined) result.cpu = integer(cpu, "cpu", 1);
  if (memory !== undefined) result.memory = bytes(memory, "memory");
  if (disk !== undefined) result.disk = bytes(disk, "disk");
  return result;
}

export function creation({
  name, image, snapshot, setup, cpu = 2, memory = "4Gi", disk = "20Gi",
  env, files, labels: tags, internet = true, connectsTo = [], sleepAfter = "10m", removeAfter,
}: CreateOptions) {
  const redact: string[] = [];
  if (image !== undefined && snapshot !== undefined) invalid("snapshot", "choose image or snapshot");
  if (setup !== undefined) redact.push(string(setup, "setup"));
  if (typeof internet !== "boolean" && !Array.isArray(internet)) invalid("internet", "supply a boolean or host list");
  if (!Array.isArray(connectsTo)) invalid("connectsTo", "supply a list of app names");
  const body = {
    ...resources({ cpu, memory, disk }),
    name: name === undefined ? undefined : dnsName(name),
    ...(image === undefined ? {} : imageFields(image, redact)),
    snapshot: snapshot === undefined ? undefined : dnsName(snapshot, "snapshot"),
    setup, env: values("env", env, redact), files: values("files", files, redact), labels: labels(tags),
    internet: typeof internet === "boolean" ? internet : internet.map(host => string(host, "internet")),
    connects_to: connectsTo.map(app => dnsName(app, "connectsTo", 63)),
    sleep_after: sleepAfter === null ? null : milliseconds(sleepAfter, "sleepAfter"),
    remove_after: removeAfter == null ? removeAfter : milliseconds(removeAfter, "removeAfter"),
  };
  return { body, redact };
}
