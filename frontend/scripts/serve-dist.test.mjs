import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer, request } from "node:http";
import { createInterface } from "node:readline";
import { test } from "node:test";

const loopback = "127.0.0.1";

function startFrontend(t, target) {
  const child = spawn(process.execPath, ["scripts/serve-dist.mjs"], {
    cwd: new URL("../", import.meta.url),
    env: { ...process.env, HOST: loopback, PORT: "0", VITE_API_PROXY_TARGET: target },
    stdio: ["ignore", "pipe", "pipe"],
  });
  const exited = once(child, "close");
  t.after(async () => {
    child.kill();
    await exited;
  });

  let stderr = "";
  child.stderr.setEncoding("utf8").on("data", (chunk) => {
    stderr += chunk;
  });
  const lines = createInterface({ input: child.stdout });
  const listening = new Promise((resolve) => {
    lines.on("line", (line) => {
      const match = /Frontend listening on http:\/\/127\.0\.0\.1:(\d+)/.exec(line);
      if (match) resolve({ port: Number(match[1]) });
    });
  });
  return Promise.race([listening, exited.then(([code]) => ({ code, stderr }))]);
}

async function startUpstream(t, handler) {
  const upstream = createServer(handler);
  upstream.listen(0, loopback);
  t.after(() => {
    upstream.close();
    upstream.closeAllConnections();
  });
  await once(upstream, "listening");
  return upstream.address().port;
}

async function readBody(message) {
  const chunks = [];
  for await (const chunk of message) chunks.push(chunk);
  return Buffer.concat(chunks).toString();
}

function send(port, path, { method = "GET", headers, body } = {}) {
  const outgoing = request({ hostname: loopback, port, path, method, headers });
  const incoming = once(outgoing, "response").then(([response]) => response);
  outgoing.setTimeout(3000, () => outgoing.destroy(new Error(`Timed out requesting ${path}`)));
  outgoing.end(body);
  return incoming;
}

test("refuses invalid configured API origins during startup", { timeout: 10000 }, async (t) => {
  for (const target of [
    "",
    "not an origin",
    "ftp://localhost",
    "http://localhost:65536",
    "http://user@localhost",
    "http://localhost/service",
    "http://localhost/?",
    "http://localhost/#",
  ]) {
    const result = await startFrontend(t, target);
    assert.equal(result.code, 1, JSON.stringify(target));
    assert.match(result.stderr, /VITE_API_PROXY_TARGET must be an HTTP or HTTPS origin/);
  }
});

test(
  "uses the configured upstream and serves SSR and static routes",
  { timeout: 10000 },
  async (t) => {
    const seen = [];
    const upstreamPort = await startUpstream(t, async (incoming, response) => {
      seen.push({
        method: incoming.method,
        path: incoming.url,
        host: incoming.headers.host,
        body: await readBody(incoming),
      });
      response.writeHead(201, { "content-type": "text/plain" });
      response.end("fixture upstream");
    });
    const frontend = await startFrontend(t, `http://${loopback}:${upstreamPort}/`);
    assert.ok(frontend.port, frontend.stderr);

    const rejected = await send(frontend.port, "/api/items#fragment");
    assert.equal(rejected.statusCode, 400);
    await readBody(rejected);

    const ssr = await send(frontend.port, "/");
    assert.equal(ssr.statusCode, 200);
    assert.match(await readBody(ssr), /<title>Repo Deep Research<\/title>/);
    const staticAsset = await send(frontend.port, "/robots.txt");
    assert.equal(staticAsset.statusCode, 200);
    assert.match(await readBody(staticAsset), /User-agent:/);
    const outsidePrefix = await send(frontend.port, "/apiculture");
    assert.equal(outsidePrefix.statusCode, 404);
    await readBody(outsidePrefix);
    assert.deepEqual(seen, []);

    const result = await send(frontend.port, "/api/catalog/../items?tag=one%20two&tag=three", {
      method: "POST",
      headers: { host: "frontend.example", "content-type": "application/json" },
      body: '{"name":"example"}',
    });
    assert.equal(result.statusCode, 201);
    assert.equal(await readBody(result), "fixture upstream");

    const root = await send(frontend.port, "/api?check=1");
    assert.equal(root.statusCode, 201);
    await readBody(root);
    assert.deepEqual(seen, [
      {
        method: "POST",
        path: "/items?tag=one%20two&tag=three",
        host: `${loopback}:${upstreamPort}`,
        body: '{"name":"example"}',
      },
      { method: "GET", path: "/?check=1", host: `${loopback}:${upstreamPort}`, body: "" },
    ]);
  },
);

test(
  "streams before the upstream ends and closes upstream on disconnect",
  { timeout: 10000 },
  async (t) => {
    let upstreamResponse;
    let disconnected;
    const upstreamPort = await startUpstream(t, (_incoming, response) => {
      upstreamResponse = response;
      disconnected = once(response, "close");
      response.writeHead(200, { "content-type": "text/event-stream" });
      response.write("data: first\n\n");
    });
    const frontend = await startFrontend(t, `http://${loopback}:${upstreamPort}`);
    assert.ok(frontend.port, frontend.stderr);

    const streamed = await send(frontend.port, "/api/stream");
    assert.equal(streamed.statusCode, 200);
    assert.equal(streamed.headers["content-type"], "text/event-stream");
    const [first] = await once(streamed, "data");
    assert.equal(first.toString(), "data: first\n\n");
    assert.equal(upstreamResponse.writableEnded, false);

    streamed.destroy();
    await disconnected;
    assert.equal(upstreamResponse.writableEnded, false);
  },
);

test("reports a broken upstream stream as incomplete", { timeout: 10000 }, async (t) => {
  let upstreamResponse;
  const upstreamPort = await startUpstream(t, (_incoming, response) => {
    upstreamResponse = response;
    response.writeHead(200, { "content-type": "text/event-stream" });
    response.write("data: first\n\n");
  });
  const frontend = await startFrontend(t, `http://${loopback}:${upstreamPort}`);
  assert.ok(frontend.port, frontend.stderr);

  const streamed = await send(frontend.port, "/api/stream");
  const [first] = await once(streamed, "data");
  assert.equal(first.toString("utf8"), "data: first\n\n");
  const aborted = once(streamed, "aborted");
  const closed = new Promise((resolve) => streamed.once("close", resolve));
  streamed.on("error", () => {});
  upstreamResponse.destroy();
  await aborted;
  await closed;
  assert.equal(streamed.complete, false);
});
