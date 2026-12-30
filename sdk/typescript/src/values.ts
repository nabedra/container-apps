import { invalid, malformed } from "./errors";

export type Duration = number | string;
export type Labels = Readonly<Record<string, string>>;

const units: Record<string, number> = { d: 86400000, h: 3600000, m: 60000, s: 1000, ms: 1 };

export function milliseconds(input: Duration, path: string): number {
  const match = typeof input === "string" && /^(\d+)(ms|s|m|h|d)$/.exec(input);
  const ms = match ? Number(match[1]) * units[match[2]] : typeof input === "number" ? Math.round(input * 1000) : 0;
  if (!Number.isSafeInteger(ms) || ms <= 0 || (typeof input === "number" && ms / 1000 !== input)) {
    invalid(path, "supply a positive duration such as 30s or numeric seconds with millisecond precision");
  }
  return ms;
}

export function duration(ms: number | null): string | null {
  if (ms === null) return null;
  if (!ms) return "0ms";
  for (const [unit, scale] of Object.entries(units)) {
    if (ms % scale === 0) return ms / scale + unit;
  }
  return malformed("Invalid duration");
}

export function bytes(input: string | number, path: string): number {
  const match = typeof input === "string" && /^(\d+)(?:\.(\d+))?([KMGTP]i?|k)?$/.exec(input);
  let size = input;
  if (match) {
    const [, whole, decimal = "", unit = ""] = match;
    const power = unit ? "KMGTP".indexOf(unit[0].toUpperCase()) + 1 : 0;
    const scale = (unit.endsWith("i") ? 1024n : 1000n) ** BigInt(power);
    if (whole.length + decimal.length > 2048) invalid(path, "size too large");
    const result = BigInt(whole + decimal) * scale;
    const denominator = 10n ** BigInt(decimal.length);
    if (result % denominator) invalid(path, "supply a whole number of bytes");
    size = Number(result / denominator);
  }
  if (typeof size !== "number" || !Number.isSafeInteger(size) || size <= 0 || size % (1 << 20)) {
    invalid(path, "supply a positive whole number of MiB, for example 4Gi");
  }
  return size;
}

export function integer(value: number, path: string, min = 0, max = Number.MAX_SAFE_INTEGER): number {
  if (!Number.isSafeInteger(value) || value < min || value > max) invalid(path, "integer outside the allowed range");
  return value;
}

export function flag(value: boolean, path: string): boolean {
  if (typeof value !== "boolean") invalid(path, "supply a boolean");
  return value;
}

export function string(value: string, path: string): string {
  if (typeof value !== "string") invalid(path, "supply a string");
  return value;
}

export function dnsName(value: string, path = "name", max = 40): string {
  if (typeof value !== "string" || value.length > max || !/^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/.test(value)) {
    invalid(path, "supply a lowercase DNS label of at most " + max + " characters");
  }
  return value;
}

export function labels(input: Labels = {}): Labels {
  if (!input || typeof input !== "object" || Array.isArray(input)) invalid("labels", "supply a label map");
  for (const [key, value] of Object.entries(input)) {
    if (!/^[a-z0-9](?:[a-z0-9_.-]{0,61}[a-z0-9])?$/.test(key) ||
        typeof value !== "string" || [...value].length > 255 || /[\x00-\x1f\x7f]/.test(value)) {
      invalid("labels", "invalid label key or value");
    }
  }
  return { ...input };
}

export function parse(data: Buffer): unknown {
  try {
    return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(data));
  } catch {
    return malformed("Expected UTF-8 JSON");
  }
}

export function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) malformed("Expected an object");
  return value as Record<string, unknown>;
}

export function text(value: unknown): string {
  if (typeof value !== "string") malformed("Expected a string");
  return value;
}

export function number(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value)) malformed("Expected an integer");
  return value;
}

export function boolean(value: unknown): boolean {
  if (typeof value !== "boolean") malformed("Expected a boolean");
  return value;
}

export function date(value: unknown): Date {
  const result = new Date(number(value));
  if (isNaN(result.getTime())) malformed("Invalid timestamp");
  return result;
}

export function optional<T>(value: unknown, convert: (v: unknown) => T): T | null {
  return value == null ? null : convert(value);
}

export function strings(value: unknown): Record<string, string> {
  return Object.fromEntries(Object.entries(object(value)).map(([k, v]) => [k, text(v)]));
}

export function base64(value: unknown): Buffer {
  const encoded = text(value);
  const bytes = Buffer.from(encoded, "base64");
  if (bytes.toString("base64") !== encoded) malformed("Invalid base64 data");
  return bytes;
}
