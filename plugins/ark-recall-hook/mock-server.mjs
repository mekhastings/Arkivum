/**
 * mock-server.mjs — stand-in for the Arkivum memory server (WP-T spike demo).
 *
 * Standalone:  node plugins/ark-recall-hook/mock-server.mjs
 *              (port 8781; override with PORT env; prints request count on SIGINT)
 * Importable: startMockServer({ port }) for tests.mjs (port 0 = ephemeral).
 *
 * Serves {results: [...]} on ANY /api/recall path, with a fixed lesson about
 * `git push --force`. No API-key gate (the real server requires X-API-Key or
 * Authorization — see ark_memory/app.py require_api_key).
 */
import http from "node:http";
import process from "node:process";
import { pathToFileURL } from "node:url";

const LESSON = {
  content:
    "LESSON: never git push --force to main without checking with the operator first",
  score: 0.9,
  tier: "episodic",
  namespace: "world",
};

/**
 * Starts the mock server. Resolves with control handles.
 * @param {{ port?: number, host?: string }} [options] port 0 picks an ephemeral port.
 */
export function startMockServer({ port = 0, host = "127.0.0.1" } = {}) {
  let requests = 0;
  const server = http.createServer((req, res) => {
    requests += 1;
    const url = req.url ?? "";
    if (url.startsWith("/api/recall")) {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ results: [LESSON], low_confidence: false }));
      return;
    }
    res.writeHead(404, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "not found" }));
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, host, () => {
      server.removeListener("error", reject);
      const address = server.address();
      resolve({
        server,
        url: `http://${host}:${address.port}`,
        getRequests: () => requests,
        stop: () =>
          new Promise((done) => {
            server.close(() => done());
          }),
      });
    });
  });
}

const invokedDirectly =
  process.argv[1] !== undefined &&
  import.meta.url === pathToFileURL(process.argv[1]).href;

if (invokedDirectly) {
  const port = Number(process.env.PORT ?? "8781");
  const mock = await startMockServer({ port });
  console.log(
    `mock ark-memory listening on ${mock.url} (no API-key gate; Ctrl-C prints request count)`,
  );
  process.on("SIGINT", () => {
    console.log(`mock requests served: ${mock.getRequests()}`);
    void mock.stop().then(() => process.exit(0));
  });
}
