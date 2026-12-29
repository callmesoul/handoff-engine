/**
 * The panel proxy chain, for real: host half → spawned Python engine → JSON back.
 *
 * This is the one test that proves the two halves agree on route names and shapes.
 * It needs a Python with `handoff` importable; when that is unavailable the test
 * skips instead of failing, so `node --test` stays usable on any machine.
 *
 * Override with HANDOFF_STUDIO_TEST_PYTHON / HANDOFF_STUDIO_TEST_PYTHONPATH.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer, request } from "node:http";
import { existsSync } from "node:fs";
import { once } from "node:events";
import { mkdtemp, rm } from "node:fs/promises";
import { homedir, tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { spawn, spawnSync } from "node:child_process";

import { apply, ROUTE } from "../lib/index.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const ENGINE_DIR = join(HERE, "..", "engine");
const PYTHON = process.env.HANDOFF_STUDIO_TEST_PYTHON || "python";
const PYTHONPATH = process.env.HANDOFF_STUDIO_TEST_PYTHONPATH || "";
// The import probe and the plugin-spawned engine must see the same package.
if (PYTHONPATH) process.env.PYTHONPATH = PYTHONPATH;
const STORE_ROOT =
  process.env.HANDOFF_STUDIO_TEST_ROOT || process.env.HANDOFF_ROOT || join(homedir(), "code", "handoff-store");

/**
 * Boot a minimal fake Cordis ctx with a real HTTP listener and the plugin applied.
 * Returns the ctx plus the route handler and an async disposer for the effects.
 */
async function bootPlugin(dir, enginePort, token = "e2e-token", storeRoot = STORE_ROOT) {
  const routes = [];
  const effects = [];
  const server = createServer((req, res) => routes[0]?.handler(req, res));
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;

  const ctx = {
    webServer: {
      port,
      host: "127.0.0.1",
      getOrigin: () => `http://127.0.0.1:${port}`,
      register: (route) => {
        routes.push(route);
        return () => {};
      },
    },
    sessionController: { modelCatalog: async () => ({ default: {}, groups: [], routableProviders: [] }) },
    agentLoop: {},
    logger: { info: () => {}, warn: () => {}, debug: () => {} },
    on: () => () => {},
    effect: (factory) => {
      effects.push(factory());
      return () => {};
    },
  };

  apply(ctx, {
    token,
    tokenFile: join(dir, "handoff-studio.token"),
    endpointFile: join(dir, "handoff-studio.json"),
    loopbackOnly: true,
    maxBodyBytes: 4 * 1024 * 1024,
    panelProxy: true,
    enginePort,
    pythonPath: PYTHON,
    engineRoot: storeRoot,
    engineModulePath: ENGINE_DIR,
    runTimeoutMs: 30_000,
  });

  const dispose = async () => {
    for (const effect of effects) {
      try {
        await effect?.();
      } catch {
        /* ignore */
      }
    }
    await new Promise((resolve) => server.close(resolve));
  };
  return { ctx, port, dispose };
}

/** Wait until /api/state answers through the plugin proxy, up to `tries` * 250ms. */
async function waitForEngine(port, tries = 60) {
  let lastError = "";
  for (let i = 0; i < tries; i += 1) {
    const response = await fetch(`http://127.0.0.1:${port}${ROUTE}/panel/api/state`);
    if (response.ok) return await response.json();
    lastError = `${response.status} ${await response.text()}`;
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error(`engine did not come up: ${lastError}`);
}

/** True when the chosen interpreter can import the handoff package. */
function pythonReady() {
  if ((PYTHON.includes("/") || PYTHON.includes("\\")) && !existsSync(PYTHON)) return false;
  const probe = spawnSync(PYTHON, ["-c", "import handoff, jsonschema"], {
    env: { ...process.env, PYTHONPATH },
    encoding: "utf8",
  });
  return probe.status === 0;
}

function freePort() {
  return new Promise((resolve) => {
    const probe = createServer();
    probe.listen(0, "127.0.0.1", () => {
      const { port } = probe.address();
      probe.close(() => resolve(port));
    });
  });
}

test("the panel proxy reaches a real studio engine", async (t) => {
  if (!pythonReady()) {
    t.skip(`python with handoff not available (${PYTHON})`);
    return;
  }

  const dir = await mkdtemp(join(tmpdir(), "studio-e2e-"));
  const enginePort = await freePort();
  const { port, dispose } = await bootPlugin(dir, enginePort);

  t.after(async () => {
    try {
      await dispose();
      await assert.rejects(fetch(`http://127.0.0.1:${enginePort}/api/studio/models`, {
        signal: AbortSignal.timeout(2000),
      }), "the engine launched by this plugin must release its listener");
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  // 引擎是懒启动的：第一条代理请求会拉起它，所以要给它一点时间
  const body = await waitForEngine(port);
  // 面板真正依赖的字段
  assert.equal(body.default_executor, "dsh");
  assert.deepEqual(body.executors_order, ["dsh", "codex", "zcode"]);
  assert.ok(body.executors && "dsh" in body.executors);
  assert.ok(Array.isArray(body.projects));

  // 任务列表也能通
  const tasks = await fetch(`http://127.0.0.1:${port}${ROUTE}/panel/api/tasks`);
  assert.equal(tasks.status, 200);
  const list = await tasks.json();
  assert.ok(Array.isArray(list.tasks));
});

test("engine startup failure returns its error without waiting for the parent pipe", async (t) => {
  if (!pythonReady()) {
    t.skip(`python with handoff not available (${PYTHON})`);
    return;
  }
  const dir = await mkdtemp(join(tmpdir(), "studio-e2e-bad-config-"));
  const { port, dispose } = await bootPlugin(dir, await freePort(), "e2e-token", dir);
  t.after(async () => {
    await dispose();
    await rm(dir, { recursive: true, force: true });
  });
  const response = await fetch(`http://127.0.0.1:${port}${ROUTE}/panel/api/state`);
  assert.equal(response.status, 503);
  assert.match((await response.json()).error, /studio 引擎退出（code 2）：配置加载失败/);
});

test("approval proxy rejects cross-origin/simple requests before forwarding", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "studio-approve-"));
  const writes = [];
  const engine = createServer((req, res) => {
    if (req.method === "POST") writes.push({ path: req.url, proof: req.headers["x-handoff-studio-approval"] });
    req.resume();
    res.setHeader("content-type", "application/json");
    res.setHeader("server", "handoff-studio/0.1 Python/test");
    res.end(JSON.stringify({ ok: true, default_executor: "dsh", executors_order: ["dsh"], models: [] }));
  });
  await new Promise((resolve) => engine.listen(0, "127.0.0.1", resolve));
  const { port, dispose } = await bootPlugin(dir, engine.address().port);
  t.after(async () => {
    await dispose();
    await new Promise((resolve) => engine.close(resolve));
    await rm(dir, { recursive: true, force: true });
  });
  const origin = `http://127.0.0.1:${port}`;
  const taskPath = "/api/tasks/ho-20261226-01ARZ3NDEKTSV4RRFFQ69G5FAV/conversation/approve";
  const submit = (headers) => fetch(`${origin}${ROUTE}/panel${taskPath}`, {
    method: "POST", headers, body: JSON.stringify({ message_id: "01ARZ3NDEKTSV4RRFFQ69G5FAV" }),
  });
  assert.equal((await submit({ origin: "https://untrusted.invalid", "content-type": "text/plain" })).status, 403);
  assert.equal((await submit({ origin: "https://untrusted.invalid", "content-type": "application/json" })).status, 403);
  assert.equal((await submit({ origin, "sec-fetch-site": "cross-site", "content-type": "application/json" })).status, 403);
  const wrongHost = await new Promise((resolve, reject) => {
    const raw = request(`${origin}${ROUTE}/panel${taskPath}`, {
      method: "POST", headers: { origin, host: "wrong.invalid", "content-type": "application/json" },
    }, (response) => {
      response.resume();
      resolve(response.statusCode);
    });
    raw.on("error", reject);
    raw.end("{}");
  });
  assert.equal(wrongHost, 403);
  assert.deepEqual(writes, []);
  assert.equal((await submit({ origin, "sec-fetch-site": "same-origin", "content-type": "application/json" })).status, 200);
  assert.deepEqual(writes, [{ path: taskPath, proof: "1" }]);
});

// Use a separate child: a listener in this test process would be excluded by
// the old Windows implementation even though its ownership check is wrong.
for (const reusable of [false, true]) {
  test(reusable ? "a reused engine survives plugin unload" : "an unrelated listener survives a port conflict", async (t) => {
    const dir = await mkdtemp(join(tmpdir(), "studio-e2e-listener-"));
    const listener = spawn(process.execPath, ["-e", `
      const server = require('node:http').createServer((req, res) => {
        res.setHeader('content-type', 'application/json');
        if (${reusable}) res.setHeader('server', 'handoff-studio/0.1 Python/test');
        res.end(JSON.stringify({ models: [], status: 'external listener' }));
      });
      server.listen(0, '127.0.0.1', () => console.log(server.address().port));
    `], { stdio: ["ignore", "pipe", "inherit"], windowsHide: true });
    const closed = once(listener, "close");
    let dispose;
    t.after(async () => {
      await dispose?.();
      if (listener.exitCode === null && listener.signalCode === null) listener.kill();
      await closed;
      await rm(dir, { recursive: true, force: true });
    });
    const portText = await Promise.race([
      once(listener.stdout, "data").then(([data]) => String(data).trim()),
      closed.then(() => { throw new Error("fixture listener exited before binding"); }),
    ]);
    const enginePort = Number(portText);
    assert.ok(Number.isInteger(enginePort) && enginePort > 0);
    const plugin = await bootPlugin(dir, enginePort);
    dispose = plugin.dispose;
    const response = await fetch(`http://127.0.0.1:${plugin.port}${ROUTE}/panel/api/state`);
    if (reusable) {
      assert.equal(response.status, 200);
      assert.equal((await response.json()).status, "external listener");
    } else {
      assert.equal(response.status, 503);
      assert.match((await response.json()).error, /端口 .*已被占用/);
    }
    await dispose();
    dispose = undefined;
    const external = await fetch(`http://127.0.0.1:${enginePort}/api/studio/models`);
    assert.equal((await external.json()).status, "external listener");
  });
}
