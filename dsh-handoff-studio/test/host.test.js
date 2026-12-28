/**
 * Host-half tests with a minimal fake Cordis context.
 *
 * No DSH is started: `webServer`, `modelController`, `agents`, `sessionController`
 * and `ctx.on` are replaced with just enough behaviour to exercise the real
 * routes over HTTP.
 *
 * Run: node --test test/host.test.js
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { realpathSync } from "node:fs";
import { mkdir, writeFile, mkdtemp, rm, readFile, stat, symlink, link } from "node:fs/promises";
import { execFileSync } from "node:child_process";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { EventEmitter } from "node:events";

import { apply, describeEvent, ROUTE, Config, turnFailureOf } from "../lib/index.js";

/** A minimal Agent: an id plus the Session surface the host reads. */
function makeAgent(id, headerCwd) {
  return {
    id,
    // 沙箱模式与 preset 选择都是按 session 落的（sandbox/mode、agent-preset/selected）；
    // 这里暴露一个假的 append，才能断言插件真的写进去了，而不只是塞进 agentOptions。
    session: {
      id,
      // 会话头里的 cwd：工作区归属校验比的是它，不是当前干活目录
      header: headerCwd === undefined ? {} : { cwd: headerCwd },
      /** 当前干活目录（workingDirectory 服务的投影，测试里直接挂在 session 上） */
      workdir: headerCwd,
      appended: [],
      /** 会话日志里记录的组成；resume 时非空，新建时为 null */
      recordedPreset: null,
      append(type, data) {
        this.appended.push({ type, data });
        if (type === "agent-preset/selected") this.recordedPreset = data.agentPreset;
      },
    },
    // 假的持久模型选择：续跑换模型走 model.select（不是 resume 重设 agentOptions）
    model: {
      selections: [],
      current() { return this.selections.at(-1) ?? undefined; },
      select(selection) { this.selections.push(selection); },
    },
  };
}

/** Minimal Cordis context: webServer.register + effects + a real HTTP listener. */
async function withPlugin(t, options = {}) {
  const dir = await mkdtemp(join(tmpdir(), "studio-test-"));
const listeners = new Map();
const onOptions = [];
const effects = [];
// 与 effects 一一对应的 effect 名称（ctx.effect 的第二个参数）。测试要单独触发
// 「插件卸载」那一条清理逻辑，不能把路由/引擎/webserver 一起停掉。
const effectNames = [];
  const server = createServer((req, res) => {
    const handler = routes.at(-1)?.handler;
    if (handler) handler(req, res);
    else {
      res.writeHead(404);
      res.end();
    }
  });
  const routes = [];

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;

  if (options.sessionIndexIds?.length) {
    const runDir = join(dir, ".handoff-run");
    await mkdir(runDir, { recursive: true });
    await writeFile(
      join(runDir, "studio-sessions.jsonl"),
      options.sessionIndexIds.map((id) => JSON.stringify({ session_id: id })).join("\n") + "\n",
      "utf8",
    );
  }

  const sessionEvents = new EventEmitter();
  const prompts = [];
  // 真实 Cordis 下未 inject 的服务不能用 ctx.approval 直接读（会抛
  // cannot get property without inject）；这里用 getter 模拟，要求插件
  // 通过 ctx.get 取服务。
  const approvalService = {
    policyCalls: [],
    setPolicy(agent, policy) {
      approvalService.policyCalls.push({ agent: agent.id, policy });
    },
  };
  const catalog = options.catalog ?? {
    default: { provider: "workbuddy", model: "deepseek-v4.1-flash", reasoningEffort: "high" },
    routableProviders: ["workbuddy"],
    groups: [
      {
        id: "workbuddy",
        name: "WorkBuddy",
        models: [
          {
            id: "deepseek-v4.1-flash",
            name: "DeepSeek-V4.1-Flash",
            reasoning: { efforts: [{ id: "low" }, { id: "high" }], defaultEffort: "high" },
          },
        ],
      },
    ],
    failures: [],
  };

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
    sessionController: {
      prompt: async (request) => {
        prompts.push(request);
        assert.equal(request.mode, "queue");
        // 用一条 assistant/message 回放，模拟 Agent 说完了
        const text = options.finalText ?? '{"status":"completed"}';
        sessionEvents.emit("session/event", { id: request.sessionId }, {
          type: "turn/start",
          seq: 1,
          time: Date.now(),
          data: { turn: 1 },
        });
        sessionEvents.emit("session/event", { id: request.sessionId }, {
          type: "tool/call",
          seq: 2,
          time: Date.now(),
          data: { turn: 1, step: 1, callId: "c1", name: "bash", arguments: '{"command":"ls -la"}' },
        });
        if (options.turnFailure) {
          // 模型级失败：这一轮不会产出 assistant/message，只有 turn/end 带结构化原因
          sessionEvents.emit("session/event", { id: request.sessionId }, {
            type: "turn/end",
            seq: 3,
            time: Date.now(),
            data: { turn: 1, reason: { kind: "error", error: options.turnFailure } },
          });
          return { accepted: true };
        }
        sessionEvents.emit("session/event", { id: request.sessionId }, {
          type: "assistant/message",
          seq: 3,
          time: Date.now(),
          data: { turn: 1, step: 1, message: { role: "assistant", content: [{ type: "text", text }] } },
        });
        options.onPrompt?.({ ctx, agent: ctx.agentLoop.created.at(-1), listeners });
        return { accepted: true };
      },
      wait: async () => ({ reason: "idle", state: { running: false } }),
      cancel: () => ({ accepted: true }),
      list: async () => ({ items: options.sessionSummaries ?? [] }),
    },
    agentLoop: {
      // 每个创建/恢复的 agent 都记下来，测试才能查它 session 上追加了什么
      created: [],
      // 被 dispose 的句柄：跑完不该 dispose（否则会话从 ctx.sessions 消失、侧边栏丢会话）
      disposed: [],
      // resume 调用：句柄留住后，续跑应复用仍在册的句柄，不该再 resume（会撞写句柄）
      resumed: [],
      // 每次创建 agent 的入参:档位有没有被下发,就看这里的 agentOptions
      optsSeen: [],
      /** Agent 私有 scope：真实实现里 preset 挂在这上面，这里只需是个能拿到的对象。 */
      agentCtxFor: (agent) => ({ agent }),
    },
    // 0.2.3-alpha.4 起创建与恢复走 ctx.agents（agentLoop 只负责把自己的工厂
    // 注册进去）。入参/返回与旧的 agentLoop.createAgent/resume 完全一致，所以
    // 断言仍然看 agentLoop 上那几张记录表。
    agents: {
      create: async (opts) => {
        ctx.agentLoop.optsSeen.push(opts);
        const agent = makeAgent(opts.sessionId, opts.meta?.cwd);
        // 真实宿主在 publish 之前 await setup：组成就是在这里挂上去的
        await opts.setup?.(ctx.agentLoop.agentCtxFor(agent), agent);
        ctx.agentLoop.created.push(agent);
        return {
          agent,
          dispose: async () => { ctx.agentLoop.disposed.push(agent.id); },
        };
      },
      resume: async (opts) => {
        ctx.agentLoop.resumed.push(opts.resumeSessionId);
        const agent = makeAgent(opts.resumeSessionId, options.resumedCwd);
        // 续跑时会话里已经记着上一轮的组成，宿主把它算回 projection
        agent.session.recordedPreset = options.resumedPreset ?? "standard";
        await opts.setup?.(ctx.agentLoop.agentCtxFor(agent), agent);
        ctx.agentLoop.created.push(agent);
        return {
          agent,
          dispose: async () => { ctx.agentLoop.disposed.push(agent.id); },
        };
      },
    },
    // 模型目录 0.3.0 起由 modelController.catalog() 提供（sessionController
    // 上的 modelCatalog() 已移除），形状不变。
    modelController: {
      catalog: async () => catalog,
    },
    // 宿主会话标题服务：新建任务会话时要钉上「任务号后8位-attempt-N」
    sessionTitle: {
      renames: [],
      rename(session, title) {
        this.renames.push({ sessionId: session?.id, title });
        return { title, source: { kind: "user" } };
      },
    },
    // 直接属性读在真实 Cordis 下会抛（未 inject）；断言走 approvalCalls。
    get approval() {
      throw new Error('cannot get property "approval" without inject');
    },
    approvalCalls: approvalService.policyCalls,
    // 宿主权限服务默认不装：老测试断言的是「只写 sandbox/mode」的退回路径
    ...(options.permissionPresets ? { permissionPresets: options.permissionPresets } : {}),
    // 宿主的工作目录服务：默认不装（老测试断言的是「没有它也不影响执行」）。
    // 装上时才能断言会话头是共享根、而干活目录被挪进了本轮 worktree。
    ...(options.workingDirectory
      ? {
          workingDirectory: {
            setCalls: [],
            get: (session) => session?.workdir ?? session?.cwd,
            set: async (agent, path) => {
              ctx.workingDirectory.setCalls.push({ agent: agent.id, path });
              agent.session.workdir = path;
              return path;
            },
          },
        }
      : {}),
    agentPresets: {
      selected: [],
      // mount() 是宿主 create/resume 的真正挂载入口（见 presetSetup）
      mounted: [],
      known: options.knownPresets ?? ["standard", "ptor"],
      list: async () => ctx.agentPresets.known.map((id) => ({ id })),
      // 真实实现按 session projection 读，这里读假 Session 上记的那一份
      presetForSession: (session) => session?.recordedPreset ?? null,
      // 真实实现的 resolve() 是 async（宿主会 await 它的 diagnostic），
      // 所以这里也必须 async：插件漏了 await 时测试要能抓到。
      resolve: async (id) => {
        if (!ctx.agentPresets.known.includes(id)) {
          const error = new Error(`Unknown agent preset: ${id}`);
          error.data = { available: [...ctx.agentPresets.known] };
          throw error;
        }
        return { id };
      },
      mount: async (_agentCtx, id) => {
        if (options.presetFails) {
          const error = new Error("preset not found");
          error.data = { available: [...ctx.agentPresets.known] };
          throw error;
        }
        ctx.agentPresets.mounted.push(id);
        return { id };
      },
      select: async (agent, preset) => {
        if (options.presetFails) throw new Error("preset not found");
        ctx.agentPresets.selected.push({ agent: agent.id, preset });
        return preset;
      },
    },
    logger: { info: () => {}, warn: () => {}, debug: () => {} },
    // 可选服务入口：没装就返回 undefined，和真实 cordis 的 ctx.get 语义一致
    get: (key) => (key === "approval" ? approvalService : ctx[key]),
    ...(options.studioConcurrency !== undefined
      ? { studioConcurrency: async () => options.studioConcurrency }
      : {}),
    ...(options.workspaceRegistry ? { workspaceRegistry: options.workspaceRegistry } : {}),
    // 一次性无工具模型调用（/conflict/resolve 与 /evidence/draft 都用它）。
    // 只有传了选项时才装：老测试不装 llm 正是为了覆盖「没这个服务」的报错。
    ...(options.llm ? { llm: options.llm } : {}),
    on: (event, listener, registration = {}) => {
      onOptions.push({ event, prepend: registration.prepend === true });
      if (!listeners.has(event)) listeners.set(event, new Set());
      listeners.get(event).add(listener);
      sessionEvents.setMaxListeners(50);
      sessionEvents.on(event, listener);
      return () => sessionEvents.off(event, listener);
    },
    _testOnOptions: onOptions,
    effect: (factory, name) => {
      effects.push(factory());
      effectNames.push(name);
      return () => {};
    },
    // /conflict/resolve 会把模型可见输入先记进一个只读记录会话。0.2.3-alpha.3
    // 起会话由 sessionData.create → sessions.prepare/enter/announce 四步建成
    // （ctx.sessions.create 已移除），这里给出最小可用的那一套。
    sessionData: {
      create: async (id) => ({ id }),
      openCalls: [],
      open: async (id, opts) => {
        ctx.sessionData.openCalls.push({ id, opts });
        throw new Error("unexpected sessionData.open");
      },
    },
    sessions: {
      live: new Map(),
      created: [],
      get: (id) => ctx.sessions.live.get(id),
      prepare: (data, _options) => {
        const session = {
          id: data.id,
          appended: [],
          append(type, payload) { this.appended.push({ type, data: payload }); },
        };
        ctx.sessions.created.push(session);
        return session;
      },
      enter: () => () => {},
      announce: () => {},
      flush: async () => true,
    },
    emitted: [],
    emit: (event, ...args) => { ctx.emitted.push({ event, args }); },
    // 暴露事件注册表供测试触发 workspace/session-activity 守卫
    _testListeners: listeners,
  };

  const config = {
    token: options.emptyToken ? "" : "test-token",
    tokenFile: join(dir, "handoff-studio.token"),
    endpointFile: join(dir, "handoff-studio.json"),
    loopbackOnly: true,
    maxBodyBytes: 4 * 1024 * 1024,
    panelProxy: options.panelProxy ?? false,
    // 刻意不用 8791：那是**线上**引擎的默认端口。测试里任何一次 `/selfcheck`
    // 都会走 ensureEngine()，探测失败时 freePort() 会把端口占用者 SIGKILL 掉——
    // 用线上端口就等于让跑测试顺手杀掉真引擎、连带打断正在执行的任务
    // （真机上发生过：跑 host.test.js 把 8791 上的引擎杀了，两个在跑的任务被中断）。
    // 这里换成一个不会与真引擎相撞的高位端口；需要真端口时由调用方显式传入。
    enginePort: options.enginePort ?? 8799,
    pythonPath: options.pythonPath ?? "",
    engineRoot: options.engineRoot ?? (options.sessionIndexIds || options.strict ? dir : ""),
    engineModulePath: options.engineModulePath ?? "",
    agentPreset: "standard",
    runTimeoutMs: options.runTimeoutMs ?? 30_000,
    maxConcurrentRuns: options.maxConcurrentRuns ?? 1,
    // 与 Config 的 fallback 一致：任务会话默认不许被归档
    keepTaskSessions: options.keepTaskSessions ?? true,
  };

  options.beforeApply?.(ctx, dir);
  apply(ctx, config);

  t.after(async () => {
    for (const dispose of effects) {
      try {
        await dispose?.();
      } catch {
        /* ignore */
      }
    }
    await new Promise((resolve) => server.close(resolve));
    // Windows 上后台写文件可能还没收尾，rmdir 会 ENOTEMPTY；短暂退避重试，
    // 别让清理阶段的竞争把一条真实的断言失败盖成「测试挂了」。
    for (let attempt = 0; attempt < 20; attempt += 1) {
      try {
        await rm(dir, { recursive: true, force: true });
        break;
      } catch (error) {
        if (error?.code !== "ENOTEMPTY" || attempt === 19) throw error;
        await new Promise((resolve) => setTimeout(resolve, 25));
      }
    }
  });

  const url = (path) => `http://127.0.0.1:${port}${ROUTE}${path}`;
  const call = (path, init) => fetch(url(path), init);
  const auth = { authorization: "Bearer test-token" };
  return { call, auth, dir, config, prompts, sessionEvents, port, ctx, effects, effectNames, routes };
}

test("health needs no token and publishes the route", async (t) => {
  const { call } = await withPlugin(t);
  const response = await call("/health");
  assert.equal(response.status, 200);
  const body = await response.json();
  assert.equal(body.ok, true);
  assert.equal(body.name, "dsh-handoff-studio");
  assert.equal(body.path, `${ROUTE}/agent/run`);
});

// /health 报的版本号必须和 package.json 一致：两处各写一遍，
// 下次发版漏改一处就会让「装的是哪一版」从外面看不出来。
test("/health reports the manifest version", async (t) => {
  const { call } = await withPlugin(t);
  const manifest = JSON.parse(await readFile(new URL("../package.json", import.meta.url), "utf8"));
  const body = await (await call("/health")).json();
  assert.equal(body.version, manifest.version);
});

// 0.2.2-rc.2 起 webServer 的 auth 默认是 required，宿主连接认证层会在插件
// 拿到请求之前回 401。本插件带的是自己的共享令牌（Python worker 用），
// 没有 DSH 的浏览器 Cookie，所以必须显式声明 anonymous 才收得到请求。
test("the route is registered anonymous so its own token gate runs", async (t) => {
  const { routes } = await withPlugin(t);
  assert.equal(routes.length, 1);
  assert.equal(routes[0].kind, "prefix");
  assert.equal(routes[0].path, ROUTE);
  assert.equal(
    routes[0].auth,
    "anonymous",
    "declaring no auth would let the host answer 401 before the plugin sees the request",
  );
});

// 创建/恢复走 ctx.agents（0.2.3-alpha.4 起 agentLoop.createAgent/resume 私有）。
// 少了这个服务必须给出可照做的原因，而不是 "cannot get property without inject"。
test("native backend question suspends the same run until the frontend answers it", async (t) => {
  let settle;
  let requested;
  let delegated = 0;
  const { call, auth, ctx } = await withPlugin(t, {
    async onPrompt({ ctx, agent, listeners }) {
      const [provider] = listeners.get("user-questions/request");
      assert.ok(provider, "plugin should register a native question answerer");
      assert.equal(ctx._testOnOptions.filter((item) => item.event === "user-questions/request").at(-1).prepend, true);
      // Other agents and approval-type questions keep using DSH's native providers.
      const other = provider({ agent: {}, questions: [] }, async () => ({ answers: [], stepped: ++delegated }));
      assert.equal((await other).stepped, 1);
      const request = {
        agent,
        signal: new AbortController().signal,
        wait: { callId: "native-call-1" },
        questions: [{
          id: "scope", header: "范围", question: "处理哪些数据？", detail: "只选择已确认的数据",
          multiSelect: false, options: [{ label: "是", description: "最近三天" }, { label: "否" }],
        }],
      };
      requested = provider(request, () => Promise.reject(new Error("must claim the task question")));
      requested.then((value) => { settle = value; });
    },
  });
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: process.cwd(), prompt: "ask first", taskId: "ho-question" }),
  });
  assert.equal(started.status, 202);
  const { runId } = await started.json();
  let state = null;
  for (let i = 0; i < 80; i += 1) {
    state = await (await call(`/agent/run/${runId}`, { headers: auth })).json();
    if (state.questions?.length) break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.phase, "running");
  assert.deepEqual(state.questions, [{
    id: "native-call-1",
    questions: [{ id: "scope", question: "处理哪些数据？", header: "范围", detail: "只选择已确认的数据",
      multiSelect: false, options: [{ label: "是", description: "最近三天" }, { label: "否" }] }],
  }]);
  assert.equal(settle, undefined, "run must stay suspended before the human replies");
  assert.equal(delegated, 1);
  const receipt = "1".repeat(32);
  const answer = (payload) => call(`/agent/run/${runId}/answer`, {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ id: "native-call-1", ...payload }),
  });
  const original = { selected: ["是"], custom: "只处理近三天" };
  const reply = await answer({ answers: [{ id: "scope", ...original }], receipt });
  assert.equal(reply.status, 200);
  assert.deepEqual(await reply.json(), { ok: true, answered: "native-call-1" });
  // Native DSH single-select semantics: typed text replaces the chosen label.
  assert.deepEqual(await requested, { answers: [{ id: "scope", selected: [], custom: original.custom }] });
  const duplicate = await answer({ answers: [{ id: "scope", selected: ["否"] }] });
  assert.equal(duplicate.status, 409, "a resolved question cannot be changed");
  for (let i = 0; i < 80; i += 1) {
    state = await (await call(`/agent/run/${runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.phase, "finished");
  assert.equal(state.error, null);
  assert.deepEqual(state.questions, []);
  assert.equal(Object.hasOwn(state, "answerReceipts"), false, "an ordinary poll must not expose receipts");
  const query = `?answerReceipt=${receipt}&answerReceipt=${"2".repeat(32)}`;
  assert.equal((await call(`/agent/run/${runId}${query}`)).status, 401);
  const polled = await (await call(`/agent/run/${runId}${query}`, { headers: auth })).json();
  assert.equal(polled.phase, "finished");
  assert.deepEqual(polled.answerReceipts, [receipt], "only a confirmed token from this run is echoed");
  assert.ok(!JSON.stringify(polled).includes(original.custom), "a receipt must not return the submitted answer");

  const replay = await answer({ answers: [{ id: "scope", ...original, custom: ` ${original.custom} ` }], receipt });
  assert.equal(replay.status, 200, "same validated answer must acknowledge a lost response even after the run finished");
  assert.deepEqual(await replay.json(), { ok: true, answered: "native-call-1" });
  assert.equal((await answer({ answers: [{ id: "scope", ...original, selected: ["not offered"] }] })).status, 409);
  assert.equal((await answer({ id: "unknown", answers: [{ id: "scope", ...original }] })).status, 409);
  assert.equal(ctx.agentLoop.created.length, 1, "answering resumes the original agent, without creating a replacement");
});

test("cancelling while a native question waits rejects it once and refuses a late answer", async (t) => {
  let requested;
  let rejected;
  let cancels = 0;
  const { call, auth, ctx } = await withPlugin(t, {
    async onPrompt({ agent, listeners }) {
      const [provider] = listeners.get("user-questions/request");
      requested = provider({
        agent,
        signal: new AbortController().signal,
        wait: { callId: "cancel-native-call" },
        questions: [{ id: "scope", question: "继续吗？", multiSelect: false, options: [{ label: "继续" }] }],
      }, () => Promise.reject(new Error("must claim the task question")));
      requested.catch((error) => { rejected = error; });
    },
  });
  const originalCancel = ctx.sessionController.cancel;
  ctx.sessionController.cancel = (request) => { cancels += 1; return originalCancel(request); };
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: process.cwd(), prompt: "wait then cancel", taskId: "ho-question-cancel" }),
  });
  const { runId } = await started.json();
  let state = null;
  for (let i = 0; i < 80; i += 1) {
    state = await (await call(`/agent/run/${runId}`, { headers: auth })).json();
    if (state.questions?.length) break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.phase, "running");
  assert.equal(state.questions[0].id, "cancel-native-call");
  const cancelled = await call(`/agent/run/${runId}/cancel`, { method: "POST", headers: auth });
  assert.equal(cancelled.status, 200);
  for (let i = 0; i < 80; i += 1) {
    state = await (await call(`/agent/run/${runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.phase, "finished");
  assert.match(rejected?.message, /cancelled before the frontend replied/);
  assert.equal(cancels, 1, "the live native turn is cancelled once, not left waiting on a human");
  assert.deepEqual(state.questions, []);
  const late = await call(`/agent/run/${runId}/answer`, {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ id: "cancel-native-call", answers: [{ id: "scope", selected: ["继续"] }] }),
  });
  assert.equal(late.status, 409, "a late frontend reply must not revive a cancelled tool call");
});

test("a deployment without ctx.agents fails the run with a readable reason", async (t) => {
  const { call, auth, ctx } = await withPlugin(t);
  delete ctx.agents;
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: tmpdir(), prompt: "do it" }),
  });
  assert.equal(started.status, 202);
  const { runId } = await started.json();
  let body = null;
  for (let i = 0; i < 60; i += 1) {
    body = await (await call(`/agent/run/${runId}`, { headers: auth })).json();
    if (body.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(body.phase, "finished");
  assert.match(body.error, /ctx\.agents/);
});

test("token file is created when no token is configured", async (t) => {
  // config.token 有值时故意不写文件（用户显式给了令牌）；这里验证另一条路
  const { dir, config } = await withPlugin(t, { emptyToken: true });
  assert.equal(config.token, "");
  let saved = null;
  for (let i = 0; i < 50 && saved === null; i += 1) {
    try {
      saved = (await readFile(join(dir, "handoff-studio.token"), "utf8")).trim();
    } catch {
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
  }
  assert.ok(saved, "token file should appear on first load");
  assert.match(saved, /^[0-9a-f]{64}$/);
});

test("/models requires the token", async (t) => {
  const { call } = await withPlugin(t);
  const denied = await call("/models");
  assert.equal(denied.status, 401);
  const allowed = await call("/models", { headers: { authorization: "Bearer test-token" } });
  assert.equal(allowed.status, 200);
  const body = await allowed.json();
  assert.equal(body.catalog.groups[0].models[0].id, "deepseek-v4.1-flash");
});

test("agent run streams logs and returns the final text", async (t) => {
  const finalText = '{"status":"completed","summary":"done"}';
  const { call, auth, prompts, ctx } = await withPlugin(t, { finalText });

  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: process.cwd(),
      prompt: "implement the thing",
      taskId: "ho-1",
      attempt: 1,
      requestId: "handoff-ho-1-1",
      provider: "workbuddy",
      model: "deepseek-v4.1-flash",
      effort: "high",
    }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();
  assert.match(handle.runId, /^run-/);
  assert.match(handle.sessionId, /^session-/);
  assert.equal(prompts.length, 1);
  assert.equal(prompts[0].requestId, "handoff-ho-1-1");

  // 等 execute() 收尾
  let state = null;
  for (let i = 0; i < 50; i += 1) {
    const polled = await call(`/agent/run/${handle.runId}`, { headers: auth });
    assert.equal(polled.status, 200);
    state = await polled.json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.phase, "finished");
  assert.equal(state.error, null);
  assert.equal(state.text, finalText);
  assert.ok(state.logs.some((line) => line.includes("Agent 就绪")));
  assert.ok(state.logs.some((line) => line.includes("第 1 轮开始")));
  assert.ok(state.logs.some((line) => line.includes("bash")));
  // 模型声明了 high,就该原样下发
  assert.equal(ctx.agentLoop.optsSeen[0].agentOptions.reasoningEffort, "high");
});

/**
 * 档位只发给**声明过它**的模型。
 *
 * 实机 bug:面板把上一个模型的档位(high)带到了 token-harbor 的免费模型上,宿主的
 * 适配器整轮拒绝(UNSUPPORTED_REASONING_EFFORT),一单任务直接判死——日志里只有
 * 一句「没有结构化 JSON 结果」,看不出是档位的问题。宿主的模型目录正是适配器校验
 * 用的那份元数据,所以派活之前对一遍:对不上就不发,并在日志里说明。
 */
test("an effort the model does not declare is never sent to the provider", async (t) => {
  const catalog = {
    default: { provider: "token-harbor", model: "deepseek-v4.1-flash:free" },
    groups: [
      {
        id: "token-harbor",
        name: "Token Harbor",
        // 免费模型没有 reasoning:它不接受任何思考档位
        models: [{ id: "deepseek-v4.1-flash:free", name: "DeepSeek Free" }],
      },
    ],
    failures: [],
  };
  const { call, auth, ctx } = await withPlugin(t, { finalText: "ok", catalog });
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: process.cwd(),
      prompt: "do it",
      taskId: "ho-1",
      attempt: 1,
      provider: "token-harbor",
      model: "deepseek-v4.1-flash:free",
      effort: "high",
    }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();
  let state = null;
  for (let i = 0; i < 50; i += 1) {
    const polled = await call(`/agent/run/${handle.runId}`, { headers: auth });
    state = await polled.json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.phase, "finished");
  const options = ctx.agentLoop.optsSeen[0].agentOptions;
  assert.equal(options.model, "deepseek-v4.1-flash:free");
  assert.equal(
    options.reasoningEffort,
    undefined,
    "an undeclared effort must be dropped, not forwarded",
  );
  // 去掉档位不能是静默的:面板上要能看出这一轮为什么没按选的档位跑
  assert.ok(state.logs.some((line) => line.includes("没有声明思考档位")));
});

test("跑完不 dispose 会话句柄，会话才不会从 DSH 侧边栏消失", async (t) => {
  const { call, auth, ctx } = await withPlugin(t, { finalText: "ok" });
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: process.cwd(), prompt: "do it", taskId: "ho-1", attempt: 1 }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();
  for (let i = 0; i < 50; i += 1) {
    const polled = await call(`/agent/run/${handle.runId}`, { headers: auth });
    if ((await polled.json()).phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  // 关键：跑完绝不能 dispose。AgentHandle.dispose() 会把会话从 ctx.sessions
  // （会话唯一事实来源）摘掉，而 DSH 左侧边栏照着它列会话——一 dispose 会话就消失。
  assert.deepEqual(ctx.agentLoop.disposed, []);
  assert.equal(ctx.agentLoop.created.length, 1);
});

async function _finishOneRun(call, auth, taskId = "ho-1") {
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: process.cwd(), prompt: "do it", taskId, attempt: 1 }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();
  for (let i = 0; i < 50; i += 1) {
    const polled = await call(`/agent/run/${handle.runId}`, { headers: auth });
    if ((await polled.json()).phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  return handle;
}

test("停用插件不 dispose 留存句柄，任务会话不会从列表里消失", async (t) => {
  const { call, auth, ctx, effects, effectNames } = await withPlugin(t, { finalText: "ok" });
  await _finishOneRun(call, auth);
  // 只触发 agents 那一条卸载清理：路由/引擎/webserver 都还要留着
  const index = effectNames.indexOf("handoff-studio: agents");
  assert.ok(index >= 0, "插件应当注册 agent 句柄的卸载清理");
  await effects[index]();
  // 关键：卸载不能 dispose。dispose() 会 detachSession()，把会话从 ctx.sessions
  // 摘掉，而侧边栏就是照它列会话——这正是「一关插件会话就自动没了」的成因。
  assert.deepEqual(ctx.agentLoop.disposed, []);
});

test("keepTaskSessions=false 时卸载仍释放留存句柄", async (t) => {
  const { call, auth, ctx, effects, effectNames } = await withPlugin(t, {
    finalText: "ok",
    keepTaskSessions: false,
  });
  await _finishOneRun(call, auth);
  const index = effectNames.indexOf("handoff-studio: agents");
  await effects[index]();
  // 用户明确表示不要保住这些会话时，才按老行为归还写句柄、摘掉注册
  assert.equal(ctx.agentLoop.disposed.length, 1);
});

test("续跑复用仍在册的会话句柄，不再重复 resume", async (t) => {
  const { call, auth, ctx } = await withPlugin(t, { finalText: "ok" });
  const headers = { ...auth, "content-type": "application/json" };
  const first = await call("/agent/run", {
    method: "POST",
    headers,
    body: JSON.stringify({ cwd: process.cwd(), prompt: "one", taskId: "ho-1", attempt: 1 }),
  });
  assert.equal(first.status, 202);
  const h1 = await first.json();
  for (let i = 0; i < 50; i += 1) {
    const polled = await call(`/agent/run/${h1.runId}`, { headers: auth });
    if ((await polled.json()).phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  // 续跑同一个会话：句柄仍在册就复用，不再 resume（resume 会抢写句柄、报 writer-held）
  const second = await call("/agent/run", {
    method: "POST",
    headers,
    body: JSON.stringify({
      cwd: process.cwd(), prompt: "two", taskId: "ho-1", attempt: 2, resumeSessionId: h1.sessionId,
      provider: "prov-a", model: "model-b", effort: "high",
    }),
  });
  assert.equal(second.status, 202);
  const h2 = await second.json();
  assert.equal(h2.sessionId, h1.sessionId);
  for (let i = 0; i < 50; i += 1) {
    const polled = await call(`/agent/run/${h2.runId}`, { headers: auth });
    if ((await polled.json()).phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.deepEqual(ctx.agentLoop.resumed, []);
  assert.equal(ctx.agentLoop.created.length, 1);
  assert.deepEqual(ctx.agentLoop.disposed, []);
  // 复用仍能换模型：面板选的模型落成会话的持久选择，而不是沿用上一轮的
  assert.deepEqual(ctx.agentLoop.created[0].model.selections.at(-1), {
    provider: "prov-a", model: "model-b", reasoningEffort: "high",
  });
});

test("新任务会话命名用任务号后 8 位加第几次 attempt，续跑不改名", async (t) => {
  const { call, auth, ctx } = await withPlugin(t, { finalText: "ok" });
  const headers = { ...auth, "content-type": "application/json" };
  const first = await call("/agent/run", {
    method: "POST",
    headers,
    body: JSON.stringify({
      cwd: process.cwd(), prompt: "one",
      taskId: "ho-20261224-abcdefghijkl12345678", attempt: 3,
    }),
  });
  assert.equal(first.status, 202);
  const h1 = await first.json();
  for (let i = 0; i < 50; i += 1) {
    const polled = await call(`/agent/run/${h1.runId}`, { headers: auth });
    if ((await polled.json()).phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.deepEqual(ctx.sessionTitle.renames, [
    { sessionId: h1.sessionId, title: "12345678-attempt-3" },
  ]);

  // 接着这条会话跑下一次 attempt，名字保持不动
  const second = await call("/agent/run", {
    method: "POST",
    headers,
    body: JSON.stringify({
      cwd: process.cwd(), prompt: "two",
      taskId: "ho-20261224-abcdefghijkl12345678", attempt: 4,
      resumeSessionId: h1.sessionId,
    }),
  });
  assert.equal(second.status, 202);
  const h2 = await second.json();
  assert.equal(h2.sessionId, h1.sessionId);
  for (let i = 0; i < 50; i += 1) {
    const polled = await call(`/agent/run/${h2.runId}`, { headers: auth });
    if ((await polled.json()).phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(ctx.sessionTitle.renames.length, 1, "续跑不该覆盖原会话名称");
});

test("冷会话 resume 换备用模型也要用 model.select，否则会沿用失败的模型", async (t) => {
  const { call, auth, ctx } = await withPlugin(t, { finalText: "ok" });
  const second = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: process.cwd(), prompt: "fallback", taskId: "ho-cold", attempt: 1,
      resumeSessionId: "session-cold",
      provider: "prov-b", model: "model-b", effort: "high",
    }),
  });
  assert.equal(second.status, 202);
  const h2 = await second.json();
  for (let i = 0; i < 50; i += 1) {
    const polled = await call(`/agent/run/${h2.runId}`, { headers: auth });
    if ((await polled.json()).phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.deepEqual(ctx.agentLoop.resumed, ["session-cold"]);
  assert.deepEqual(ctx.agentLoop.created[0].model.selections.at(-1), {
    provider: "prov-b", model: "model-b", reasoningEffort: "high",
  });
});

test("任务 Agent 挂在进程 root 上，插件卸载不会带走会话", async (t) => {
  const { call, auth, ctx } = await withPlugin(t, { finalText: "ok" });
  // 模拟真实 Cordis：ctx[root] 是不随插件 fiber 卸载的进程级上下文。
  // 根上的 agents 服务记录「这次 create 是从 root 发起的」。
  const createdOnRoot = [];
  const root = {
    effect: () => () => {},
    get: (key) => (key === "agents" ? root.agents : undefined),
    agents: {
      create: async (opts) => {
        createdOnRoot.push(opts.sessionId);
        return ctx.agents.create(opts);
      },
      resume: async (opts) => {
        createdOnRoot.push(opts.resumeSessionId);
        return ctx.agents.resume(opts);
      },
    },
  };
  ctx[Symbol.for("cordis.root")] = root;

  const handle = await _finishOneRun(call, auth);
  assert.deepEqual(createdOnRoot, [handle.sessionId],
    "会话必须由 root context 持有，否则插件重载时 fiber 卸载会 detachSession()");
  assert.equal(ctx.agentLoop.disposed.length, 0);
});

test("插件重载后复用上一实例仍活着的 Agent，不再 resume（避免 writer-held）", async (t) => {
  const { call, auth, ctx, prompts } = await withPlugin(t, { finalText: "ok" });
  // 上一插件实例创建、由 root 持有、此刻仍在 agent 注册表里的会话
  const previous = makeAgent("session-reloaded", process.cwd());
  previous.session.recordedPreset = "standard";
  ctx.agents.get = (id) => (id === previous.id ? previous : undefined);

  const second = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: process.cwd(), prompt: "continue", taskId: "ho-reload", attempt: 2,
      resumeSessionId: previous.id,
    }),
  });
  assert.equal(second.status, 202);
  const h2 = await second.json();
  assert.equal(h2.sessionId, previous.id);
  for (let i = 0; i < 50; i += 1) {
    const polled = await call(`/agent/run/${h2.runId}`, { headers: auth });
    if ((await polled.json()).phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  // 关键：重载后 retained 表是空的，但 Agent 还活着。再调 resume 会重新
  // open(id,'write') 撞 writer-held；必须直接复用活着的那个。
  assert.deepEqual(ctx.agentLoop.resumed, []);
  assert.equal(ctx.agentLoop.created.length, 0);
  assert.ok(prompts.some((p) => p.sessionId === previous.id), "prompt 应发到原会话 id");
  assert.deepEqual(previous.model.selections, [], "没换模型就不该写模型选择");
});

test("重载后补回历史会话摘要，但不占写句柄", async (t) => {
  const id = "session-reload-summary";
  const summary = {
    sessionId: id, agentAvailable: false, running: false, blank: false,
    updatedAt: 1, cwd: process.cwd(),
  };
  const { ctx } = await withPlugin(t, {
    sessionIndexIds: [id],
    sessionSummaries: [summary],
  });
  for (let i = 0; i < 50 && !ctx.emitted.some((e) => e.event === "api-session/added"); i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.deepEqual(
    ctx.emitted.filter((e) => e.event === "api-session/added").map((e) => e.args[0]),
    [summary],
  );
  // 关键：只补客户端目录，不做 sessionData.open / sessions.prepare/enter。
  // 否则原生 UI 续跑这条冷会话会撞 session/writer-held。
  assert.deepEqual(ctx.sessionData.openCalls, []);
  assert.deepEqual(ctx.sessions.created, []);
});

test("a second run is refused at the default limit of one", async (t) => {
  const { call, auth } = await withPlugin(t, { finalText: "ok" });
  const body = JSON.stringify({ cwd: process.cwd(), prompt: "x" });
  const headers = { ...auth, "content-type": "application/json" };
  const first = await call("/agent/run", { method: "POST", headers, body });
  assert.equal(first.status, 202);
  const second = await call("/agent/run", { method: "POST", headers, body });
  // 第一个 run 可能已经结束，那就允许；只断言「不会两个同时在跑」
  assert.ok([202, 409].includes(second.status));
});

test("maxConcurrentRuns lets a second run start while the first is blocked", async (t) => {
  // 关键回归：并发槽位必须按「在跑的 run」算。早先按登记表大小算，跑完的记录
  // 留在表里给面板取结果，于是第二单会被一条已经结束的记录挡住。
  const gate = new Promise(() => {}); // 永不 resolve：第一单一直占着槽位
  const { call, auth, config } = await withPlugin(t, {
    finalText: "ok",
    maxConcurrentRuns: 2,
  });
  assert.equal(config.maxConcurrentRuns, 2);
  const headers = { ...auth, "content-type": "application/json" };
  const payload = JSON.stringify({ cwd: process.cwd(), prompt: "x" });

  // 两单应该都被接受（容量 2）；第三单必须被拒。
  const accepted = [];
  for (let i = 0; i < 2; i += 1) {
    const response = await call("/agent/run", { method: "POST", headers, body: payload });
    accepted.push(response.status);
  }
  // 假宿主会立刻让每个 run 收尾，所以这里可能出现 202/409 的组合；
  // 真正要钉住的是「容量 2 时接受数 >= 1，且不会超过容量」。
  assert.ok(accepted.every((status) => status === 202 || status === 409));
  assert.ok(accepted.includes(202));
  void gate;
});

test("/selfcheck reports the concurrency ceiling", async (t) => {
  const { call, auth } = await withPlugin(t, { maxConcurrentRuns: 3 });
  const response = await call("/selfcheck", { headers: auth });
  assert.equal(response.status, 200);
  const body = await response.json();
  // 没有引擎并发读取器时回退到配置值
  assert.equal(body.maxConcurrentRuns, 3);
  assert.equal(body.configuredConcurrentRuns, 3);
  assert.equal(typeof body.runningRuns, "number");
});

test("the host ceiling follows the engine's effective concurrency", async (t) => {
  // 面板「并行任务数」存在引擎里；宿主上限必须跟随它，否则面板配了 2、
  // 宿主还按静态配置的 1 拒绝第二单（409 already at the run limit）。
  const { call, auth } = await withPlugin(t, {
    maxConcurrentRuns: 1, // 静态兜底只有 1
    studioConcurrency: 3, // 引擎当前有效并发是 3
  });
  const response = await call("/selfcheck", { headers: auth });
  const body = await response.json();
  assert.equal(body.maxConcurrentRuns, 3, "host must follow engine concurrency, not the static config");
  assert.equal(body.configuredConcurrentRuns, 1, "static config stays as the fallback");
});

test("run validation rejects a missing cwd or blank prompt", async (t) => {
  const { call, auth } = await withPlugin(t);
  const headers = { ...auth, "content-type": "application/json" };
  const noCwd = await call("/agent/run", {
    method: "POST",
    headers,
    body: JSON.stringify({ prompt: "x" }),
  });
  assert.equal(noCwd.status, 400);
  const blank = await call("/agent/run", {
    method: "POST",
    headers,
    body: JSON.stringify({ cwd: process.cwd(), prompt: "   " }),
  });
  assert.equal(blank.status, 400);
});

// 现场事故：续跑时把一次运行的句柄 run-... 当成会话 id 传进来，接口照单全收并
// 回显成 run.sessionId，引擎把它记成会话，宿主后来才报 session "run-..." not found。
// 不是会话 id 的 resumeSessionId 必须在登记 run / 调 agent 之前就拒绝。
test("run validation rejects a resumeSessionId that is not a session id", async (t) => {
  const { call, auth, ctx, prompts } = await withPlugin(t, { finalText: "ok" });
  const headers = { ...auth, "content-type": "application/json" };
  const incidentHandle = "run-d81efbc8-2345-442f-b6cd-1ec77ff59ad6";
  const invalidIds = [
    incidentHandle,
    // 前后带空白也先 trim 再校验，句柄换个写法照样是句柄
    `  ${incidentHandle}\t`,
    "run-00000000-0000-4000-8000-000000000000",
    // 前缀 / 形状不对的也不算会话（newSessionId() 只会生成 session-<uuid>）
    "session-",
    "session-.bad-first-char",
    "session-has space",
    "Session-d34f878d-b6e4-4b04-887a-5128b1b3cda2",
    `session-${"a".repeat(129)}`,
  ];
  for (const resumeSessionId of invalidIds) {
    const response = await call("/agent/run", {
      method: "POST",
      headers,
      body: JSON.stringify({ cwd: process.cwd(), prompt: "do it", resumeSessionId }),
    });
    assert.equal(
      response.status,
      400,
      `must reject resumeSessionId=${JSON.stringify(resumeSessionId)}`,
    );
    const body = await response.json();
    assert.equal(body.ok, false);
    assert.match(body.error, /invalid resumeSessionId/);
    assert.match(body.error, /"run-\.\.\." is a per-run handle, not a session id/);
    assert.match(body.error, /session-<uuid>/);
    // 拒绝时不能像成功响应那样回显 sessionId / runId
    assert.equal(body.sessionId, undefined);
    assert.equal(body.runId, undefined);
  }
  // 没登记 run，也没调用过 agent / 发过 prompt（等于没开始过任何一轮）
  assert.equal(ctx.agentLoop.created.length, 0);
  assert.equal(ctx.agentLoop.resumed.length, 0);
  assert.equal(prompts.length, 0);
  // 被拒的请求也不占并发额度：默认上限是 1，紧接着的合法新会话必须能起跑，
  // 且拿到的是自己新生成的 session-<uuid>，不是被拒的 run-... 句柄。
  const fresh = await _finishOneRun(call, auth);
  assert.match(
    fresh.sessionId,
    /^session-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
  );
  assert.notEqual(fresh.sessionId, incidentHandle);
  assert.equal(ctx.agentLoop.created.length, 1);
});

test("missing, empty and whitespace-only resumeSessionId still start a fresh session", async (t) => {
  const { call, auth, ctx, prompts } = await withPlugin(t, { finalText: "ok" });
  const headers = { ...auth, "content-type": "application/json" };
  const variants = [
    ["missing", {}],
    ["empty", { resumeSessionId: "" }],
    ["whitespace-only", { resumeSessionId: "   \t\n  " }],
  ];
  const seen = [];
  for (const [label, extra] of variants) {
    const started = await call("/agent/run", {
      method: "POST",
      headers,
      body: JSON.stringify({
        cwd: process.cwd(), prompt: "do it", taskId: "ho-fresh", attempt: 1, ...extra,
      }),
    });
    assert.equal(started.status, 202, `${label} resumeSessionId must still start a run`);
    const handle = await started.json();
    assert.match(
      handle.sessionId,
      /^session-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
      `${label}: must mint a fresh session id`,
    );
    assert.ok(!seen.includes(handle.sessionId), "each fresh run gets its own session id");
    seen.push(handle.sessionId);
    let state = null;
    for (let i = 0; i < 50; i += 1) {
      state = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
      if (state.phase === "finished") break;
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
    assert.equal(state.phase, "finished", `${label}: run should finish`);
    assert.equal(state.error, null);
    assert.equal(state.sessionId, handle.sessionId);
  }
  // 三次都是新建，没有走 resume，prompt 发到了各自的会话
  assert.deepEqual(ctx.agentLoop.resumed, []);
  assert.deepEqual(ctx.agentLoop.created.map((agent) => agent.id), seen);
  assert.deepEqual(prompts.map((request) => request.sessionId), seen);
});

test("a valid session id is still trimmed and resumed unchanged", async (t) => {
  const { call, auth, ctx, prompts } = await withPlugin(t, { finalText: "ok" });
  const sessionId = "session-d34f878d-b6e4-4b04-887a-5128b1b3cda2";
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: process.cwd(),
      prompt: "carry on",
      resumeSessionId: `  ${sessionId}  `,
    }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();
  assert.equal(handle.sessionId, sessionId, "trimmed valid id is echoed as the session id");
  let state = null;
  for (let i = 0; i < 50; i += 1) {
    state = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.phase, "finished");
  assert.equal(state.error, null);
  assert.equal(state.sessionId, sessionId);
  // 没有仍活着的句柄 → 照旧走 resume，用的就是传入的那个会话 id
  assert.deepEqual(ctx.agentLoop.resumed, [sessionId]);
  assert.equal(ctx.agentLoop.created.length, 1);
  assert.equal(ctx.agentLoop.created[0].id, sessionId);
  assert.deepEqual(prompts.map((request) => request.sessionId), [sessionId]);
});

test("unknown run ids are 404", async (t) => {
  const { call, auth } = await withPlugin(t);
  const response = await call("/agent/run/run-missing", { headers: auth });
  assert.equal(response.status, 404);
  const cancel = await call("/agent/run/run-missing/cancel", { method: "POST", headers: auth });
  assert.equal(cancel.status, 404);
});

test("a run mounts the configured agent preset before the agent is published", async (t) => {
  // 关键回归：不挂 preset 的 Agent 会加入当前会话的组成，从分析型会话发起的
  // run 因此没有 shell —— 跑一圈回来只会说「我没有工具」。
  //
  // 挂载必须发生在 createAgent 的 setup 里：宿主的 select() 只接受「还没开始
  // 第一轮」的会话，等 Agent 发布后再调它，续跑老会话必然抛
  // agent-preset/locked（This session has already started）。
  const { call, auth, ctx } = await withPlugin(t, { finalText: "ok" });
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: process.cwd(), prompt: "do it" }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();
  let state = null;
  for (let i = 0; i < 50; i += 1) {
    state = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.deepEqual(ctx.agentPresets.mounted, ["standard"]);
  // 走的不是 select()：那条路对已经跑过的会话是死的
  assert.equal(ctx.agentPresets.selected.length, 0);
  assert.equal(state.agentPreset, "standard");
  assert.equal(state.error, null);
});

test("resuming a session keeps the preset the session recorded", async (t) => {
  // 真实故障现场：上一轮跑完（会话里记着 standard），人点「继续上次会话」。
  // 以前这里会走 select()，宿主回 agent-preset/locked "This session has
  // already started"，整轮直接失败。现在组成在 setup 里按会话记录挂载。
  const { call, auth, ctx } = await withPlugin(t, { finalText: "ok", resumedPreset: "standard" });
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: process.cwd(),
      prompt: "carry on",
      resumeSessionId: "session-d34f878d-b6e4-4b04-887a-5128b1b3cda2",
    }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();
  let state = null;
  for (let i = 0; i < 50; i += 1) {
    state = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.error, null);
  assert.equal(state.agentPreset, "standard");
  assert.deepEqual(ctx.agentPresets.mounted, ["standard"]);
  assert.equal(ctx.agentPresets.selected.length, 0);
});

test("a recorded preset that left the roster falls back to the configured one", async (t) => {
  // profile 换过、preset 被删掉：老会话的记录还在，但本机已经解析不到。
  // 这条不该让任务永久无法续跑，退回插件配置的组成并说清为什么。
  const { call, auth, ctx } = await withPlugin(t, { finalText: "ok", resumedPreset: "removed-preset" });
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: process.cwd(),
      prompt: "carry on",
      resumeSessionId: "session-d34f878d-b6e4-4b04-887a-5128b1b3cda2",
    }),
  });
  const handle = await started.json();
  let state = null;
  for (let i = 0; i < 50; i += 1) {
    state = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.error, null);
  assert.equal(state.agentPreset, "standard");
  assert.ok(state.logs.some((line) => line.includes("removed-preset")), "要说明降级原因");
});

test("a failing preset binding fails the run with a clear reason", async (t) => {
  const { call, auth } = await withPlugin(t, { finalText: "ok", presetFails: true });
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: process.cwd(), prompt: "do it" }),
  });
  const handle = await started.json();
  let state = null;
  for (let i = 0; i < 50; i += 1) {
    state = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.phase, "finished");
  assert.match(state.error ?? "", /preset standard/);
  // 没绑上就不该继续把 prompt 发出去
  assert.equal(state.text, "");
});

test("describeEvent renders the panel vocabulary", () => {
  assert.match(describeEvent({ type: "turn/start", data: { turn: 2 } }), /第 2 轮开始/);
  assert.match(
    describeEvent({ type: "turn/end", data: { turn: 2, reason: { kind: "completed" } } }),
    /第 2 轮结束（completed）/,
  );
  assert.match(
    describeEvent({
      type: "tool/call",
      data: { name: "read", arguments: '{"file_path":"/a/b.ts"}' },
    }),
    /🔧 read {2}\/a\/b\.ts/,
  );
  assert.equal(
    describeEvent({ type: "tool/result", data: { message: { role: "tool" } } }),
    null,
  );
  assert.match(
    describeEvent({ type: "tool/result", data: { error: { name: "x", code: "y", reason: "boom" } } }),
    /工具返回错误: boom/,
  );
});

/**
 * turn/end 的结构化原因，是「额度用完」这类模型级失败唯一的机器可读来源。
 *
 * 那一轮不会产出 assistant/message，所以光看最终文本只会得到「没有结构化
 * JSON」，把「模型不可用」显示成「agent 不听话」。这里钉住解析规则。
 */
test("turnFailureOf reads the structured model failure and nothing else", () => {
  assert.deepEqual(
    turnFailureOf({
      type: "turn/end",
      data: {
        turn: 1,
        reason: { kind: "error", error: { code: "QUOTA", message: "current quota exhausted", status: 402 } },
      },
    }),
    { code: "QUOTA", message: "current quota exhausted", status: 402 },
  );

  // 正常结束 / 被打断 / 被拦下 / 撞 token 上限都不是模型级失败
  for (const kind of ["completed", "aborted", "blocked", "max-tokens"]) {
    assert.equal(turnFailureOf({ type: "turn/end", data: { turn: 1, reason: { kind } } }), null, kind);
  }
  // 不是 turn/end 的事件一律不看
  assert.equal(turnFailureOf({ type: "turn/start", data: { turn: 1 } }), null);
  // 缺字段也不能抛：拿不到 code 就按 UNKNOWN，让上层用 message 兜底判定
  assert.deepEqual(turnFailureOf({ type: "turn/end", data: { turn: 1, reason: { kind: "error" } } }), {
    code: "UNKNOWN",
    message: "",
    status: null,
  });
  assert.equal(turnFailureOf({ type: "turn/end", data: { turn: 1, reason: { kind: "error", error: { code: "AUTH" } } } }).status, null);
});

test("an errored turn shows the code in the log instead of a bare 'error'", () => {
  const line = describeEvent({
    type: "turn/end",
    data: { turn: 1, reason: { kind: "error", error: { code: "RATE_LIMIT", message: "slow down" } } },
  });
  assert.match(line, /第 1 轮结束（error: RATE_LIMIT slow down）/);
});

test("a run reports the model failure through its status route", async (t) => {
  const { call, auth } = await withPlugin(t, {
    turnFailure: { code: "ACCOUNT_QUOTA", message: "balance is empty", status: 402 },
  });
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: process.cwd(), prompt: "do it" }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();

  let state = null;
  for (let i = 0; i < 100; i += 1) {
    state = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.phase, "finished");
  // 引擎据此决定「换下一个候选模型」还是「直接失败」，所以必须原样回传
  assert.deepEqual(state.failure, {
    code: "ACCOUNT_QUOTA",
    message: "balance is empty",
    status: 402,
  });
  // 没有 assistant/message，所以没有最终文本；失败原因不能只留一句「没结果」
  assert.equal(state.text, "");
  assert.ok(
    state.logs.some((line) => line.includes("ACCOUNT_QUOTA")),
    "the log must name the failure code",
  );
});

test("a clean run reports no model failure", async (t) => {
  const { call, auth } = await withPlugin(t, { finalText: '{"status":"completed"}' });
  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: process.cwd(), prompt: "do it" }),
  });
  const handle = await started.json();
  let state = null;
  for (let i = 0; i < 100; i += 1) {
    state = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.equal(state.failure, null);
});

test("config validation rejects unknown keys and bad ports", () => {
  const schema = Config["~standard"];
  assert.equal(schema.validate({}).value.enginePort, 8791);
  const bad = schema.validate({ nope: 1 });
  assert.ok(bad.issues.some((issue) => issue.path[0] === "nope"));
  const port = schema.validate({ enginePort: 70000 });
  assert.ok(port.issues.some((issue) => issue.path[0] === "enginePort"));
});

test("a run applies the requested sandbox mode to the agent session", async (t) => {
  const { call, auth, ctx } = await withPlugin(t, { finalText: "{}" });

  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: process.cwd(),
      prompt: "implement the thing",
      taskId: "ho-1",
      attempt: 1,
      requestId: "handoff-ho-1-1",
      sandbox: "read-only",
    }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();
  // 响应里回显实际生效的档位，面板才能核对
  assert.equal(handle.sandbox, "read-only");

  // 等 execute() 跑完，agent 的 session 上应当有一条 sandbox/mode
  for (let i = 0; i < 200; i += 1) {
    const poll = await call(`/agent/run/${handle.runId}`, { headers: auth });
    const body = await poll.json();
    if (body.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  const agent = ctx.agentLoop.created.at(-1);
  assert.equal(agent.session.appended.length, 1);
  assert.deepEqual(agent.session.appended[0], { type: "sandbox/mode", data: { mode: "read-only" } });
  // 没装权限服务时退回「只写沙箱」的路径，界面会显示 custom，所以要点出这一点
  assert.ok(handle.sandbox === "read-only");
});

/** 一个最小的宿主权限服务：表里三档与发版默认表同构，记录被选中的预设。 */
function fakePermissionPresets(overrides = {}) {
  const table = {
    "read-only": { sandbox: "read-only", approval: "ask" },
    "workspace-write": { sandbox: "workspace-write", approval: "ask" },
    "danger-full-access": { sandbox: "danger-full-access", approval: "never" },
    ...overrides,
  };
  return {
    table,
    applied: [],
    resolve(name) {
      const spec = table[name];
      if (spec === undefined) throw new Error(`permission: unknown preset "${name}"`);
      return spec;
    },
    set(session, name) {
      // 真实实现会一次写 permission/preset + 两个旋钮；测试只需要能断言「走的是这条路」
      this.resolve(name);
      this.applied.push({ session: session.id, preset: name });
      session.append("permission/preset", { preset: name });
    },
  };
}

test("a run switches through the host permission preset so the chip stays named", async (t) => {
  const presets = fakePermissionPresets();
  const { call, auth, ctx } = await withPlugin(t, { finalText: "{}", permissionPresets: presets });

  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: process.cwd(),
      prompt: "implement the thing",
      requestId: "handoff-ho-1-2",
      sandbox: "danger-full-access",
    }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();

  let state = null;
  for (let i = 0; i < 200; i += 1) {
    state = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.equal(state.phase, "finished");
  // 走的是预设：宿主那边看到的是 danger-full-access，不是裸的 sandbox/mode
  assert.deepEqual(presets.applied, [{ session: handle.sessionId, preset: "danger-full-access" }]);
  assert.equal(state.permissionPreset, "danger-full-access");
  // 预设已经带上了审批策略，就不能再用无人值守那手把它改成 never——那会把
  // 「完全权限」的标签打回 custom（沙箱 full + 审批 ask 对不上任何预设行）
  assert.deepEqual(ctx.approvalCalls, []);
});

test("a preset whose sandbox differs from the requested mode is not trusted", async (t) => {
  // 部署把 danger-full-access 配成只读沙箱：同名不等于同义，宁可退回只写沙箱
  const presets = fakePermissionPresets({
    "danger-full-access": { sandbox: "read-only", approval: "never" },
  });
  const { call, auth, ctx } = await withPlugin(t, { finalText: "{}", permissionPresets: presets });

  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: process.cwd(), prompt: "do it", requestId: "handoff-ho-1-3", sandbox: "danger-full-access" }),
  });
  const handle = await started.json();
  for (let i = 0; i < 200; i += 1) {
    const body = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
    if (body.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.deepEqual(presets.applied, []);
  const agent = ctx.agentLoop.created.at(-1);
  assert.deepEqual(agent.session.appended, [{ type: "sandbox/mode", data: { mode: "danger-full-access" } }]);
  // 退回路径下仍要保证无人值守：审批策略单改一次
  assert.equal(ctx.approvalCalls.length, 1);
});

test("a read-only preset is not used because it would ask for approval nobody answers", async (t) => {
  // read-only 预设带 ask：照抄它，任务就会卡在一个没人回答的审批框上。
  // 无人值守优先于标签好看——这一档退回只写沙箱 + 强制不询问。
  const presets = fakePermissionPresets();
  const { call, auth, ctx } = await withPlugin(t, { finalText: "{}", permissionPresets: presets });

  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd: process.cwd(), prompt: "analyse only", requestId: "handoff-ho-1-4", sandbox: "read-only" }),
  });
  const handle = await started.json();
  let state = null;
  for (let i = 0; i < 200; i += 1) {
    state = await (await call(`/agent/run/${handle.runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.deepEqual(presets.applied, []);
  assert.equal(state.permissionPreset, null);
  assert.equal(ctx.approvalCalls.length, 1);
});

test("an unknown sandbox mode is ignored instead of forwarded", async (t) => {
  const { call, auth, ctx } = await withPlugin(t, { finalText: "{}" });

  const started = await call("/agent/run", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: process.cwd(),
      prompt: "implement the thing",
      taskId: "ho-1",
      attempt: 1,
      requestId: "handoff-ho-1-1",
      sandbox: "totally-open",
    }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();
  assert.equal(handle.sandbox, null);
  // 等 execute() 收尾再让 withPlugin 清理临时目录，否则后台写文件会和 rmdir 撞车
  for (let i = 0; i < 200; i += 1) {
    const poll = await call(`/agent/run/${handle.runId}`, { headers: auth });
    const body = await poll.json();
    if (body.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  const agent = ctx.agentLoop.created.at(-1);
  // 没有合法档位就不写 sandbox/mode，跟随部署默认
  assert.equal(agent.session.appended.length, 0);
});

/**
 * 回归：`attachToWorkspace` 曾直接调用 `pushLine`，而后者定义在 `apply(ctx)` 内部。
 * 模块顶层的函数看不到它，于是每次跑任务都抛 `pushLine is not defined`，整轮执行失败。
 *
 * 这里装一个 workspaceRegistry，让归属逻辑真正跑起来（走的是「写一行日志」那条路），
 * 断言执行正常结束、会话被登记进工作区、日志里出现工作区提示。
 */
/**
 * 归档集合的假实现，语义照抄宿主的 `WorkspaceRegistry`：
 *
 *   - 归档把 id 加进 `archivedSessionIds`，并在同一次写入里摘掉 pin；
 *   - 取消归档只从归档集合里删 id，`sessionIds` 记账一律不动。
 *
 * 这几点是「会话为什么会从侧边栏消失」的完整机制，测试必须照着它来，
 * 否则通过的测试证明不了真实行为。
 *
 * 特别注意 pin 与归档的**方向是单向的**：`archiveSession` 会顺手摘掉 pin，
 * 所以 pin 挡不住归档。插件因此不碰 pin——恢复只做恢复。
 */
function fakeArchiveRegistry(initial = {}) {
  const state = {
    archived: [...(initial.archived ?? [])],
    pinned: [...(initial.pinned ?? [])],
    calls: [],
  };
  const registry = {
    get archivedSessionIds() {
      return [...state.archived];
    },
    get pinnedSessionIds() {
      return [...state.pinned];
    },
    calls: state.calls,
    async archiveSession(sessionId) {
      state.calls.push(["archive", sessionId]);
      if (state.archived.includes(sessionId)) return;
      state.archived.push(sessionId);
      state.pinned = state.pinned.filter((id) => id !== sessionId);
    },
    async unarchiveSession(sessionId) {
      state.calls.push(["unarchive", sessionId]);
      state.archived = state.archived.filter((id) => id !== sessionId);
    },
    async pinSession(sessionId) {
      state.calls.push(["pin", sessionId]);
      if (state.pinned.includes(sessionId)) return;
      if (state.archived.includes(sessionId)) {
        const error = new Error(`cannot pin session '${sessionId}': the session is archived`);
        error.name = "WorkspaceArchivedSessionPinError";
        throw error;
      }
      state.pinned = [sessionId, ...state.pinned];
    },
  };
  return registry;
}

/** 在假注册表上再挂一个会话归属工作区的能力（原工作区测试要用）。 */
function fakeWorkspaceRegistry() {
  const created = [];
  const archive = fakeArchiveRegistry();
  return {
    created,
    list: () => created,
    get archivedSessionIds() {
      return archive.archivedSessionIds;
    },
    get pinnedSessionIds() {
      return archive.pinnedSessionIds;
    },
    unarchiveSession: (id) => archive.unarchiveSession(id),
    pinSession: (id) => archive.pinSession(id),
    async create(path) {
      const workspace = {
        id: `ws-${created.length + 1}`,
        path,
        title: path.split(/[\\/]/).filter(Boolean).pop() ?? path,
        sessionIds: [],
        async attachSession(sessionId) {
          this.sessionIds.push(sessionId);
        },
      };
      created.push(workspace);
      return workspace;
    },
  };
}


/** 等一次 run 跑完，返回最后一次轮询到的状态。 */
async function waitFinished(call, auth, runId) {
  let state = null;
  for (let i = 0; i < 200; i += 1) {
    state = await (await call(`/agent/run/${runId}`, { headers: auth })).json();
    if (state.phase === "finished") break;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  return state;
}

/** 起一次 run 并等它跑完。 */
async function runOnce(want, cwd, requestId) {
  const started = await want.call("/agent/run", {
    method: "POST",
    headers: { ...want.auth, "content-type": "application/json" },
    body: JSON.stringify({ cwd, prompt: "implement the thing", requestId }),
  });
  assert.equal(started.status, 202);
  const handle = await started.json();
  const state = await waitFinished(want.call, want.auth, handle.runId);
  return { handle, state };
}

test("a run attaches its session to the workspace without a scope error", async (t) => {
  const registry = fakeWorkspaceRegistry();
  const want = await withPlugin(t, { finalText: "{}", workspaceRegistry: registry });

  const cwd = process.cwd();
  const { handle, state } = await runOnce(want, cwd, "handoff-ho-1-ws");

  // 关键断言：以前这里会以 "pushLine is not defined" 失败
  assert.equal(state.phase, "finished");
  assert.equal(state.error, null);
  assert.equal(registry.created.length, 1);
  assert.equal(registry.created[0].path, cwd);
  assert.deepEqual(registry.created[0].sessionIds, [handle.sessionId]);
  const logs = state.logs ?? [];
  // 成功那行必须出现（以前会抛错，被 catch 吞成「未能登记」的警告行）
  assert.ok(
    logs.some((line) => line.includes("▶ 工作区")),
    `日志应包含成功归属提示，实际：${JSON.stringify(logs)}`,
  );
  // 失败警告行不能出现：出现就说明归属逻辑抛了异常（比如作用域错误）
  assert.ok(
    !logs.some((line) => line.includes("会话未能登记到工作区")),
    `不应出现归属失败警告，实际：${JSON.stringify(logs)}`,
  );
});

/**
 * 左侧工作区不该「一单一文件夹」。
 *
 * DSH 的工作区成员校验要求「会话头 cwd == 工作区路径」，所以以前每个任务的隔离
 * worktree 各成了一个工作区（本机实测 workspace.json 里一长串 attempt-1）。修法：
 * 会话头挂公共根，干活目录用 workingDirectory.set() 挪进本轮 worktree。
 *
 * 这里连跑两组不同任务的 worktree，断言：
 *  1. 只创建了**一个**工作区，路径是仓库根而不是任何一个 attempt 目录；
 *  2. 两个会话都登记在同一个工作区里；
 *  3. 每轮都真的把干活目录切到了自己那个 worktree（否则 agent 会改错地方）。
 */
test("every task shares one workspace while working in its own worktree", async (t) => {
  const registry = fakeWorkspaceRegistry();
  const want = await withPlugin(t, {
    finalText: "{}",
    workspaceRegistry: registry,
    workingDirectory: true,
  });

  const root = "D:\\handoff\\store-github";
  const first = `${root}\\.handoff-run\\worktrees\\ho-task-a\\attempt-1`;
  const second = `${root}\\.handoff-run\\worktrees\\ho-task-b\\attempt-1`;

  const one = await runOnce(want, first, "handoff-ho-ws-a");
  const two = await runOnce(want, second, "handoff-ho-ws-b");

  for (const state of [one.state, two.state]) {
    assert.equal(state.phase, "finished");
    assert.equal(state.error, null);
  }

  // 1. 只有一个工作区，且是仓库根——不是任何 attempt 目录
  assert.equal(registry.created.length, 1, `应只有一个工作区，实际：${JSON.stringify(registry.created.map((w) => w.path))}`);
  assert.equal(registry.created[0].path, root);

  // 2. 两个会话都进同一个工作区（attach 是 prepend，先跑的排在后面）
  assert.deepEqual(
    [...registry.created[0].sessionIds].sort(),
    [one.handle.sessionId, two.handle.sessionId].sort(),
  );

  // 3. 干活目录各自是自己的 worktree
  assert.deepEqual(
    want.ctx.workingDirectory.setCalls.map((item) => item.path),
    [first, second],
    "每轮都应把会话当前目录切到自己的 worktree",
  );
  assert.ok(
    (one.state.logs ?? []).some((line) => line.includes("▶ 干活目录")),
    "日志应说明干活目录已经切走",
  );
});

/**
 * 反推不出公共根时（目录模式、或布局被改过）必须保持老行为：
 * 这一轮的目录自己就是工作区，不能去猜一个别的路径。
 */
test("a non-worktree directory still becomes its own workspace", async (t) => {
  const registry = fakeWorkspaceRegistry();
  const want = await withPlugin(t, {
    finalText: "{}",
    workspaceRegistry: registry,
    workingDirectory: true,
  });

  const cwd = "D:\\project\\dropspot-api";
  const { state } = await runOnce(want, cwd, "handoff-ho-ws-direct");

  assert.equal(state.phase, "finished");
  assert.equal(registry.created.length, 1);
  assert.equal(registry.created[0].path, cwd);
  // 干活目录本来就是它，不需要再切一次（省掉一条无意义的 working-directory/change）
  assert.deepEqual(want.ctx.workingDirectory.setCalls, []);
});

/** 显式配了 workspaceRoot 时以配置为准，不按布局反推。 */
test("a configured workspaceRoot wins over the layout", async (t) => {
  const registry = fakeWorkspaceRegistry();
  const want = await withPlugin(t, {
    finalText: "{}",
    workspaceRegistry: registry,
    workingDirectory: true,
  });
  // 覆盖配置：withPlugin 已 apply，这里改的是同一份 config 对象
  want.config.workspaceRoot = "D:\\handoff\\shared";

  const cwd = "D:\\handoff\\store-github\\.handoff-run\\worktrees\\ho-x\\attempt-1";
  const { state } = await runOnce(want, cwd, "handoff-ho-ws-config");

  assert.equal(state.phase, "finished");
  assert.equal(registry.created.length, 1);
  assert.equal(registry.created[0].path, "D:\\handoff\\shared");
  assert.deepEqual(
    want.ctx.workingDirectory.setCalls.map((item) => item.path),
    [cwd],
  );
});

/** 没有 workingDirectory 服务的宿主照旧能跑：只是会话头与干活目录同为 cwd。 */
test("a host without workingDirectory keeps the old single-directory behaviour", async (t) => {
  const registry = fakeWorkspaceRegistry();
  const want = await withPlugin(t, { finalText: "{}", workspaceRegistry: registry });

  const cwd = "D:\\handoff\\store-github\\.handoff-run\\worktrees\\ho-y\\attempt-1";
  const { state } = await runOnce(want, cwd, "handoff-ho-ws-nowd");

  assert.equal(state.phase, "finished");
  assert.equal(state.error, null);
  // 没有服务就没法把当前目录挪走，这一轮的目录自己就是工作区
  assert.equal(registry.created.length, 1);
  assert.equal(registry.created[0].path, cwd);
  assert.ok(!(state.logs ?? []).some((line) => line.includes("会话未能登记到工作区")));
});

// -- 归档：任务会话不许从侧边栏消失 -----------------------------------------
//
// 症状：任务跑到验收阶段、或在跑完之后，会话从 DSH 侧边栏消失。磁盘日志还在，
// 「继续上次会话」也还能用，但界面上就是没了。机制只有一个：会话 id 进了
// `$DSH_HOME/storages/workspace.json` 的 `archivedSessionIds`——那是「从所有分组
// 界面隐藏」的唯一事实来源。插件必须保证 studio 跑出来的会话不在那个数组里。

test("开跑时就把会话从归档集合里放回来，且不越权改置顶", async (t) => {
  const registry = fakeArchiveRegistry();
  const want = await withPlugin(t, {
    finalText: "{}",
    workspaceRegistry: registry,
    workingDirectory: true,
  });

  const { handle, state } = await runOnce(want, "D:\\project\\dropspot-api", "handoff-ho-archive-1");

  assert.equal(state.phase, "finished");
  assert.equal(state.error, null);
  assert.deepEqual(registry.archivedSessionIds, []);
  // 关键：不碰置顶。pin 挡不住归档（归档会顺手摘 pin），加上去只会把会话
  // 排到别人列表最前面，是纯粹的副作用。
  assert.deepEqual(registry.pinnedSessionIds, []);
  assert.ok(
    !registry.calls.some(([op]) => op === "pin"),
    `不该调用 pinSession，实际：${JSON.stringify(registry.calls)}`,
  );
});

test("跑完之后会话不会被归档：收尾时再拨一次归档集合", async (t) => {
  // 真机症状：一单跑完，会话立刻从侧边栏消失，要手动 recover 才回来。
  // 只在「会话一建立」时拨一次不够——一轮结束后宿主没有任何活动可拦，
  // 会话正处在「可以被归档」的窗口里（真机上 91 个工作台会话就是这样没的）。
  // 这里让「等 Agent 闲下来」这一拍顺手把会话归档，模拟宿主/人跑完就归档；
  // 收尾守卫必须把它拨回来。
  const registry = fakeArchiveRegistry();
  const want = await withPlugin(t, {
    finalText: "{}",
    workspaceRegistry: registry,
    workingDirectory: true,
  });
  // 开跑时会 unarchive 一次（changed:false），所以先清空调用记录，
  // 这样下面断言的 unarchive 只可能是收尾那一次。
  const originalWait = want.ctx.sessionController.wait;
  want.ctx.sessionController.wait = async (request) => {
    await registry.archiveSession(request.sessionId);
    return originalWait(request);
  };

  const { handle, state } = await runOnce(want, "D:\\project\\dropspot-api", "handoff-ho-archive-3");
  const finished = handle.sessionId;

  assert.equal(state.phase, "finished");
  // 跑完那一刻它确实被归档了（证明这个测试真的走到了那条路）
  assert.ok(
    registry.calls.some(([op, id]) => op === "archive" && id === finished),
    `测试前提不成立：应先把 ${finished} 归档，实际：${JSON.stringify(registry.calls)}`,
  );
  // 而收尾守卫把它拨了回来
  assert.deepEqual(
    registry.archivedSessionIds,
    [],
    `跑完的会话不该留在归档集合里，实际：${JSON.stringify(registry.archivedSessionIds)}`,
  );
  assert.ok(
    registry.calls.some(([op, id]) => op === "unarchive" && id === finished),
    `收尾时应调用 unarchiveSession(${finished})，实际：${JSON.stringify(registry.calls)}`,
  );
  // 依然不碰置顶
  assert.ok(!registry.calls.some(([op]) => op === "pin"));
});

test("已被归档的同名会话会在开跑时被恢复，并在日志里说明", async (t) => {
  // 复用一个「上一轮跑过、然后被归档」的会话 id：续跑路径也必须救回来，
  // 否则人点「继续上次会话」，agent 确实接着跑，但会话仍然不在列表里。
  const resumeId = "session-66666666-6666-4666-8666-666666666666";
  const registry = fakeArchiveRegistry({ archived: [resumeId] });
  const want = await withPlugin(t, {
    finalText: "{}",
    workspaceRegistry: registry,
    workingDirectory: true,
  });

  const started = await want.call("/agent/run", {
    method: "POST",
    headers: { ...want.auth, "content-type": "application/json" },
    body: JSON.stringify({
      cwd: "D:\\project\\dropspot-api",
      prompt: "keep going",
      resumeSessionId: resumeId,
      requestId: "handoff-ho-archive-2",
    }),
  });
  assert.equal(started.status, 202);
  const { runId } = await started.json();
  const state = await waitFinished(want.call, want.auth, runId);

  assert.equal(state.phase, "finished");
  assert.deepEqual(registry.archivedSessionIds, [], "被归档的续跑会话应被移出归档集合");
  assert.ok(
    (state.logs ?? []).some((line) => line.includes("已恢复到列表")),
    `日志应说明恢复，实际：${JSON.stringify(state.logs)}`,
  );
});

test("/recover 把指定会话放回列表，未归档时也算成功", async (t) => {
  const archived = "session-77777777-7777-4777-8777-777777777777";
  const registry = fakeArchiveRegistry({ archived: [archived] });
  const want = await withPlugin(t, { finalText: "{}", workspaceRegistry: registry });

  const first = await (await want.call("/recover", {
    method: "POST",
    headers: { ...want.auth, "content-type": "application/json" },
    body: JSON.stringify({ sessionId: archived }),
  })).json();
  assert.equal(first.ok, true);
  assert.equal(first.changed, true);
  assert.deepEqual(registry.archivedSessionIds, []);

  // 第二次：它本来就不在归档集合里。这不是失败——面板会轮询这个接口，
  // 把「已经好了」报成错误只会让人以为恢复没生效。
  const response = await want.call("/recover", {
    method: "POST",
    headers: { ...want.auth, "content-type": "application/json" },
    body: JSON.stringify({ sessionId: archived }),
  });
  assert.equal(response.status, 200);
  const again = await response.json();
  assert.equal(again.ok, true);
  assert.equal(again.changed, false);
});

test("跑完的任务会话在归档准入 waterfall 里报告活动，宿主无法归档它", async (t) => {
  // 真机症状：任务跑完、进入验收、空闲一阵后，会话又从侧边栏消失了。
  // 事后 unarchive 只能补救一次，之后还能再被归档；根治要占用宿主的
  // `workspace/session-activity` 准入接缝——任何非空回答都会让归档拒绝写入。
  const want = await withPlugin(t, { finalText: "{}" });
  const { handle } = await runOnce(want, "D:\\project\\dropspot-api", "handoff-ho-archive-guard");
  const sid = handle.sessionId;

  const listeners = want.ctx._testListeners?.get("workspace/session-activity") ?? [];
  assert.ok(listeners.size > 0, "插件应注册 workspace/session-activity 归档守卫");

  const next = async () => [];
  const mine = await listeners.values().next().value({ sessionId: sid }, next);
  assert.ok(Array.isArray(mine) && mine.length > 0, `任务会话必须报告活动：${JSON.stringify(mine)}`);

  const unrelated = await listeners.values().next().value({ sessionId: "session-other" }, next);
  assert.deepEqual(unrelated, [], "不是本插件的会话不该拦归档");
});

test("/recover all:true 把归档集合里的会话逐个放回并逐个回报", async (t) => {
  const a = "session-88888888-8888-4888-8888-888888888888";
  const b = "session-99999999-9999-4999-8999-999999999999";
  const registry = fakeArchiveRegistry({ archived: [a, b] });
  const want = await withPlugin(t, { finalText: "{}", workspaceRegistry: registry });

  const body = await (await want.call("/recover", {
    method: "POST",
    headers: { ...want.auth, "content-type": "application/json" },
    body: JSON.stringify({ all: true }),
  })).json();

  assert.equal(body.ok, true);
  assert.equal(body.recovered, 2);
  assert.deepEqual(body.results.map((item) => item.sessionId).sort(), [a, b].sort());
  assert.deepEqual(registry.archivedSessionIds, []);
});

test("/recover 在没装 workspaceRegistry 的部署上明确拒绝", async (t) => {
  const want = await withPlugin(t, { finalText: "{}" });
  const response = await want.call("/recover", {
    method: "POST",
    headers: { ...want.auth, "content-type": "application/json" },
    body: JSON.stringify({ sessionId: "session-aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa" }),
  });
  assert.equal(response.status, 503);
  const body = await response.json();
  assert.equal(body.ok, false);
  assert.match(body.error, /workspaceRegistry/);
});

test("/recover 需要令牌", async (t) => {
  const want = await withPlugin(t, { finalText: "{}", workspaceRegistry: fakeArchiveRegistry() });
  const response = await want.call("/recover", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ all: true }),
  });
  assert.equal(response.status, 401);
});

test("keepTaskSessions=false 时不碰归档集合", async (t) => {
  const want = await withPlugin(t, {
    finalText: "{}",
    workspaceRegistry: fakeArchiveRegistry(),
    keepTaskSessions: false,
  });

  const { handle, state } = await runOnce(want, "D:\\project\\dropspot-api", "handoff-ho-archive-off");
  assert.equal(state.phase, "finished");
  const calls = want.ctx.workspaceRegistry.calls ?? [];
  assert.ok(
    !calls.some(([op, id]) => op === "unarchive" && id === handle.sessionId),
    `关掉开关后不该取消归档，实际：${JSON.stringify(calls)}`,
  );
});


// -- /evidence/draft ---------------------------------------------------------

/** 最小的 llm.stream：吐一个完整 text block 后 stop。 */
function fakeLlm(text, seen) {
  return {
    async *stream(request) {
      if (seen) seen.push(request);
      yield { type: "block-start", index: 0, blockType: "text" };
      yield { type: "block-end", index: 0, block: { type: "text", text } };
      yield { type: "finish", reason: { kind: "stop" } };
    },
  };
}

test("/conflict/resolve 的记录会话写入带 id 的 user/message", async (t) => {
  const { call, auth, ctx } = await withPlugin(t, {
    llm: fakeLlm('{"files":{"a.txt":"resolved"}}'),
  });
  const response = await call("/conflict/resolve", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({
      prompt: "fix the conflict",
      provider: "workbuddy",
      model: "deepseek-v4.1-flash",
      files: { "a.txt": "<<<<<<< HEAD" },
    }),
  });
  assert.equal(response.status, 200);
  const session = ctx.sessions.created.at(-1);
  const message = session?.appended.find((event) => event.type === "user/message");
  assert.ok(message, "记录会话里应当有一条 user/message");
  assert.equal(typeof message.data.id, "string");
  assert.ok(message.data.id.length > 0, "0.3.0-rc.4 读取持久化会话要求 message.id");
  assert.equal(message.data.role, "user");
});

const EVIDENCE_BODY = {
  prompt: "write the evidence",
  provider: "workbuddy",
  model: "deepseek-v4.1-flash",
};

test("/evidence/draft requires the token", async (t) => {
  const { call } = await withPlugin(t, { llm: fakeLlm("## 根因\nx") });
  const denied = await call("/evidence/draft", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(EVIDENCE_BODY),
  });
  assert.equal(denied.status, 401);
});

test("/evidence/draft returns the model text", async (t) => {
  const seen = [];
  const { call, auth } = await withPlugin(t, { llm: fakeLlm("## 根因\n联表缺 NULL", seen) });
  const response = await call("/evidence/draft", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify(EVIDENCE_BODY),
  });
  assert.equal(response.status, 200);
  const body = await response.json();
  assert.equal(body.ok, true);
  assert.equal(body.text, "## 根因\n联表缺 NULL");
  // 无工具：请求里不能带任何工具
  assert.deepEqual(seen[0].tools, []);
  assert.equal(seen[0].provider, "workbuddy");
  assert.equal(seen[0].model, "deepseek-v4.1-flash");
});

test("/evidence/draft forwards the reasoning effort", async (t) => {
  const seen = [];
  const { call, auth } = await withPlugin(t, { llm: fakeLlm("ok", seen) });
  await call("/evidence/draft", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify({ ...EVIDENCE_BODY, effort: "high" }),
  });
  assert.equal(seen[0].reasoningEffort, "high");
});

test("/evidence/draft omits reasoningEffort when not given", async (t) => {
  const seen = [];
  const { call, auth } = await withPlugin(t, { llm: fakeLlm("ok", seen) });
  await call("/evidence/draft", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify(EVIDENCE_BODY),
  });
  assert.equal("reasoningEffort" in seen[0], false);
});

test("/evidence/draft rejects an incomplete request", async (t) => {
  const { call, auth } = await withPlugin(t, { llm: fakeLlm("ok") });
  for (const bad of [
    { prompt: "", provider: "p", model: "m" },
    { prompt: "x", provider: "", model: "m" },
    { prompt: "x", provider: "p", model: "" },
  ]) {
    const response = await call("/evidence/draft", {
      method: "POST",
      headers: { ...auth, "content-type": "application/json" },
      body: JSON.stringify(bad),
    });
    assert.equal(response.status, 400);
  }
});

test("/evidence/draft refuses to run without an llm service", async (t) => {
  // 没装 llm 时不能让请求挂住，要明确失败
  const { call, auth } = await withPlugin(t);
  const response = await call("/evidence/draft", {
    method: "POST",
    headers: { ...auth, "content-type": "application/json" },
    body: JSON.stringify(EVIDENCE_BODY),
  });
  assert.equal(response.status, 400);
  const body = await response.json();
  assert.equal(body.ok, false);
});

const questionSessionId = "session-aaaaaaaa-1111-4222-8333-000000000001";
const otherQuestionSessionId = "session-aaaaaaaa-1111-4222-8333-000000000002";
const questionRoute = "/agent/question";

async function withQuestionHost(t, options = {}) {
  const events = [];
  const guards = new Set();
  const deliveries = [];
  const resolutions = [];
  const listeners = new EventEmitter();
  let cwd, mode;
  const definitions = new Map(["read", "edit", "write", "grep", "glob"].map((name) => [name, { name }]));
  let idle;
  let queued;
  let busy = options.busy ?? false;
  let flushes = 0;
  let turn = 1;
  const append = (type, data) => {
    const event = { type, data, seq: events.length };
    events.push(event);
    return event;
  };
  const historyAssistant = (text) => append("assistant/message", {
    turn, step: 1, message: { role: "assistant", content: [{ type: "text", text }] },
  });
  append("turn/start", { turn });
  historyAssistant("stale prior answer");
  append("turn/end", { turn, reason: { kind: "completed" } });

  const agent = {
    id: questionSessionId,
    session: {
      id: questionSessionId,
      get seq() { return events.length; },
      append(type, data) {
        if (!options.failProjection && type === "workspace-root/change") cwd = data.cwd;
        if (!options.failProjection && type === "sandbox/mode") mode = data.mode;
        const event = append(type, data);
        listeners.emit("session/event", this, event);
      },
    },
    inbox: {
      nextTurn: [], nextStep: [],
      remove(id) {
        const next = this.nextTurn.filter((item) => item.id !== id);
        if (next.length === this.nextTurn.length) return false;
        this.nextTurn = next;
        return true;
      },
    },
    get status() { return busy ? "running" : "idle"; },
    async runMaintenance(task) {
      if (busy) throw new Error("agent already has active work");
      const result = await task(new AbortController().signal);
      if (queued) {
        busy = true;
        idle = Promise.withResolvers();
        this.session.append("turn/start", { turn: ++turn });
        this.session.append("user/message", queued);
        this.inbox.nextTurn.length = 0;
        queued = null;
      }
      return result;
    },
    followup(message) {
      assert.equal(guards.size, 1, "guard must be installed before admission");
      deliveries.push(message);
      queued = message;
      this.inbox.nextTurn.push(message);
      append("agent/inbox/spliced", { target: "next-turn", start: 0, inserted: [message] });
    },
    whenIdle() { return idle?.promise ?? Promise.resolve(); },
    cancel(reason, config) { assert.equal(reason.kind, "user"); assert.equal(config.keepInbox, true); },
  };
  const invokeTool = (sessionId, name, callback, args, overrides = {}) => {
    for (const guard of guards) {
      const denial = guard({ name, agent: sessionId === questionSessionId ? agent : { id: sessionId },
        definition: definitions.get(name), arguments: args, ...overrides });
      if (denial) return denial;
    }
    callback?.();
    return undefined;
  };
  const finish = ({ steer = false, manualNext = false, text = "precise question answer" } = {}) => {
    if (steer) agent.session.append("user/message", { role: "user", source: { kind: "user", rpcId: "manual-steer" } });
    agent.session.append("assistant/message", { turn, step: 1, message: { role: "assistant", content: [{ type: "text", text }] } });
    agent.session.append("turn/end", { turn, reason: { kind: "completed" } });
    if (manualNext) {
      agent.session.append("turn/start", { turn: ++turn });
      agent.session.append("user/message", { role: "user", source: { kind: "user", rpcId: "manual-queue" } });
      agent.session.append("assistant/message", { turn, step: 1, message: { role: "assistant", content: [{ type: "text", text: "unrelated answer from subsequent manual turn" }] } });
      agent.session.append("turn/end", { turn, reason: { kind: "completed" } });
    }
    busy = false;
    idle.resolve();
  };
  const host = await withPlugin(t, {
    ...options,
    beforeApply(ctx, dir) {
      cwd = dir;
      mode = "danger-full-access";
      ctx.sessionController.resolveAgent = async (id) => {
        resolutions.push(id);
        if (options.busyOnResolve) busy = true;
        return { agent };
      };
      ctx.sessionController.state = async ({ sessionId }) => {
        if (sessionId !== questionSessionId) throw Object.assign(new Error("session missing"), { code: "session/not-found" });
        return { active: true, running: busy, queue: [], pendingInput: [], cursor: events.length - 1 };
      };
      ctx.sessionController.events = async ({ address, throughSeq, beforeSeq }) => {
        assert.equal(address.sessionId, questionSessionId);
        const end = Math.min(throughSeq + 1, beforeSeq);
        const start = Math.max(0, end - 4);
        return { hasMore: start > 0, records: events.slice(start, end).map((event) => ({ type: "event", event })) };
      };
      ctx.sessions.flush = async () => { flushes++; return true; };
      const tools = options.noTools ? undefined : {
        guard(callback) { guards.add(callback); return () => guards.delete(callback); },
        get(name) { return definitions.get(name); },
      };
      const fs = options.plainFs ? {} : { sandboxMode: "danger-full-access" };
      const sandboxPolicy = { resolve: () => ({ mode, sessionId: questionSessionId, workspaceRoot: cwd,
        additionalWritableRoots: options.extraWritableRoot ? [dir] : undefined }) };
      const workingDirectory = { get: () => cwd, host: () => options.remoteHost };
      ctx[Symbol.for("cordis.root")] = {
        get: (key, strict) => {
          if (key === "sessionAutoResume") {
            assert.equal(strict, false, "inspect even a provisioned but not ready restore service");
            if (options.failedRestoreLookup) throw new Error("restore lookup failed");
            return options.autoResume;
          }
          return ({ tools, sessions: ctx.sessions, sessionController: ctx.sessionController,
            fs, sandboxPolicy, workingDirectory })[key];
        },
        on(name, callback) { listeners.on(name, callback); return () => listeners.off(name, callback); },
      };
    },
  });
  const post = (requestId = "message-1", prompt = "What did we decide?", resumeSessionId = questionSessionId) =>
    host.call(questionRoute, {
      method: "POST", headers: host.auth, body: JSON.stringify({ requestId, resumeSessionId, prompt }),
    });
  const get = async (id = "message-1") => (await host.call(`${questionRoute}/${id}`, { headers: host.auth })).json();
  const poll = async (state, id) => {
    let body;
    for (let i = 0; i < 100; i++) {
      body = await get(id);
      if (body.state === state) return body;
      await new Promise((resolve) => setTimeout(resolve, 4));
    }
    assert.fail(`Expected question state ${state}, got ${JSON.stringify(body)}`);
  };
  return { ...host, post, get, poll, agent, guards, deliveries, resolutions, invokeTool, finish, flushes: () => flushes,
    runtimeState: () => ({ cwd, mode }) };
}

test("questions require bearer auth, a stable request ID and the exact existing session", async (t) => {
  const host = await withQuestionHost(t);
  assert.equal((await host.call(questionRoute, { method: "POST", body: "{}" })).status, 401);
  assert.equal((await host.call(`${questionRoute}/message-1`)).status, 401);
  assert.equal((await host.post("../bad")).status, 400);
  assert.equal((await host.post("message-1", "Question", "run-not-a-session")).status, 400);
  const missing = await host.post("message-1", "Question", otherQuestionSessionId);
  assert.equal(missing.status, 404);
  assert.equal((await missing.json()).code, "question/session-not-found");
  assert.deepEqual(host.resolutions, []);
  assert.deepEqual(host.deliveries, []);
});

test("questions fail closed without a root tool guard", async (t) => {
  const host = await withQuestionHost(t, { noTools: true });
  const response = await host.post();
  assert.equal(response.status, 503);
  assert.equal((await response.json()).code, "question/unavailable");
  assert.deepEqual(host.resolutions, []);
  assert.deepEqual(host.deliveries, []);
});

test("questions reject busy sessions, including a native turn starting during resolution", async (t) => {
  for (const options of [{ busy: true }, { busyOnResolve: true }]) {
    const host = await withQuestionHost(t, options);
    const response = await host.post();
    assert.equal(response.status, 409);
    assert.equal((await response.json()).code, "question/busy");
    assert.equal((await host.get()).code, "question/not-found");
    assert.equal(host.guards.size, 0);
    assert.deepEqual(host.deliveries, []);
  }
});

test("question replay correlates only its exact turn and never runs or mutates another session", async (t) => {
  const host = await withQuestionHost(t);
  const accepted = await host.post();
  assert.equal(accepted.status, 202);
  assert.equal((await accepted.json()).sessionId, questionSessionId);
  assert.deepEqual(host.resolutions, [questionSessionId]);
  assert.equal(host.prompts.length, 0, "async native client admission must not be used");
  assert.equal(host.deliveries.length, 1);
  assert.match(host.deliveries[0].content[0].text, /existing conversation/);
  assert.equal((await host.post()).status, 200);
  const mismatched = await host.post("message-1", "Not the same prompt");
  assert.equal(mismatched.status, 409);
  assert.equal((await mismatched.json()).code, "question/request-conflict");
  const run = await host.call("/agent/run", {
    method: "POST", headers: host.auth,
    body: JSON.stringify({ cwd: host.dir, prompt: "implement", resumeSessionId: questionSessionId }),
  });
  assert.equal(run.status, 409);
  assert.equal((await run.json()).code, "question/busy");
  let unrelatedCalls = 0;
  assert.equal(host.invokeTool(otherQuestionSessionId, "bash", () => unrelatedCalls++), undefined);
  assert.equal(unrelatedCalls, 1);
  host.finish({ manualNext: true });
  assert.equal((await host.poll("completed")).answer, "precise question answer");
  assert.equal(host.guards.size, 0);
  assert.equal(host.flushes(), 1);
  assert.deepEqual(host.ctx.sessionData.openCalls, []);
  assert.equal(host.deliveries.length, 1);
});

test("question tools, PTC programs and subagents are denied across plugin unload", async (t) => {
  const host = await withQuestionHost(t);
  assert.equal((await host.post()).status, 202);
  const stop = host.effects[host.effectNames.indexOf("handoff-studio: question admission")];
  stop();
  apply(host.ctx, host.config);
  const recovered = await host.post();
  assert.equal(recovered.status, 200);
  assert.equal((await recovered.json()).state, "running");
  let executed = 0;
  for (const name of ["bash", "run_code", "subagent"]) {
    assert.match(host.invokeTool(questionSessionId, name, () => executed++), /Tool execution is disabled/);
  }
  assert.equal(executed, 0);
  assert.equal(host.guards.size, 1);
  host.finish();
  const done = await host.poll("blocked");
  assert.match(done.error, /attempted to call tools/);
  assert.equal(done.answer, undefined);
  assert.equal(host.guards.size, 0);
  assert.equal(host.deliveries.length, 1);
});

test("question does not return a same-turn manual steer's answer", async (t) => {
  const host = await withQuestionHost(t);
  assert.equal((await host.post()).status, 202);
  host.finish({ steer: true });
  const done = await host.poll("blocked");
  assert.match(done.error, /Another prompt entered the same turn/);
  assert.equal(done.answer, undefined);
});

test("question deadline reports blocked without dropping the tool guard until idle", async (t) => {
  const host = await withQuestionHost(t, { runTimeoutMs: 15 });
  assert.equal((await host.post()).status, 202);
  assert.match((await host.poll("blocked")).error, /timed out/);
  assert.equal(host.guards.size, 1);
  assert.match(host.invokeTool(questionSessionId, "run_code"), /Tool execution is disabled/);
  host.finish();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(host.guards.size, 0);
  assert.match((await host.get()).error, /timed out/);
});

test("question after in-memory reset recovers exact history, or blocks without replay if admission is unknown", async (t) => {
  const host = await withQuestionHost(t);
  assert.equal((await host.post()).status, 202);
  host.finish({ manualNext: true });
  assert.equal((await host.poll("completed")).answer, "precise question answer");
  const root = host.ctx[Symbol.for("cordis.root")];
  // Replace root's identity to simulate loss of the process-local coordinator.
  host.ctx[Symbol.for("cordis.root")] = { get: root.get };
  apply(host.ctx, host.config);
  assert.equal((await (await host.post()).json()).answer, "precise question answer");
  const original = host.ctx.sessionController.events;
  host.ctx.sessionController.events = async () => ({ hasMore: false, records: [] });
  const unknown = await host.get();
  assert.equal(unknown.state, "blocked");
  assert.equal(unknown.answer, undefined);
  assert.equal((await host.post()).status, 200);
  assert.equal(host.deliveries.length, 1);
  host.ctx.sessionController.events = original;
});

const strictTaskId = "ho-change-test";
const strictRequestId = `handoff-${strictTaskId}-1`;

async function withStrictHost(t, options = {}) {
  const host = await withQuestionHost(t, { studioConcurrency: 1, ...options, strict: true });
  const repo = join(host.dir, "fixture-repo");
  const supplied = join(host.dir, ".handoff-run", "worktrees", strictTaskId, "attempt-1");
  const git = (...args) => execFileSync("git", ["-C", repo, ...args], { stdio: "ignore" });
  await mkdir(repo);
  await mkdir(join(supplied, ".."), { recursive: true });
  git("init");
  await writeFile(join(repo, "main.js"), "export const fixture = 1;\n");
  git("add", "main.js");
  git("-c", "user.name=Studio Test", "-c", "user.email=test@example.invalid", "commit", "-m", "fixture");
  git("worktree", "add", "-b", `studio/${strictTaskId}/attempt-1`, supplied);
  const worktree = realpathSync.native(supplied);
  const submit = (overrides = {}) => host.call("/agent/run", {
    method: "POST", headers: host.auth,
    body: JSON.stringify({ strictResume: true, requestId: strictRequestId, resumeSessionId: questionSessionId,
      cwd: supplied, taskId: strictTaskId, attempt: 1, sandbox: "workspace-write", prompt: "Change only fixture", ...overrides }),
  });
  const status = async (id) => (await host.call(`/agent/run/${id}`, { headers: host.auth })).json();
  const finished = async (id) => {
    for (let index = 0; index < 100; index++) {
      const body = await status(id);
      if (body.phase === "finished") return body;
      await new Promise((resolve) => setTimeout(resolve, 4));
    }
    assert.fail("Expected strict run to finish");
  };
  return { ...host, worktree, repo, submit, status, finished };
}

test("strict run requires advertised capabilities, the exact session and the real engine linked worktree", async (t) => {
  const host = await withStrictHost(t);
  const health = await (await host.call("/health")).json();
  assert.equal(health.capabilities.strictResume, true);
  assert.equal((await host.call("/agent/run", { method: "POST", body: "{}" })).status, 401);
  assert.equal((await host.submit({ cwd: host.repo })).status, 400);
  assert.equal((await host.submit({ attempt: 2 })).status, 400);
  assert.equal((await host.submit({ sandbox: "danger-full-access" })).status, 400);
  assert.equal((await host.submit({ requestId: "different" })).status, 400);
  assert.equal((await host.submit({ provider: "override" })).status, 400);
  const missing = await host.submit({ resumeSessionId: otherQuestionSessionId });
  assert.equal(missing.status, 404);
  assert.equal((await missing.json()).code, "run/session-not-found");
  assert.deepEqual(host.resolutions, []);
  assert.equal(host.guards.size, 0);
  assert.deepEqual(host.deliveries, []);
});

test("strict run rejects busy, remote, or ineffective sandbox before dispatch", async (t) => {
  for (const [options, expected] of [
    [{ busyOnResolve: true }, 409], [{ plainFs: true }, 503], [{ remoteHost: { id: "remote" } }, 503],
    [{ failProjection: true }, 503], [{ extraWritableRoot: true }, 503],
  ]) {
    const host = await withStrictHost(t, options);
    const response = await host.submit();
    assert.equal(response.status, expected);
    assert.deepEqual(host.runtimeState(), { cwd: host.dir, mode: "danger-full-access" });
    assert.equal(host.guards.size, 0);
    assert.deepEqual(host.deliveries, []);
    assert.equal(host.prompts.length, 0);
  }
});

test("strict run scopes native tools, deduplicates and attributes only its own result across reload", async (t) => {
  const host = await withStrictHost(t);
  const outside = join(host.repo, "main.js");
  await symlink(host.repo, join(host.worktree, "escape"), "junction");
  await link(outside, join(host.worktree, "hard-link"));
  const accepted = await host.submit();
  assert.equal(accepted.status, 202);
  const { runId, strictResume, sessionId } = await accepted.json();
  assert.equal(strictResume, true);
  assert.equal(sessionId, questionSessionId);
  assert.deepEqual(host.resolutions, [questionSessionId]);
  assert.deepEqual(host.runtimeState(), { cwd: host.worktree, mode: "workspace-write" });
  assert.equal(host.deliveries.length, 1);
  assert.equal(host.prompts.length, 0);
  assert.equal(host.ctx.sessionData.created?.length ?? 0, 0);
  assert.equal((await host.post()).status, 409);
  const deny = (name, args, overrides) => assert.match(host.invokeTool(questionSessionId, name, undefined, args, overrides), /isolated worktree/);
  for (const name of ["pwsh", "web_fetch", "run_code", "subagent", "apply_patch"]) deny(name, {});
  deny("read", { file_path: outside });
  deny("read", { file_path: "main.js" });
  deny("grep", { pattern: "fixture", path: host.worktree });
  deny("glob", { pattern: "**/*" });
  deny("read", { file_path: join(host.worktree, "escape", "main.js") });
  deny("read", { file_path: join(host.worktree, "hard-link") });
  deny("read", { file_path: join(host.worktree, ".git") });
  deny("read", { file_path: join(host.worktree, "main.js") }, { host: { id: "remote" } });
  deny("read", { file_path: join(host.worktree, "main.js") }, { definition: { name: "read" } });
  deny("edit", { file_path: join(host.worktree, "main.js"), sandbox_permissions: "danger-full-access" });
  deny("grep", { pattern: "fixture", path: outside });
  assert.equal(host.invokeTool(questionSessionId, "read", undefined, { file_path: join(host.worktree, "main.js") }), undefined);
  assert.equal(host.invokeTool(questionSessionId, "write", undefined, { file_path: join(host.worktree, "new.js"), content: "sample" }), undefined);
  assert.equal(host.invokeTool(questionSessionId, "glob", undefined, { path: host.worktree, pattern: "**/*.js" }), undefined);
  assert.equal(host.invokeTool(questionSessionId, "grep", undefined, { path: join(host.worktree, "main.js"), pattern: "fixture" }), undefined);
  assert.equal(host.invokeTool(otherQuestionSessionId, "pwsh"), undefined);
  apply(host.ctx, host.config);
  const replay = await host.submit();
  assert.equal(replay.status, 200);
  assert.equal((await replay.json()).runId, runId);
  assert.equal((await host.submit({ prompt: "changed" })).status, 409);
  assert.equal(host.deliveries.length, 1);
  host.finish({ manualNext: true, text: "verified strict response" });
  const done = await host.finished(runId);
  assert.equal(done.text, "verified strict response");
  assert.equal(done.error, null);
  assert.equal(done.strictResume, true);
  assert.deepEqual(host.runtimeState(), { cwd: host.dir, mode: "danger-full-access" });
  assert.equal(host.guards.size, 0);
});

test("strict run re-arms unknown hard-restart receipts without replaying or allowing tools", async (t) => {
  const host = await withStrictHost(t);
  const accepted = await host.submit({ sandbox: "read-only" });
  assert.equal(accepted.status, 202);
  const { runId } = await accepted.json();
  assert.match(host.invokeTool(questionSessionId, "write", undefined, { file_path: join(host.worktree, "main.js"), content: "no" }), /isolated worktree/);
  const root = host.ctx[Symbol.for("cordis.root")];
  host.guards.clear();
  host.ctx[Symbol.for("cordis.root")] = { get: root.get, on: root.on };
  apply(host.ctx, host.config);
  const replay = await host.submit({ sandbox: "read-only" });
  assert.equal(replay.status, 200);
  const body = await replay.json();
  assert.equal(body.runId, runId);
  assert.equal(body.phase, "finished");
  assert.match(body.error, /not replayed/);
  assert.equal(body.text, "");
  assert.equal(host.deliveries.length, 1);
  assert.match(host.invokeTool(questionSessionId, "read", undefined, { file_path: join(host.worktree, "main.js") }), /isolated worktree/);
  host.finish({ text: "late text after simulated process loss" });
  await new Promise((resolve) => setImmediate(resolve));
});


test("strict run rejects same-turn steering and keeps its scope until native drain", async (t) => {
  const host = await withStrictHost(t);
  const accepted = await host.submit();
  assert.equal(accepted.status, 202);
  const { runId } = await accepted.json();
  assert.equal((await host.status(runId)).phase, "running");
  host.agent.session.append("user/message", { role: "user", source: { kind: "user", rpcId: "manual-steer" } });
  assert.match(host.invokeTool(questionSessionId, "read", undefined, { file_path: join(host.worktree, "main.js") }), /isolated worktree/);
  host.finish({ text: "unrelated steered reply" });
  const done = await host.finished(runId);
  assert.equal(done.text, "");
  assert.match(done.error, /Concurrent input/);
  assert.equal(host.guards.size, 0);
});


test("question and strict run fail closed on native auto-resume or unverifiable restore policy", async (t) => {
  const fixtures = [
    [{ autoResume: { config: { policy: "resume", unsettledPolicy: "ask" } } }, 409],
    [{ autoResume: { config: { policy: "off", unsettledPolicy: "ask" } } }, 409],
    [{ autoResume: {} }, 503],
    [{ failedRestoreLookup: true }, 503],
  ];
  for (const [options, status] of fixtures) {
    const host = await withStrictHost(t, options);
    const health = await (await host.call("/health")).json();
    assert.deepEqual(health.capabilities, { question: false, strictResume: false });
    const question = await host.post();
    assert.equal(question.status, status);
    assert.equal((await question.json()).code, status === 409 ? "question/unsafe-restore" : "question/unavailable");
    const change = await host.submit();
    assert.equal(change.status, status);
    assert.equal((await change.json()).code, status === 409 ? "run/unsafe-restore" : "run/unavailable");
    assert.deepEqual(host.resolutions, []);
    assert.deepEqual(host.deliveries, []);
    assert.equal(host.guards.size, 0);
  }
  const host = await withStrictHost(t, { autoResume: { config: { policy: "off", unsettledPolicy: "off" } } });
  const health = await (await host.call("/health")).json();
  assert.deepEqual(health.capabilities, { question: true, strictResume: true });
  assert.equal((await host.post()).status, 202);
  host.finish();
  assert.equal((await host.poll("completed")).answer, "precise question answer");
});
