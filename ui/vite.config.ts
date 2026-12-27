import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

/** Where `npm run dev` sends API calls: the service started on :8001. */
export const DEV_API_TARGET = "http://localhost:8001";

/**
 * Service paths the dev server forwards to DEV_API_TARGET. Vite matches each by
 * prefix, so "/connect" also covers "/connect/platform". Every path the UI
 * requests must be covered (vite.config.test.ts checks src/api/client.ts), or the
 * call reaches Vite instead and fails only under `npm run dev`.
 */
export const DEV_PROXY_PATHS = [
  "/health",
  "/connect",
  "/disconnect",
  "/connections",
  "/translate",
  "/execute",
  "/execute-aql",
  "/validate",
  "/explain",
  "/aql-profile",
  "/cypher-profile",
  "/nl2cypher",
  "/nl2aql",
  "/nl-samples",
  "/sample-queries",
  "/examples",
  "/mapping",
  "/schema",
  "/corrections",
  "/tenants",
  "/session",
  "/graphs",
] as const;

export default defineConfig({
  base: "./",
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    proxy: Object.fromEntries(DEV_PROXY_PATHS.map((path) => [path, DEV_API_TARGET])),
  },
  build: {
    outDir: "dist",
  },
});
