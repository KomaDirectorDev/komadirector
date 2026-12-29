/** An error answered by the core, or a failure to reach it. */
export class CoreError extends Error {
  /** The core's error type (e.g. `ProjectNotFoundError`), or `HTTPError` / `NetworkError`. */
  readonly type: string;
  /** HTTP status; 0 when the core could not be reached. */
  readonly status: number;

  constructor(type: string, message: string, status: number) {
    super(message);
    this.name = "CoreError";
    this.type = type;
    this.status = status;
  }

  /**
   * Build from an error response body. The core answers every error as `{"error": {type, message}}`,
   * framework errors included (`UnauthorizedError`, `NotFoundError`, `RequestValidationError`, ...);
   * anything else (a proxy, a non-JSON body) becomes `HTTPError`.
   */
  static fromBody(status: number, body: unknown): CoreError {
    if (isRecord(body)) {
      const error = body["error"];
      if (isRecord(error) && typeof error["type"] === "string") {
        return new CoreError(error["type"], String(error["message"] ?? ""), status);
      }
    }
    return new CoreError("HTTPError", `HTTP ${status}`, status);
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
