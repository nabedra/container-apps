interface Details {
  code?: string;
  requestId?: string;
  path?: string;
  status?: number;
}

export class ContainerAppsError extends Error {
  static readonly defaultCode: string = "error";
  readonly code: string;
  readonly requestId: string | null;
  readonly path: string | null;
  readonly status: number | null;

  constructor(message: string, details: Details = {}) {
    super(message);
    this.name = new.target.name;
    this.code = details.code ?? new.target.defaultCode;
    this.requestId = details.requestId ?? null;
    this.path = details.path ?? null;
    this.status = details.status ?? null;
  }
}

export class ValidationError extends ContainerAppsError { static readonly defaultCode = "invalid"; }
export class AuthenticationError extends ContainerAppsError { static readonly defaultCode = "unauthenticated"; }
export class ForbiddenError extends ContainerAppsError { static readonly defaultCode = "forbidden"; }
export class NotFoundError extends ContainerAppsError { static readonly defaultCode = "not_found"; }
export class ConflictError extends ContainerAppsError { static readonly defaultCode = "conflict"; }
export class UnavailableError extends ContainerAppsError { static readonly defaultCode = "unavailable"; }
export class TransportError extends ContainerAppsError { static readonly defaultCode = "transport"; }
/** A write may have taken effect. Inspect the sandbox before repeating it. */
export class UnknownOutcomeError extends ContainerAppsError { static readonly defaultCode = "unknown_outcome"; }

export function invalid(path: string, reason: string): never {
  throw new ValidationError(path + ": " + reason, { path });
}

export function malformed(reason: string): never {
  throw new TransportError(reason, { code: "invalid_response" });
}

export function written<T>(read: () => T): T {
  try {
    return read();
  } catch (error) {
    if (!(error instanceof TransportError || error instanceof ValidationError)) throw error;
    throw new UnknownOutcomeError("Invalid response. Check whether the write took effect before repeating it", {
      code: "invalid_response",
    });
  }
}

const classes = new Map<string, typeof ContainerAppsError>([
  ["invalid", ValidationError], ["unauthenticated", AuthenticationError],
  ["forbidden", ForbiddenError], ["not_found", NotFoundError], ["conflict", ConflictError],
  ["unavailable", UnavailableError], ["incompatible_api", UnavailableError],
  ["unknown_outcome", UnknownOutcomeError], ["internal", ContainerAppsError],
]);

export function wireError(
  body: unknown, status: number | undefined, requestId: string | undefined, secrets: string[],
): ContainerAppsError {
  const error = body && typeof body === "object" && "error" in body ? body.error : null;
  const fields: Record<string, unknown> = error && typeof error === "object" ? error as Record<string, unknown> : {};
  const code = typeof fields.code === "string" && fields.code || (status ? "http_" + status : "error");
  const ErrorType = classes.get(code) ?? ContainerAppsError;

  // Scrub all peer-supplied fields, including proxies echoing encoded credentials.
  const forms = new Set<string>();
  for (const secret of secrets) {
    if (!secret) continue;
    forms.add(secret);
    const raw = Buffer.from(secret);
    forms.add(JSON.stringify(secret).slice(1, -1));
    forms.add(encodeURIComponent(raw.toString()));
    if (raw.length >= 4) {
      forms.add(raw.toString("hex"));
      forms.add(raw.toString("hex").toUpperCase());
    }
    if (raw.length >= 6) {
      forms.add(raw.toString("base64").replace(/=+$/, ""));
      forms.add(raw.toString("base64url"));
    }
  }
  const pieces = [...forms].sort((a, b) => b.length - a.length);
  function clean(value: unknown): string | undefined {
    if (typeof value !== "string" || !value) return;
    let text = value;
    for (const part of pieces) text = text.replaceAll(part, "***");
    return text;
  }
  return new ErrorType(clean(fields.message) ?? (status ? "HTTP " + status : "error"), {
    code: classes.has(code) ? code : clean(code), status, path: clean(fields.path),
    requestId: clean(fields.request_id) ?? clean(requestId),
  });
}
