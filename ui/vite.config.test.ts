import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import config, { DEV_API_TARGET, DEV_PROXY_PATHS } from "./vite.config";

const CLIENT_SOURCE = readFileSync(new URL("./src/api/client.ts", import.meta.url), "utf8");

/** The first path segment of every string or template literal in client.ts that starts with "/". */
function requestedPaths(source: string): string[] {
  const found = new Set<string>();
  for (const match of source.matchAll(/["'`](\/[a-z][a-z0-9-]*)/g)) found.add(match[1]);
  return [...found].sort();
}

/** Vite forwards a URL that starts with a proxy key; this also requires a segment boundary, so it is stricter. */
function isProxied(path: string): boolean {
  return DEV_PROXY_PATHS.some((prefix) => path === prefix || path.startsWith(`${prefix}/`));
}

describe("dev server proxy", () => {
  it("finds the paths the API client requests", () => {
    // Guards the scan itself: if the client stops spelling paths as literals,
    // the coverage check below would pass vacuously.
    const paths = requestedPaths(CLIENT_SOURCE);
    expect(paths).toEqual(expect.arrayContaining(["/health", "/examples", "/translate", "/connect"]));
    expect(paths.length).toBeGreaterThan(10);
  });

  it("forwards every path the API client requests", () => {
    const missing = requestedPaths(CLIENT_SOURCE).filter((path) => !isProxied(path));
    expect(missing).toEqual([]);
  });

  it("sends each proxied path to the service", () => {
    expect(config).toMatchObject({ server: { proxy: {} } });
    const proxy = (config as { server: { proxy: Record<string, string> } }).server.proxy;
    expect(Object.keys(proxy)).toEqual([...DEV_PROXY_PATHS]);
    expect(new Set(Object.values(proxy))).toEqual(new Set([DEV_API_TARGET]));
    expect(new Set(DEV_PROXY_PATHS).size).toBe(DEV_PROXY_PATHS.length);
  });
});
