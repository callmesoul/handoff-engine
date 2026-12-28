import assert from "node:assert/strict";
import { mkdtemp, readdir, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { createSessionStarter, normalizeStartSession } from "../lib/start-session.js";

const envelope = { sourceSessionId: "session-source", requestId: "split-order-report", text: "在 /home/user/project 发单", title: "订单报表" };

function context() {
  const cwd = "\\\\wsl.localhost\\Ubuntu\\home\\user\\project";
  const sessions = new Map([["session-source", { session: { header: { cwd, agentPreset: "standard" } } }]]);
  const creates = [];
  const prompts = [];
  const renames = [];
  const attached = [];
  const workspace = { id: "workspace-current", defaultEnvironmentId: "env-current", async attachSession(id) { attached.push(id); } };
  const delivered = new Set();
  const ctx = {
    get(key) { return key === "agentPresets" ? { presetForSession() { return "custom-preset"; } } : undefined; },
    workingDirectory: { get(session) { return session.header.cwd; }, host() { return undefined; } },
    workspaceRegistry: { environments: { mainDirectory(id) { return id === workspace.defaultEnvironmentId ? cwd : undefined; } }, async resolveByPath(path) { return path === cwd ? workspace : undefined; }, get(id) { return id === workspace.id ? workspace : undefined; } },
    sessionController: {
      async resolveAgent(id) {
        return sessions.has(id) ? { agent: sessions.get(id) } : { error: Object.assign(new Error("session not found"), { code: "session/not-found" }) };
      },
      async create(request) {
        creates.push(request);
        sessions.set(request.sessionId, { session: { header: { cwd, agentPreset: request.agentPreset } } });
        return { sessionId: request.sessionId };
      },
      async rename(request) { renames.push(request); },
      async prompt(request, signal) {
        signal?.throwIfAborted();
        if (!delivered.has(request.requestId)) {
          delivered.add(request.requestId);
          prompts.push(request);
        }
        return { accepted: true };
      },
    },
  };
  return { ctx, creates, prompts, renames, attached, sessions, workspace, cwd };
}

async function fixture(t) {
  const dir = await mkdtemp(join(tmpdir(), "handoff-start-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const fake = context();
  return { ...fake, dir, start: createSessionStarter(fake.ctx, dir) };
}

test("normalization rejects caller-selected projects and malformed identifiers", () => {
  for (const body of [null, [], {}, { ...envelope, cwd: "/other" }, { ...envelope, workspaceId: "other" },
    { ...envelope, sourceSessionId: " " }, { ...envelope, requestId: "bad\nkey" },
    { ...envelope, text: " " }, { ...envelope, title: " " }]) {
    assert.equal(typeof normalizeStartSession(body).error, "string");
  }
  assert.deepEqual(normalizeStartSession(envelope), envelope);
});

test("creates an ordinary session in the real source workspace and inherits its preset", async (t) => {
  const { start, creates, prompts, workspace, attached, renames, dir, cwd } = await fixture(t);
  const result = await start(envelope);
  assert.equal(result.accepted, true);
  assert.match(result.sessionId, /^session-[0-9a-f-]{36}$/);
  assert.notEqual(result.sessionId, envelope.sourceSessionId);
  assert.equal(result.sourceSessionId, envelope.sourceSessionId);
  assert.equal(result.requestId, envelope.requestId);
  assert.equal(result.workspaceId, workspace.id);
  assert.equal(result.cwd, cwd);
  assert.deepEqual(creates, [{ sessionId: result.sessionId, workspaceId: workspace.id, agentPreset: "custom-preset" }]);
  assert.deepEqual(attached, [result.sessionId]);
  assert.deepEqual(renames, [{ sessionId: result.sessionId, title: envelope.title }]);
  assert.deepEqual(prompts[0].content, [{ type: "text", text: envelope.text }]);
  assert.equal(prompts[0].mode, "queue");
  const receipt = await readFile(join(dir, (await readdir(dir))[0]), "utf8");
  assert.ok(!receipt.includes(envelope.text), "receipt must not copy the prompt");
});

test("concurrent retries and plugin reload return one durable session and one prompt", async (t) => {
  const { start, ctx, dir, creates, prompts, renames } = await fixture(t);
  const results = await Promise.all(Array.from({ length: 5 }, () => start(envelope)));
  assert.ok(results.every((result) => result.sessionId === results[0].sessionId));
  assert.deepEqual(await createSessionStarter(ctx, dir)(envelope), results[0]);
  assert.equal(creates.length, 1);
  assert.equal(prompts.length, 1);
  assert.equal(renames.length, 1);
});

test("requestId reuse with changed text or title is rejected without creating another session", async (t) => {
  const { start, creates, prompts } = await fixture(t);
  await start(envelope);
  for (const changed of [{ ...envelope, text: "another task" }, { ...envelope, title: "another title" }]) {
    await assert.rejects(start(changed), { code: "handoff/request-conflict", status: 409 });
  }
  assert.equal(creates.length, 1);
  assert.equal(prompts.length, 1);
});

test("prompt failure retries the created session, including after plugin reload", async (t) => {
  const { start, ctx, dir, creates, prompts } = await fixture(t);
  const original = ctx.sessionController.prompt;
  ctx.sessionController.prompt = async () => { throw Object.assign(new Error("busy"), { code: "session/agent-busy" }); };
  let partial;
  await assert.rejects(start(envelope), (error) => { partial = error.sessionId; return error.code === "session/agent-busy"; });
  ctx.sessionController.prompt = original;
  const result = await createSessionStarter(ctx, dir)(envelope);
  assert.equal(result.sessionId, partial);
  assert.equal(creates.length, 1);
  assert.equal(prompts.length, 1);
});

test("lost prompt acknowledgement retries the same prompt id without redelivery", async (t) => {
  const { start, ctx, dir, creates, prompts, renames } = await fixture(t);
  const original = ctx.sessionController.prompt;
  ctx.sessionController.prompt = async (...args) => { await original(...args); throw new Error("response lost"); };
  await assert.rejects(start(envelope), /response lost/);
  ctx.sessionController.prompt = original;
  await createSessionStarter(ctx, dir)(envelope);
  assert.equal(creates.length, 1);
  assert.equal(prompts.length, 1);
  assert.equal(renames.length, 1);
});

test("a crash after create before acknowledgement recovers the reserved identity", async (t) => {
  const { start, ctx, dir, creates, prompts } = await fixture(t);
  const original = ctx.sessionController.create;
  ctx.sessionController.create = async (request) => { await original(request); throw new Error("create acknowledgement lost"); };
  await assert.rejects(start(envelope), /create acknowledgement lost/);
  ctx.sessionController.create = original;
  await createSessionStarter(ctx, dir)(envelope);
  assert.equal(creates.length, 1);
  assert.equal(prompts.length, 1);
});

test("a deleted partial session is not recreated or replaced on retry", async (t) => {
  const { start, ctx, dir, sessions, creates } = await fixture(t);
  ctx.sessionController.prompt = async () => { throw new Error("temporary failure"); };
  await assert.rejects(start(envelope));
  sessions.delete(creates[0].sessionId);
  await assert.rejects(createSessionStarter(ctx, dir)(envelope), { code: "session/not-found" });
  assert.equal(creates.length, 1);
});

test("missing source, unregistered workspace and remote execution fail before create", async (t) => {
  for (const mode of ["source", "workspace", "remote"]) {
    const { start, ctx, sessions, creates } = await fixture(t);
    if (mode === "source") sessions.clear();
    if (mode === "workspace") ctx.workspaceRegistry.resolveByPath = async () => undefined;
    if (mode === "remote") ctx.workingDirectory.host = () => ({ id: "ssh", cwd: "/remote" });
    await assert.rejects(start(envelope));
    assert.equal(creates.length, 0);
  }
});

test("corrupt durable receipts fail closed rather than minting a new session", async (t) => {
  const { start, ctx, dir, creates } = await fixture(t);
  await start(envelope);
  await writeFile(join(dir, (await readdir(dir))[0]), "bad json");
  await assert.rejects(createSessionStarter(ctx, dir)(envelope), SyntaxError);
  assert.equal(creates.length, 1);
});

test("cancellation before start creates neither session nor receipt", async (t) => {
  const { start, creates, dir } = await fixture(t);
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(start(envelope, controller.signal), { name: "AbortError" });
  assert.equal(creates.length, 0);
  assert.deepEqual(await readdir(dir), []);
});

test("supports the DSH 0.3 workspace.path API", async (t) => {
  const { start, ctx, cwd, creates, prompts } = await fixture(t);
  const legacy = { id: ctx.workspaceRegistry.get("workspace-current").id, path: cwd, async attachSession() {} };
  ctx.workspaceRegistry = { get: () => legacy, resolveByPath: async () => legacy };
  const result = await start(envelope);
  assert.equal(result.accepted, true);
  assert.equal(result.workspaceId, legacy.id);
  assert.equal(result.cwd, cwd);
  assert.equal(creates.length, 1);
  assert.equal(prompts.length, 1);
});

test("a shared main directory uses the source session's owning workspace", async (t) => {
  const { start, ctx, dir, cwd, creates, prompts, workspace } = await fixture(t);
  const other = { id: "workspace-other", defaultEnvironmentId: workspace.defaultEnvironmentId };
  const otherAttached = [];
  other.attachSession = async (id) => { otherAttached.push(id); };
  const owners = new Map([["session-source", other]]);
  const originalCreate = ctx.sessionController.create;
  ctx.sessionController.create = async (request) => {
    const value = await originalCreate(request);
    owners.set(value.sessionId, ctx.workspaceRegistry.get(request.workspaceId));
    return value;
  };
  ctx.workspaceRegistry = {
    environments: ctx.workspaceRegistry.environments,
    resolveBySession: (id) => owners.get(id),
    resolveByPath: async () => workspace,
    get: (id) => id === workspace.id ? workspace : other,
  };
  const result = await start(envelope);
  assert.equal(result.workspaceId, other.id);
  assert.equal(result.cwd, cwd);
  assert.equal(creates[0].workspaceId, other.id);
  assert.deepEqual(otherAttached, [result.sessionId]);
  assert.equal(prompts.length, 1);
});

test("shared-directory reorder during retry keeps the reserved session", async (t) => {
  const { start, ctx, dir, creates, prompts, workspace } = await fixture(t);
  const other = { id: "workspace-other", defaultEnvironmentId: workspace.defaultEnvironmentId, async attachSession() {} };
  const owners = new Map();
  const originalCreate = ctx.sessionController.create;
  ctx.sessionController.create = async (request) => {
    const value = await originalCreate(request);
    owners.set(value.sessionId, ctx.workspaceRegistry.get(request.workspaceId));
    return value;
  };
  let firstByPath = workspace;
  ctx.workspaceRegistry = {
    environments: ctx.workspaceRegistry.environments,
    resolveBySession: (id) => owners.get(id),
    resolveByPath: async () => firstByPath,
    get: (id) => id === workspace.id ? workspace : other,
  };
  const originalPrompt = ctx.sessionController.prompt;
  ctx.sessionController.prompt = async () => { throw new Error("temporary failure"); };
  await assert.rejects(start(envelope), /temporary failure/);
  ctx.sessionController.prompt = originalPrompt;
  firstByPath = other;
  const result = await createSessionStarter(ctx, dir)(envelope);
  assert.equal(result.sessionId, creates[0].sessionId);
  assert.equal(creates.length, 1);
  assert.equal(prompts.length, 1);
});
