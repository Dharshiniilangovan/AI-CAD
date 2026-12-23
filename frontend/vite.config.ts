import { defineConfig } from "vitest/config";
import { loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// Marks "the backend could not be reached" so the UI can tell it apart from a backend 500
// (src/api/client.ts reads the same header).
const UNREACHABLE_HEADER = "x-backend-unreachable";

// The part of Node's ServerResponse the proxy error handler uses.
interface ProxyResponse {
  headersSent: boolean;
  writableEnded: boolean;
  writeHead(status: number, headers: Record<string, string>): unknown;
  end(body: string): unknown;
}

function isResponse(value: unknown): value is ProxyResponse {
  return typeof value === "object" && value !== null && "writeHead" in value && "end" in value;
}

export default defineConfig(({ mode }) => {
  // The browser only ever talks to this dev server; /api is forwarded to the backend. Inside
  // the compose network the backend is http://backend:8000. Override with API_PROXY_TARGET.
  const apiTarget = loadEnv(mode, ".", "").API_PROXY_TARGET || "http://backend:8000";
  return {
    plugins: [react(), tailwindcss()],
    server: {
      host: "0.0.0.0",
      port: 5173,
      // "frontend" is how the Playwright container on the compose network reaches this server.
      allowedHosts: ["localhost", "frontend"],
      // File events from bind mounts are unreliable on macOS/Windows Docker.
      watch: { usePolling: true },
      proxy: {
        "/api": {
          target: apiTarget,
          changeOrigin: true,
          configure(proxy) {
            proxy.on("error", (_err: unknown, _req: unknown, res: unknown) => {
              if (!isResponse(res) || res.headersSent || res.writableEnded) return;
              res.writeHead(502, { "Content-Type": "application/json", [UNREACHABLE_HEADER]: "1" });
              res.end(JSON.stringify({ detail: `The backend at ${apiTarget} could not be reached.` }));
            });
          },
        },
      },
    },
    test: {
      environment: "jsdom",
      include: ["src/**/*.test.{ts,tsx}"],
      setupFiles: ["src/test/setup.ts"],
    },
  };
});
