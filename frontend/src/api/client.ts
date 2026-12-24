// Fetch wrapper for the backend API. All URLs are relative (/api/...): the Vite dev server
// forwards them to the backend (see vite.config.ts).

/** Set by the dev-server proxy when the backend could not be reached (see vite.config.ts). */
const UNREACHABLE_HEADER = "x-backend-unreachable";

/** Who the audit trail records for writes made from the UI. */
export const UI_ACTOR = "web-ui";

export class ApiError extends Error {
  readonly status: number | null;
  /** True when the backend could not be reached at all (network error or proxy 502). */
  readonly unreachable: boolean;

  constructor(message: string, status: number | null, unreachable: boolean) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.unreachable = unreachable;
  }
}

export function isUnreachable(error: unknown): boolean {
  return error instanceof ApiError && error.unreachable;
}

/** FastAPI errors carry `detail`: a string, or a list of {loc, msg} for 422s. */
function detailMessage(body: unknown): string | null {
  if (typeof body !== "object" || body === null || !("detail" in body)) return null;
  const detail = (body as { detail: unknown }).detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const parts = detail.map((d: unknown) => {
      if (typeof d === "object" && d !== null && "msg" in d) {
        const loc = "loc" in d && Array.isArray(d.loc) ? `${d.loc.join(".")}: ` : "";
        return `${loc}${String(d.msg)}`;
      }
      return JSON.stringify(d);
    });
    return parts.join("; ");
  }
  return null;
}

async function request<T>(method: "GET" | "POST", path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (method === "POST") {
    headers["X-Actor"] = UI_ACTOR;
    if (body !== undefined) headers["Content-Type"] = "application/json";
  }
  let response: Response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (e) {
    const reason = e instanceof Error ? e.message : String(e);
    throw new ApiError(`The backend could not be reached (${reason}).`, null, true);
  }
  const text = await response.text();
  let parsed: unknown = null;
  if (text !== "") {
    try {
      parsed = JSON.parse(text) as unknown;
    } catch {
      parsed = null;
    }
  }
  if (!response.ok) throw responseError(response, parsed);
  return parsed as T;
}

function responseError(response: Response, parsed: unknown): ApiError {
  const unreachable = response.status === 502 && response.headers.get(UNREACHABLE_HEADER) === "1";
  const message = detailMessage(parsed) ?? `HTTP ${response.status} ${response.statusText}`.trim();
  return new ApiError(message, response.status, unreachable);
}

/** GET a binary body (e.g. the STL mesh). Errors are JSON and raise the same ApiError. */
export async function apiGetBinary(path: string): Promise<ArrayBuffer> {
  let response: Response;
  try {
    response = await fetch(path, { method: "GET", headers: { Accept: "model/stl, application/json" } });
  } catch (e) {
    const reason = e instanceof Error ? e.message : String(e);
    throw new ApiError(`The backend could not be reached (${reason}).`, null, true);
  }
  if (!response.ok) {
    let parsed: unknown = null;
    try {
      parsed = JSON.parse(await response.text()) as unknown;
    } catch {
      parsed = null;
    }
    throw responseError(response, parsed);
  }
  return response.arrayBuffer();
}

export function apiGet<T>(path: string): Promise<T> {
  return request<T>("GET", path);
}

export function apiPost<T>(path: string, body?: unknown): Promise<T> {
  return request<T>("POST", path, body);
}

/** Download link for a stored STEP/IGES file (the backend streams it as an attachment). */
export function artifactDownloadUrl(artifactId: string): string {
  return `/api/v1/artifacts/${artifactId}/download`;
}

/** The design version's mesh (binary STL, mm) for the 3D viewer; generated on first request. */
export function designMeshUrl(designId: string, version: number): string {
  return `/api/v1/designs/${designId}/versions/${version}/mesh`;
}

/** A fresh idempotency key for one form submission. getRandomValues also works outside secure
 * contexts (crypto.randomUUID does not). */
export function newIdempotencyKey(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return `web-ui-${Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("")}`;
}
