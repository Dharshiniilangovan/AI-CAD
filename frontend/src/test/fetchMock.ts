import { vi } from "vitest";

export interface MockCall {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: unknown;
}

export interface MockReply {
  status?: number;
  body?: unknown;
  headers?: Record<string, string>;
  /** A binary body sent as is (e.g. an STL mesh) instead of JSON. */
  raw?: ArrayBuffer;
}

type Handler = (call: MockCall) => MockReply | Promise<MockReply>;

interface Route {
  method: string;
  path: string | RegExp;
  handler: Handler;
}

/** A route table standing in for the backend: fetch is replaced, every call is recorded. */
export class FetchMock {
  readonly calls: MockCall[] = [];
  private routes: Route[] = [];

  on(method: string, path: string | RegExp, reply: MockReply | Handler): this {
    const handler: Handler = typeof reply === "function" ? reply : () => reply;
    // Later routes win, so a test can override a default.
    this.routes.unshift({ method, path, handler });
    return this;
  }

  get(path: string | RegExp, reply: MockReply | Handler): this {
    return this.on("GET", path, reply);
  }

  post(path: string | RegExp, reply: MockReply | Handler): this {
    return this.on("POST", path, reply);
  }

  callsTo(method: string, path: string | RegExp): MockCall[] {
    return this.calls.filter((c) => c.method === method && matches(path, c.url));
  }

  install(): this {
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? "GET").toUpperCase();
      const headers = Object.fromEntries(new Headers(init?.headers).entries());
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      const call: MockCall = { method, url, headers, body };
      this.calls.push(call);
      const route = this.routes.find((r) => r.method === method && matches(r.path, url));
      if (route === undefined) {
        return new Response(JSON.stringify({ detail: `no mock for ${method} ${url}` }), { status: 404 });
      }
      const reply = await route.handler(call);
      if (reply.raw !== undefined) {
        return new Response(reply.raw, {
          status: reply.status ?? 200,
          headers: { "Content-Type": "application/octet-stream", ...(reply.headers ?? {}) },
        });
      }
      return new Response(reply.body === undefined ? "" : JSON.stringify(reply.body), {
        status: reply.status ?? 200,
        headers: { "Content-Type": "application/json", ...(reply.headers ?? {}) },
      });
    });
    return this;
  }
}

function matches(path: string | RegExp, url: string): boolean {
  if (typeof path === "string") return url === path || url.split("?")[0] === path;
  return path.test(url);
}
