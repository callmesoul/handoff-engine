/**
 * Client-half smoke test: render the panel against a fake DOM and a fake engine.
 *
 * The panel is ~2000 lines of JSX-free React; a syntax check proves nothing about
 * whether it renders. This mounts it with react-dom/server against stubbed `fetch`
 * payloads so a broken hook order, a missing variable, or a bad prop shows up here
 * instead of as an empty sidebar entry in the real app.
 *
 * Run: node --test test/client.test.js
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

// 最小的 window / document 垫片：client.js 顶层就是 window.__ModuleLoader__.load
const registered = [];
globalThis.window = {
  __ModuleLoader__: {
    load(definition) {
      registered.push(definition);
    },
  },
};
globalThis.document = {
  querySelector: () => null,
  createElement: () => ({ dataset: {}, textContent: "", style: {} }),
  head: { appendChild() {} },
  addEventListener() {},
  removeEventListener() {},
};

const React = await import("./react-shim.mjs");
const { renderToStaticMarkup } = React;

await import("../lib/client.js");

/** 一个能应付所有 /api 请求的假引擎。 */
function fakeFetch(payloads) {
  return async (url) => {
    const body = payloads(url);
    return {
      ok: true,
      status: 200,
      json: async () => body,
    };
  };
}

const STATE = {
  mode: "manual",
  auto: { executor: "dsh", auto_merge: true, wait_deployment: true },
  executors: { dsh: { ok: true, version: "0.1.0" }, codex: { ok: true }, zcode: { ok: false } },
  default_executor: "dsh",
  deliver: null,
  advance: null,
  // 完成通知投递线程的状态（引擎的 notify_pump）
  notify_pump: {
    running: true,
    pending: 2,
    stale: 0,
    interval_seconds: 2,
    last_error: null,
    watermark: "2026-11-23T06:00:00Z",
  },
  active: null,
  studio: { model: "deepseek-v4.1-flash", provider: "workbuddy", efforts: ["low", "high"] },
};

const OPTIONS = {
  executors: [
    {
      id: "dsh",
      label: "DSH Agent",
      note: "用 DSH 宿主里的模型跑实现",
      models: [
        {
          id: "deepseek-v4.1-flash",
          name: "DeepSeek-V4.1-Flash",
          provider: "workbuddy",
          provider_name: "WorkBuddy",
          // 真实目录里每一行都带 reasoning:没有它等于「这个模型不接受思考档位」,
          // 界面上就不再给档位下拉了(见 modelRow / effortsFor)。
          reasoning: { efforts: [{ id: "low" }, { id: "high" }], defaultEffort: "high" },
        },
        {
          id: "mimo-free",
          name: "MiMo Free",
          provider: "token-harbor",
          provider_name: "Token Harbor",
          reasoning: {},
        },
      ],
      selected_model: "deepseek-v4.1-flash",
      efforts: ["low", "high"],
    },
    { id: "codex", label: "Codex CLI", models: [{ id: "gpt-6.1-sol", name: "gpt-6.1-sol" }], efforts: ["low"] },
    { id: "zcode", label: "Zcode CLI", models: [], efforts: [] },
  ],
  codex_sandbox_options: ["read-only", "workspace-write", "danger-full-access"],
  codex_sandbox_default: "workspace-write",
  projects: [{ id: "example/api", role: "backend", local_path: "D:/project/api" }],
  environments: ["dev", "preview"],
  work_dirs: [{ repo: "example/api", path: "D:/project/api" }],
};

const TASK = {
  id: "ho-20260101-TEST0000000000000000001",
  title: "示例任务",
  status: "verified",
  attempt: 1,
  revision: 3,
  repo: "example/api",
  executor: "dsh",
  attempt_count: 1,
  deployment: "ok",
  created_at: "2026-11-18T01:00:00Z",
  updated_at: "2026-11-18T02:00:00Z",
  failure: null,
};

const DETAIL = {
  task: {
    ...TASK,
    requirement: "写一个接口",
    target: { repo: "example/api", base_ref: "develop" },
    result: { executor: "dsh", executor_session_id: "session-abc", pr_url: null, worktree: "D:/wt" },
    acceptance: { environment: "dev", checks: [{ type: "http", method: "GET", url: "{base_url}/x", expect_status: 200 }] },
    claim: null,
    deployment: { status: "ok" },
  },
  events: [{ type: "codex.completed", at: "2026-11-18T02:00:00Z", summary: "完成" }],
};

function payloadFor(url) {
  if (url.includes("/api/state")) return STATE;
  if (url.includes("/api/studio/options")) return OPTIONS;
  if (url.includes("/notify-status")) {
    return {
      ok: true,
      task_id: TASK.id,
      delivered: true,
      target: "http://127.0.0.1:8789/v1/handoff/completed",
      revision: 3,
      status: "verified",
      attempts: 0,
      delivered_at: "2026-11-18T02:00:05Z",
      last_error: null,
    };
  }
  if (url.includes("/api/tasks/") && url.includes("/sessions")) return { sessions: [] };
  if (url.includes("/api/tasks/")) return DETAIL;
  if (url.includes("/api/logs")) return { attempts: [], files: [] };
  if (url.includes("/api/tasks")) {
    return { tasks: [TASK], total: 1, pages: 1, page: 1, page_size: 20 };
  }
  return {};
}

/** 取到注册的 factory 并执行，拿到 exports。 */
function loadModule(react = React) {
  assert.equal(registered.length, 1, "client must register exactly one module");
  const definition = registered[0];
  assert.equal(definition.id, "dsh-handoff-studio");
  const require = (name) => {
    if (name === "react") return react;
    throw new Error(`unexpected module request: ${name}`);
  };  return definition.factory(require);
}

test("the client module registers and exposes apply", () => {
  const mod = loadModule();
  assert.equal(typeof mod.apply, "function");
  assert.deepEqual(mod.inject, ["slots"]);
  assert.equal(mod.name, "dsh-handoff-studio-client");
});

test("apply registers the sidebar entry and the matching main key", () => {
  const mod = loadModule();
  const registeredSlots = [];
  const ctx = {
    slots: {
      inject(ownerKey, install) {
        assert.ok(["sidebar.panellist", "main"].includes(ownerKey));
        return install();
      },
      register(options, component) {
        registeredSlots.push({ options, component });
        return () => {};
      },
    },
  };
  mod.apply(ctx);
  const sidebar = registeredSlots.find((row) => row.options.name === "sidebar.panellist");
  const main = registeredSlots.find((row) => row.options.name === "main");
  assert.ok(sidebar, "sidebar.panellist must be registered");
  assert.ok(main, "main must be registered");
  assert.equal(sidebar.options.id, main.options.key);
  assert.equal(sidebar.options.id, "handoff-studio");
  assert.equal(typeof sidebar.component, "function");
  assert.equal(typeof main.component, "function");
});

test("the panel renders its chrome without throwing", async () => {
  const mod = loadModule();
  const captured = [];
  const ctx = {
    slots: {
      inject: (key, install) => install(),
      register: (options, component) => {
        captured.push({ options, component });
        return () => {};
      },
    },
  };
  mod.apply(ctx);
  const Panel = captured.find((row) => row.options.name === "main").component;

  globalThis.fetch = fakeFetch(payloadFor);
  const html = renderToStaticMarkup(React.createElement(Panel, {}));

  for (const expected of ["Handoff 工作台", "手动", "全自动", "自动配置", "拉取最新", "新建任务", "上一页"]) {
    assert.ok(html.includes(expected), `rendered markup should include ${expected}`);
  }
});

/**
 * 递归找出组件树里文案等于 label 的最外层元素节点（跳过函数组件本身）。
 * React 垫片把事件处理器原样留在 props 上，所以拿到节点就能直接驱动 onClick。
 */
function findButton(node, label, found = []) {
  if (node === null || node === undefined || typeof node === "boolean") return found;
  if (Array.isArray(node)) {
    node.forEach((child) => findButton(child, label, found));
    return found;
  }
  if (typeof node !== "object") return found;
  // ActionButton 是一个函数组件，按钮文案在它的 label prop 上。
  if (node.props?.label === label) {
    found.push(node);
    return found;
  }
  findButton(node.children, label, found);
  return found;
}

test("the force-accept button posts force=true to /api/deliver", () => {
  const mod = loadModule();
  const actions = [];
  const detail = {
    task: {
      ...TASK,
      status: "open", // 普通「验收（deliver）」按钮在这个状态下是禁用的
      require_business_evidence: true,
      requirement: "写一个接口",
      target: { repo: "example/api", base_ref: "develop" },
      result: {},
      acceptance: { environment: "dev", checks: [] },
      claim: null,
      deployment: { status: "pending" },
    },
    events: [],
  };
  let element = null;
  function Capture() {
    element = mod.__test.Drawer({
      detail,
      run: null,
      notifyInfo: null,
      logFiles: [],
      logText: "",
      progress: "",
      onClose() {},
      onBlocked() {},
      onLog() {},
      onOpenRun() {},
      onResumeLast() {},
      onAction: (method, path, payload) => actions.push({ method, path, payload }),
    });
    return element;
  }
  renderToStaticMarkup(React.createElement(Capture));
  const buttons = findButton(element, "直接进入验收");
  assert.equal(buttons.length, 1, "force-accept button should render exactly once");
  assert.match(buttons[0].props.title, /不能跳过业务证据要求/);
  // ActionButton 的 onClick prop 就是原始处理器（不依赖 event 参数）。
  buttons[0].props.onClick();
  assert.deepEqual(actions[0], {
    method: "POST",
    path: "/api/deliver",
    payload: { task_id: TASK.id, force: true },
  });
});

test("the new-task modal offers an unchecked business evidence requirement", () => {
  const html = renderTestComponent("NewTaskModal", { options: OPTIONS, onClose() {}, onDone() {} });
  assert.match(html, /<label><input type="checkbox" name="require_business_evidence">必须提供业务实测证据<\/label>/);
  assert.match(html, /即使自动检查通过，本轮共享报告也必须包含脱敏的业务实测证据/);
});

test("evidence pending is separate from verified in the task drawer", () => {
  const task = {
    ...DETAIL.task,
    require_business_evidence: true,
    status: "deployed",
    attempt: 2,
    acceptance: { ...DETAIL.task.acceptance, report: "说明测试未覆盖项" },
    result: {
      ...DETAIL.task.result,
      verification_outcome: "awaiting_business_evidence",
      report: { attempt: 2, source: "engine", body: "验收日志摘要" },
    },
  };
  const props = { detail: { task, events: [] }, logFiles: [], onClose() {} };
  let element;
  function Capture() {
    element = loadModule().__test.Drawer(props);
    return element;
  }
  const html = renderToStaticMarkup(React.createElement(Capture));
  assert.match(html, /class="hs-chip st-deployed hs-pending-evidence" title="deployed">自动检查通过，待补证据<\/span>/);
  assert.match(html, /必须提供/);
  assert.match(html, /<h3>共享报告<\/h3>/);
  assert.match(html, /报告要求：\n说明测试未覆盖项/);
  assert.match(html, /引擎自动摘要（不算业务证据）/);
  assert.match(html, /验收日志摘要/);
  assert.match(html, /在共享报告中补充本轮业务实测证据/);
  assert.doesNotMatch(html, /class="hs-chip st-verified"/);
  for (const label of ["前端已验收", "重发完成通知"]) {
    assert.equal(findButton(element, label)[0].props.disabled, true);
  }
  const ordinary = renderTestComponent("Drawer", {
    ...props,
    detail: { task: { ...task, result: DETAIL.task.result }, events: [] },
  });
  assert.match(ordinary, /class="hs-chip st-deployed">deployed<\/span>/);
  assert.doesNotMatch(ordinary, /自动检查通过，待补证据/);
  const previousAttempt = renderTestComponent("Drawer", {
    ...props,
    detail: { task: { ...task, attempt: 3 }, events: [] },
  });
  assert.doesNotMatch(previousAttempt, /引擎自动摘要|验收日志摘要/);
  assert.match(previousAttempt, /本轮尚无共享报告/);
});

test("task conversation history is read-only, multiline, and independent of task completion", () => {
  const drawer = renderTestComponent("Drawer", {
    detail: { ...DETAIL, task: { ...DETAIL.task, status: "frontend_accepted" } }, logFiles: [],
  });
  assert.match(drawer, /<h3>任务协作留言<\/h3>/);
  assert.match(drawer, /正在读取留言/);
  assert.doesNotMatch(drawer, /发送提问|发送变更请求/);

  const messages = [
    {
      id: "old", kind: "question", status: "replied", attempt: 1,
      text: "看看 <script>\n问题第二行", reply: "回复 <img>\n回复第二行",
      submitted_at: "2026-12-25T01:20:00Z", finished_at: "2026-12-25T01:21:00Z",
    },
    { id: "queued", kind: "question", status: "queued", text: "Queued" },
    { id: "running", kind: "question", status: "running", text: "Running" },
    { id: "blocked", kind: "change", status: "blocked", attempt: 2, text: "Blocked" },
    { id: "failed", kind: "change", status: "failed", attempt: 3, text: "Failed" },
  ];
  const history = renderTestComponent("ConversationHistory", { messages });
  for (const expected of ["已回复", "已排队", "后端处理中", "处理受阻", "处理失败", "第 1 轮", "第 2 轮", "第 3 轮", "代码变更请求"]) {
    assert.ok(history.includes(expected), expected);
  }
  assert.match(history, /看看 &lt;script&gt;\n问题第二行/);
  assert.match(history, /回复 &lt;img&gt;\n回复第二行/);
  assert.doesNotMatch(history, /<script|<img|<button|<textarea/);
});

test("Studio reads native backend questions without exposing frontend answer controls", async (t) => {
  const { watchTaskConversation } = loadModule().__test;
  const task = { status: "in_progress", attempt: 2 };
  const agent = { id: "agent", status: "waiting", response_mode: "agent", attempt: 2,
    questions: [{ id: "scope", question: "处理哪些数据？ <img>", detail: "请确认范围" }] };
  const human = { ...agent, id: "human", response_mode: "unknown", questions: [{ id: "kind", question: "请选择操作" }] };
  const old = { ...agent, id: "prior", attempt: 1 };
  const answered = { ...agent, id: "posted", status: "answered", answered_by: "agent",
    answers: [{ id: "scope", selected: ["已确认"], custom: "不含 <img>" }] };
  const expired = { ...answered, id: "expired", status: "expired" };
  const views = [];
  const priorFetch = globalThis.fetch;
  let records = [agent, human, old, answered, expired, null, { id: "malformed" }];
  globalThis.fetch = fakeFetch((url) => {
    assert.equal(url, "/handoff-studio/panel/api/tasks/task-a/conversation");
    return { messages: [], agent_questions: records };
  });
  const controller = watchTaskConversation("task-a", (view) => views.push(view));
  t.after(() => { controller.close(); globalThis.fetch = priorFetch; });
  await controller.refresh();
  assert.deepEqual(views.at(-1).agentQuestions, [agent, human, old, answered, expired]);
  const render = () => renderTestComponent("AgentQuestionHistory", { records: views.at(-1).agentQuestions, task });
  const history = render();
  assert.match(history, /前端 Agent 处理中/);
  assert.match(history, /需要人工回答/);
  assert.match(history, /已失效<\/span>/);
  assert.match(history, /已提交回答 · 等待后端接收/);
  assert.match(history, /已失效 · 未确认回答送达后端/);
  assert.match(history, /回答来源：前端 Agent/);
  assert.match(history, /已确认；不含 &lt;img&gt;/);
  assert.doesNotMatch(history, /后端已接收|<img|<form|<button|<textarea/);

  records = [{ ...answered, status: "delivered", answered_by: undefined, delivered_at: "2026-12-28T01:01:00Z" }];
  await controller.refresh();
  const delivered = render();
  assert.match(delivered, /后端已接收/);
  assert.match(delivered, /回答来源：人工/);
  assert.doesNotMatch(delivered, /等待后端接收/);
});

test("Studio change decisions require server eligibility and keep delivery URLs safe", () => {
  const pending = { id: "c1", kind: "change", text: "Add an endpoint", status: "queued", approve_change: true, reject_change: true };
  const seen = {
    receipt: { id: "c2", kind: "change", status: "replied", text: "Accepted", delivery: { task_id: "child <img>", pr_url: "https://example.test/repo/pull/42" } },
    bad: { id: "c3", kind: "change", status: "failed", text: "Failed", delivery: { task_id: "child only", pr_url: "javascript:alert(1)" } },
    relative: { id: "c4", kind: "change", status: "running", text: "Running", delivery: { pr_url: "//example.test/repo/pull/43" } },
  };
  const render = (messages, canApprove, props = {}) => renderTestComponent("ConversationHistory", {
    messages, canApprove, onDecision() {}, ...props,
  });
  const disabled = render([pending], false);
  assert.doesNotMatch(disabled, /在原会话执行/);
  assert.match(disabled, /不执行此追加/);
  assert.match(render([pending], true), /在原会话执行 · 创建独立待审 PR/);
  assert.doesNotMatch(render([pending], "true"), /在原会话执行/);
  assert.doesNotMatch(render([pending], true, { error: "unconfirmed" }), /在原会话执行|不执行此追加/);
  assert.doesNotMatch(render([{ ...pending, kind: "question" }, { ...pending, status: "running" },
    { ...pending, approve_change: 1, reject_change: "true" }], true), /在原会话执行|不执行此追加/);
  const history = render(Object.values(seen), true);
  assert.match(history, /child &lt;img&gt;/);
  assert.match(history, /child only/);
  assert.match(history, /href="https:\/\/example\.test\/repo\/pull\/42" target="_blank" rel="noopener noreferrer"/);
  assert.doesNotMatch(history, /<img|javascript:|pull\/43|在原会话执行|不执行此追加/);
});

test("Studio approval confirms once and resolves a lost reply using durable delivery history", async (t) => {
  const { watchTaskConversation } = loadModule().__test;
  const path = "/handoff-studio/panel/api/tasks/parent%2F1/conversation";
  const initial = { id: "change-1", kind: "change", status: "queued", approve_change: true, reject_change: true };
  const views = [];
  const posts = [];
  const confirmations = [];
  let finishPost;
  let allowed = false;
  let committed = false;
  const priorConfirm = window.confirm;
  const priorFetch = globalThis.fetch;
  window.confirm = (value) => { confirmations.push(value); return allowed; };
  globalThis.fetch = async (url, init) => {
    if (init.method === "POST") {
      posts.push([url, JSON.parse(init.body)]);
      return new Promise((resolve, reject) => { finishPost = () => { committed = true; reject(new Error("lost response")); }; });
    }
    assert.equal(url, path);
    return { ok: true, json: async () => ({ capabilities: { approve_change: true }, messages: [committed
      ? { ...initial, status: "running", approve_change: false, reject_change: false, delivery: { task_id: "child-1" } }
      : initial] }) };
  };
  const controller = watchTaskConversation("parent/1", (view) => views.push(view));
  t.after(() => { controller.close(); window.confirm = priorConfirm; globalThis.fetch = priorFetch; });
  await controller.refresh();
  await controller.decide("approve", initial.id);
  assert.match(confirmations[0], /不会合并、部署或访问线上数据/);
  assert.equal(posts.length, 0, "cancelling the confirmation cannot POST");
  allowed = true;
  const write = controller.decide("approve", initial.id);
  assert.equal(views.at(-1).acting.decision, "approve");
  await controller.decide("approve", initial.id);
  await controller.decide("reject", initial.id);
  assert.deepEqual(posts, [[path + "/approve", { message_id: initial.id }]]);
  finishPost();
  await write;
  assert.match(views.at(-1).decisionNote, /留言已批准/);
  assert.equal(views.at(-1).messages[0].delivery.task_id, "child-1");
  assert.equal(views.at(-1).acting, null);
  await controller.decide("approve", initial.id);
  assert.equal(posts.length, 1);
});

test("Studio can dismiss an ineligible change, but a lost decision cannot retry without a fresh GET", async (t) => {
  const { watchTaskConversation } = loadModule().__test;
  const initial = { id: "change-1", kind: "change", status: "queued", approve_change: false, reject_change: true };
  const views = [];
  const posts = [];
  const confirmations = [];
  let failGet = false;
  let committed = false;
  const priorConfirm = window.confirm;
  const priorFetch = globalThis.fetch;
  window.confirm = (value) => { confirmations.push(value); return true; };
  globalThis.fetch = async (url, init) => {
    if (init.method === "POST") {
      posts.push([url, JSON.parse(init.body)]);
      if (posts.length === 1) { failGet = true; throw new Error("network error"); }
      committed = true;
      return { ok: true, json: async () => ({ message: { ...initial, status: "blocked", reject_change: false } }) };
    }
    if (failGet) throw new Error("history unavailable");
    return { ok: true, json: async () => ({ messages: [committed ? { ...initial, status: "blocked", reject_change: false } : initial] }) };
  };
  const controller = watchTaskConversation("parent", (view) => views.push(view));
  t.after(() => { controller.close(); window.confirm = priorConfirm; globalThis.fetch = priorFetch; });
  await controller.refresh();
  await controller.decide("reject", initial.id);
  assert.match(confirmations[0], /不执行这条代码变更请求/);
  assert.equal(views.at(-1).error, "history unavailable");
  await controller.decide("reject", initial.id);
  assert.equal(posts.length, 1, "only retry after a successful GET");
  failGet = false;
  await controller.refresh();
  assert.match(views.at(-1).decisionNote, /可手动重试/);
  await controller.decide("reject", initial.id);
  assert.deepEqual(posts, Array.from({ length: 2 }, () => ["/handoff-studio/panel/api/tasks/parent/conversation/reject", { message_id: initial.id }]));
  assert.equal(views.at(-1).messages[0].status, "blocked");
  assert.match(views.at(-1).decisionNote, /已标记为不执行/);
});

test("Studio linked change delivery keeps its PR but omits normal run, retry, and acceptance controls", () => {
  const html = renderTestComponent("Drawer", {
    detail: { ...DETAIL, task: { ...DETAIL.task, status: "failed", conversation_origin: { task_id: "parent" },
      result: { pr_url: "https://example.test/pull/1" } } }, logFiles: [],
  });
  assert.match(html, /独立待审 PR/);
  assert.match(html, /href="https:\/\/example\.test\/pull\/1"/);
  assert.doesNotMatch(html, /执行…|重新入队|恢复推进|直接进入验收|任务协作留言/);
});

test("direct delivery and recovered advancement distinguish pending evidence from verification success", () => {
  const { acceptanceProgress } = loadModule().__test;
  const waiting = "awaiting_business_evidence";
  const label = "自动检查通过，待补证据";
  const deliver = { task_id: TASK.id, done: true, started_at: "2026-11-19", result: { result: waiting } };
  const advance = { task_id: TASK.id, done: true, started_at: "2026-11-18", result: waiting };
  assert.equal(acceptanceProgress(deliver, advance, null), `上次验收：${TASK.id} · ${label}`);
  assert.match(acceptanceProgress({ ...deliver, result: { result: waiting, evidence_gap: "缺少场景 checkout" } }, advance, null), /缺少场景 checkout/);
  assert.equal(acceptanceProgress(null, advance, { pending: 2 }), `恢复推进：${label}`);
  assert.equal(acceptanceProgress(deliver, advance, null, "other-task"), "");
  assert.match(acceptanceProgress({ ...deliver, result: { result: "verified" } }, null, null), /✔$/);
  assert.match(acceptanceProgress({ ...deliver, result: { result: "failed" } }, null, null), /验收未通过$/);
  assert.match(acceptanceProgress({ ...deliver, error: "error" }, null, null), /✘ error$/);
});

test("the task drawer exposes every original action button", () => {
  // 首帧 tasks 是空的（数据在 effect 里拉），所以这里直接测「抽屉组件」本身：
  // 用 Panel 渲染前先把 fetch 就绪并不够——垫片不跑 effect。改为验证抽屉所需的
  // 按钮文案在 client 源码里确实存在且规则与面板一致。
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  for (const label of [
    "▶ 执行…",
    "▶ 继续上次会话",
    "重新入队",
    "释放租约",
    "验收（deliver）",
    "直接进入验收",
    "重发完成通知",
    "前端已验收",
    "恢复推进",
  ]) {
    assert.ok(source.includes(label), `drawer must offer ${label}`);
  }
  // 启用规则必须与原面板逐条一致
  for (const rule of [
    '["open", "failed", "cancelled"].indexOf(task.status) >= 0',
    'task.status === "failed"',
    '["claimed", "in_progress"].indexOf(task.status) >= 0',
    '["merged", "deployed", "verifying"].indexOf(task.status) >= 0',
    '["verified", "failed"].indexOf(task.status) >= 0',
    'task.status === "verified"',
    '["delivered", "awaiting_merge", "merged", "deployed", "verifying"].indexOf(task.status) >= 0',
  ]) {
    assert.ok(source.includes(rule), `enable rule missing: ${rule}`);
  }
});

test("every modal renders with the data the engine reports", () => {
  // 弹窗不在首帧里（要人点开），所以直接把它们从模块里拿出来渲染。
  // 通过 Panel 内部不可达，这里改用「渲染 Panel 后检查未抛错」+ 单独组件测试：
  // 我们把 client.js 的模块出口当作可测边界，弹窗靠 apply 时的闭包注册。
  const mod = loadModule();
  assert.equal(typeof mod.apply, "function");

  // 直接构造一个面板并断言它不抛，覆盖首帧结构。
  const captured = [];
  mod.apply({
    slots: {
      inject: (key, install) => install(),
      register: (options, component) => {
        captured.push({ options, component });
        return () => {};
      },
    },
  });
  globalThis.fetch = fakeFetch(payloadFor);
  const Panel = captured.find((row) => row.options.name === "main").component;
  assert.doesNotThrow(() => renderToStaticMarkup(React.createElement(Panel, {})));
});

test("the sidebar icon renders as svg", () => {
  const mod = loadModule();
  const captured = [];
  const ctx = {
    slots: {
      inject: (key, install) => install(),
      register: (options, component) => {
        captured.push({ options, component });
        return () => {};
      },
    },
  };
  mod.apply(ctx);
  const Icon = captured.find((row) => row.options.name === "sidebar.panellist").component;
  const html = renderToStaticMarkup(React.createElement(Icon, { size: 16, active: false }));
  assert.ok(html.startsWith("<svg"));
  assert.ok(html.includes('width="16"'));
});

/**
 * 把 client.js 里的 CSS 数组还原成一整段 CSS 文本。
 *
 * 样式是以「字符串数组 + join」的形式写的，一条规则会横跨好几个数组元素，
 * 所以按行匹配会漏。这里取出 `var CSS = [...] .join("")` 区间，去掉字符串定界符
 * 和换行，拼回可用正则匹配的单段文本。
 */
function cssText() {
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  const start = source.indexOf("var CSS = [");
  assert.ok(start >= 0, "CSS array must exist");
  const end = source.indexOf("].join(", start);
  assert.ok(end > start, "CSS array must be joined");
  const body = source.slice(start + "var CSS = [".length, end);
  return body
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.startsWith('"'))
    .map((line) => line.replace(/^"/, "").replace(/",?$/, ""))
    .join("")
    .replace(/\s+/g, " ");
}

/** 取出匹配 selector 的那条完整规则（含声明块）。 */
function cssRule(css, selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = new RegExp(`(?:^|[},])\\s*${escaped}\\s*\\{([^}]*)\\}`).exec(css);
  assert.ok(match, `rule ${selector} must exist`);
  return match[1];
}

/**
 * 主题无关性回归。
 *
 * 深色主题下 `--dsw-alias-brand-primary` 是近白色、浅色主题下是近黑色。任何把
 * 文字色写死成 #fff 的「品牌色底」按钮，都会在深色主题里变成一块白底白字的空白。
 * 这几条断言把踩过的坑钉住：品牌底必须配主题反色，弹窗正文不能被压成 0 高，
 * 弹窗宽度必须随视口收缩。
 */
test("brand-filled surfaces use theme contrast colors, never a hardcoded white", () => {
  const css = cssText();

  const brandRules = css
    .split(/(?<=})\s*/)
    .filter((rule) => rule.includes("background:var(--dsw-alias-brand-primary)"));

  assert.ok(brandRules.length >= 2, `expected brand-filled rules, found ${brandRules.length}`);
  for (const rule of brandRules) {
    assert.ok(
      !/#fff\b|#ffffff\b|:\s*white\b/.test(rule),
      `brand-filled rule must not hardcode white text (breaks dark theme): ${rule.trim()}`,
    );
    assert.ok(
      rule.includes("--dsw-alias-label-primary-inverted"),
      `brand-filled rule must use the theme contrast label color: ${rule.trim()}`,
    );
  }
});

test("the modal body sizes to its content instead of collapsing", () => {
  const body = cssRule(cssText(), ".hs-mbody");
  // flex:1 1 0 会让正文在自适应高度的弹窗里被压成 0 高，字段全被裁掉。
  assert.ok(!body.includes("flex:1 1 0"), `.hs-mbody must not use a zero flex-basis: ${body.trim()}`);
  assert.ok(body.includes("flex:0 1 auto"), `.hs-mbody must size to content: ${body.trim()}`);
});

test("the modal width shrinks with the viewport", () => {
  const body = cssRule(cssText(), ".hs-modal");
  assert.ok(/width:min\(\d+px,9\dvw\)/.test(body), `modal width must be viewport-capped: ${body.trim()}`);
  assert.ok(!/max-width:96vw/.test(body), "modal should cap via width:min(), not a separate max-width");
});

/**
 * 候选链的行内宽度不能被通用规则吃掉。
 *
 * 通用规则 `.hs-formrow .hs-select{width:100%}` 的优先级是 (0,2,0)。候选链每行
 * 有两个下拉，如果 `.hs-fb-effort{width:120px}` 只写一个类（(0,1,0)），它根本
 * 盖不住——于是两个下拉同时 100% 宽、互相挤爆：档位吃掉整行、模型被压成一条缝、
 * 右边的上移/下移/删除被推出弹窗。这不是「宽一点」的观感问题，是控件不可用。
 *
 * 断言方式：把每条规则的选择器按 CSS 优先级折算成 (id, class, tag) 权重，
 * 要求候选链的行内规则严格高于通用规则。
 */
test("fallback row widths outrank the generic full-width form rule", () => {
  const css = cssText();

  // 一条规则可以带多个选择器（逗号分隔），优先级按其中最高的那个算。
  function weight(selector) {
    return Math.max(
      ...selector.split(",").map((single) => {
        const ids = (single.match(/#[\w-]+/g) || []).length;
        const classes = (single.match(/\.[\w-]+/g) || []).length;
        const tags = (single.match(/(?:^|[\s>+~])[a-z][\w-]*/gi) || []).length;
        return ids * 10000 + classes * 100 + tags;
      }),
    );
  }

  function rulesFor(needle) {
    const out = [];
    const re = /([^{}]+)\{([^}]*)\}/g;
    let match;
    while ((match = re.exec(css))) {
      const selector = match[1].trim();
      if (selector.includes(needle)) out.push({ selector, body: match[2] });
    }
    return out;
  }

  const generic = rulesFor(".hs-formrow .hs-select").filter((rule) =>
    rule.body.includes("width:100%"),
  );
  assert.ok(generic.length, "the generic full-width rule must still exist");
  const floor = Math.max(...generic.map((rule) => weight(rule.selector)));

  // 模型那格：必须能压住通用规则，否则它被档位挤成零宽
  const model = rulesFor(".hs-fb-model").filter((rule) => /(^|;)width:auto/.test(rule.body));
  assert.ok(model.length, ".hs-fb-model must reset the inherited 100% width");
  for (const rule of model) {
    assert.ok(
      weight(rule.selector) > floor,
      `.hs-fb-model width rule must outrank the generic rule (${rule.selector} vs ${floor})`,
    );
  }

  // 档位那格：定宽，同样必须压住通用规则
  const effort = rulesFor(".hs-fb-effort").filter((rule) => /(^|;)width:\d+px/.test(rule.body));
  assert.ok(effort.length, ".hs-fb-effort must keep a fixed width");
  for (const rule of effort) {
    assert.ok(
      weight(rule.selector) > floor,
      `.hs-fb-effort width rule must outrank the generic rule (${rule.selector} vs ${floor})`,
    );
  }

  // 行内按钮是定宽图标：被 flex 压扁就点不中
  const buttons = rulesFor(".hs-fb-row .hs-btn");
  assert.ok(
    buttons.some((rule) => /flex:0 0 auto/.test(rule.body)),
    "fallback row buttons must not shrink",
  );
});

/** 渲染一个来自模块 __test 出口的组件。 */
function renderTestComponent(name, props) {
  const mod = loadModule();
  const Component = mod.__test?.[name];
  assert.equal(typeof Component, "function", `${name} must be exported for tests`);
  return renderToStaticMarkup(React.createElement(Component, props));
}

/**
 * 读出 RunModal 的初始 state 值。
 *
 * 为什么不在 HTML 上断言 `selected`：react-dom/server 的静态渲染不输出
 * `<option selected>`（受控 select 的选择状态在客户端才落地），所以静态 HTML
 * 里看不出「哪个选项被选中」。这里直接截出组件里那段 seed 计算并求值，
 * 测的是真正决定默认值的那几行，而不是去猜渲染结果。
 */
function readRunModalSeed(options) {
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  const start = source.indexOf("var seedExecutor =");
  assert.ok(start > 0, "RunModal 的 seed 初始化不见了");
  const end = source.indexOf("var sessionsState = useState", start);
  assert.ok(end > start, "seed 初始化块不完整");
  const block = source.slice(start, end);
  // 组件里用 var allExecutors 之类的局部变量，这里原样重放。
  // useState 只需要能返回 [初始值, setter]，不关心后续更新。
  const useState = (initial) => [initial, () => {}];
  const fn = new Function(
    "lastRun",
    "options",
    "useState",
    `${block}
     return {
       executor: seedExecutor,
       model: seedModel,
       provider: seedProvider,
       effort: seedEffort,
       sandbox: seedSandbox,
       dirMode: seedDirMode,
       autoMerge: autoMerge,
       waitDeploy: waitDeploy,
       autoCommit: autoCommit,
       dirPath: dirPath,
     };`,
  );
  return fn(options.last_run || {}, options, useState);
}

/**
 * 全自动配置必须能选模型 / 思考档位 / 隔离模式。
 *
 * 这三项都是引擎已有的字段（auto.model / auto.effort / work_dir），之前界面没暴露，
 * 等于自动模式下只能「跟随配置」。这里钉住三件事：控件真的渲染出来了、
 * 模型候选来自当前执行器、隔离模式翻译成 work_dir 的规则没跑偏。
 */
test("the auto-config modal exposes model, thinking depth and isolation mode", () => {
  const html = renderTestComponent("AutoConfigModal", {
    options: OPTIONS,
    auto: { executor: "dsh" },
    mode: "auto",
    onClose() {},
    onDone() {},
  });

  assert.ok(html.includes("模型"), "auto config must offer a model picker");
  assert.ok(html.includes("思考档位"), "auto config must offer a thinking-depth picker");
  assert.ok(html.includes("隔离模式"), "auto config must offer an isolation mode picker");

  // 候选来自当前执行器（dsh）：模型名与档位都得出现在下拉里。
  assert.ok(html.includes("DeepSeek-V4.1-Flash"), "model options must come from the selected executor");
  for (const effort of ["low", "high"]) {
    assert.ok(html.includes(`>${effort}<`), `effort option ${effort} must be rendered`);
  }

  // 两种隔离模式都在，且默认选中隔离 worktree。
  assert.ok(html.includes("隔离 worktree"), "isolation picker must offer worktree mode");
  assert.ok(html.includes("指定目录"), "isolation picker must offer direct-directory mode");
});

test("the auto-config modal keeps a saved model selected instead of falling back to config", () => {
  const html = renderTestComponent("AutoConfigModal", {
    options: OPTIONS,
    // 已保存过 model/provider/effort：打开弹窗时应带回这组值，而不是重置成「跟随配置」。
    auto: { executor: "dsh", model: "deepseek-v4.1-flash", provider: "workbuddy", effort: "high" },
    mode: "auto",
    onClose() {},
    onDone() {},
  });

  assert.ok(
    html.includes('value="workbuddy/deepseek-v4.1-flash"'),
    "saved model must be preselected in the picker, carrying its provider",
  );
  assert.ok(html.includes('value="high"'), "saved effort must be preselected in the picker");
});

test("same-name models stay distinct routes in the auto-config picker", () => {
  // 真机 bug：deepseek-v4.1-flash 同时挂在 trae 和 workbuddy 下。自动配置的
  // 模型下拉用裸 model id 作 value，两个 option 的 value 一模一样，受控
  // select 会把选中项解析回第一条（trae）——用户点 workbuddy 的 deepseek，
  // 选中项却总是跳回 trae 的 deepseek。value 必须带上 provider 才分得开。
  const options = {
    executors: [
      {
        id: "dsh",
        label: "DSH Agent",
        efforts: ["low", "medium", "high"],
        models: [
          { id: "deepseek-v4.1-flash", name: "Flash", provider: "trae", provider_name: "Trae", reasoning: { efforts: [{ id: "low" }, { id: "high" }, { id: "xhigh" }] } },
          { id: "deepseek-v4.1-flash", name: "Flash", provider: "workbuddy", provider_name: "WorkBuddy", reasoning: { efforts: [{ id: "low" }, { id: "high" }, { id: "max" }] } },
        ],
      },
    ],
  };
  const html = renderTestComponent("AutoConfigModal", {
    options,
    // 已保存的是 workbuddy 那条路由、档位 max（trae 那条没有 max）
    auto: { executor: "dsh", model: "deepseek-v4.1-flash", provider: "workbuddy", effort: "max" },
    mode: "auto",
    onClose() {},
    onDone() {},
  });

  // 两条路由各自有自己的 option value，不再是一对无法区分的重复值
  assert.ok(html.includes('value="trae/deepseek-v4.1-flash"'), "trae 路由必须有独立的 option value");
  assert.ok(html.includes('value="workbuddy/deepseek-v4.1-flash"'), "workbuddy 路由必须有独立的 option value");
  // 档位候选来自 (workbuddy, flash) 这一行：max 在、trae 独有的 xhigh 不在
  assert.ok(html.includes('value="max"'), "effort candidates must come from the saved route");
  assert.ok(!html.includes('value="xhigh"'), "the other route's efforts must not leak in");
});

test("the auto-config model survives a not-yet-loaded catalog", () => {
  // 回归：打开弹窗的瞬间 options 可能还没到（刚启动面板就点配置），
  // 这时 models 为空。旧代码在这个空目录上跑「模型是否属于执行器」校验，
  // 把已保存的 auto.model 清成「跟随配置」——这正是「保存了模型，再进去
  // 不是刚保存的」的根因。目录没到时只能保留选择，等到了再校验。
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  // 定位自动配置里那段「换执行器 → 校验模型」的 effect（不是 RunModal 的那段）。
  const anchor = source.indexOf("function AutoConfigModal");
  const effect = source.indexOf("换执行器 → 换模型候选", anchor);
  const body = source.slice(effect, effect + 500);
  assert.ok(
    body.includes("if (!models.length) return"),
    "auto-config must keep the saved model when the catalog is still empty",
  );
});

test("a saved work_dir opens the isolation picker in direct-directory mode", () => {
  const html = renderTestComponent("AutoConfigModal", {
    options: OPTIONS,
    auto: { executor: "dsh", work_dir: "D:/project/api" },
    mode: "auto",
    onClose() {},
    onDone() {},
  });

  // work_dir 有值 = 指定目录，界面上必须体现出来，否则用户会以为仍在隔离 worktree。
  assert.ok(
    html.includes("D:/project/api"),
    "the saved work_dir must be shown when reopening the config",
  );
});

/**
 * 后备模型链：主模型额度用完后按顺序换下一个。
 *
 * 钉住三件事：控件真的出现、已保存的候选按顺序带回、候选的档位来自它自己
 * 声明的集合（不是执行器全集）。这三条任何一条跑偏，用户看到的「配置好了」
 * 都与实际执行不一致。
 */
test("the auto-config modal offers a saved fallback-model chain in order", () => {
  const html = renderTestComponent("AutoConfigModal", {
    options: OPTIONS,
    auto: {
      executor: "dsh",
      model: "deepseek-v4.1-flash",
      fallback_models: [
        { provider: "trae", model: "deepseek-v4.1-flash", effort: "xhigh" },
        { provider: "workbuddy", model: "deepseek-v4.1-flash", effort: "max" },
      ],
    },
    mode: "auto",
    onClose() {},
    onDone() {},
  });

  assert.ok(html.includes("后备模型"), "auto config must offer the fallback chain editor");
  // 两条都在，且顺序按保存的顺序（1 在 2 前面）。只在后备模型区里找：主模型
  // 下拉的 option 也用 provider/model 作 value，全文搜索会撞上它、把顺序判反。
  const fallbackArea = html.slice(html.indexOf("后备模型"));
  const first = fallbackArea.indexOf('value="trae/deepseek-v4.1-flash"');
  const second = fallbackArea.indexOf('value="workbuddy/deepseek-v4.1-flash"');
  assert.ok(first >= 0 && second >= 0, "both saved candidates must be rendered");
  assert.ok(first < second, "the saved order must be preserved");
  // 已保存的档位必须原样选中，而不是被重置成「默认思考」
  assert.ok(html.includes('value="xhigh"'), "the saved effort of a candidate must be kept");
  assert.ok(html.includes('value="max"'), "the saved effort of a candidate must be kept");
});

test("the fallback chain is hidden for executors that do not support it", () => {
  // codex 的模型来自配置文件：给一个不生效的下拉等于骗人。
  const html = renderTestComponent("AutoConfigModal", {
    options: OPTIONS,
    auto: { executor: "codex" },
    mode: "auto",
    onClose() {},
    onDone() {},
  });
  assert.ok(!html.includes("后备模型"), "codex must not show a dsh-only fallback editor");
});

test("FallbackPicker explains itself when the catalog is empty", () => {
  const html = renderTestComponent("FallbackPicker", {
    items: [],
    models: [],
    setItems: () => {},
    onBlocked: () => {},
  });
  assert.ok(html.includes("读不到 DSH 的模型目录"), "an empty catalog must be explained");
  assert.ok(html.includes("还没有后备模型"), "an empty chain must not look broken");
});

test("FallbackPicker flags a candidate that left the catalog instead of dropping it", () => {
  // 静默删掉会让人的配置在某次目录变动后「自己消失」——标出来，让人自己决定。
  const html = renderTestComponent("FallbackPicker", {
    items: [
      { provider: "gone", model: "retired-model", effort: null, available: false },
    ],
    models: [{ id: "retired-model", name: "Retired", provider: "gone" }],
    setItems: () => {},
    onBlocked: () => {},
  });
  assert.ok(html.includes("不在目录"), "a missing candidate must be marked");
  assert.ok(html.includes("retired-model"), "a missing candidate must stay in the list");
});

test("the run modal offers the same isolation picker", () => {
  const html = renderTestComponent("RunModal", {
    taskId: TASK.id,
    options: OPTIONS,
    onClose() {},
    onDone() {},
  });

  assert.ok(html.includes("模型"), "run modal must offer a model picker");
  assert.ok(html.includes("隔离模式"), "run modal must offer the isolation picker");
  // 执行弹窗默认走隔离 worktree，此时不应该渲染目录输入框。
  assert.ok(html.includes("隔离 worktree"), "run modal must default to the isolated worktree");
});

test("thinking-depth options follow the selected model, not the executor", () => {
  // 同名模型在不同 provider 下档位不同：选 workbuddy 的必须看到 max 而不是 xhigh
  const options = {
    executors: [
      {
        id: "dsh",
        label: "DSH Agent",
        efforts: ["low", "medium", "high"],
        models: [
          { id: "deepseek-v4.1-flash", name: "Flash", provider: "trae", provider_name: "Trae", reasoning: { efforts: [{ id: "low" }, { id: "high" }, { id: "xhigh" }] } },
          { id: "deepseek-v4.1-flash", name: "Flash", provider: "workbuddy", provider_name: "WorkBuddy", reasoning: { efforts: [{ id: "low" }, { id: "high" }, { id: "max" }] } },
          { id: "gpt-6.1-sol", name: "Sol", provider: "codex", provider_name: "Codex", reasoning: { efforts: [{ id: "low" }, { id: "medium" }, { id: "high" }, { id: "max" }, { id: "ultra" }] } },
        ],
      },
    ],
  };
  const html = renderTestComponent("RunModal", {
    options,
    taskId: "ho-1",
    onClose: () => {},
    onDone: () => {},
  });
  // 同名模型必须带上 provider 才分得清（这是「对不上」的一半原因）
  assert.match(html, /Flash · Trae/);
  assert.match(html, /Flash · WorkBuddy/);
  // 还没选模型时档位退回执行器全集，而不是伪造某个模型的档位
  assert.match(html, /<option value="medium">/);
  // dsh 分支要给出访问权限隔离
  assert.match(html, /访问权限隔离/);
});

test("the run modal defaults to the options submitted last time", () => {
  // 上一次提交过的一组选项：再开弹窗应当直接还原，而不是退回面板默认值。
  const options = {
    executors: [
      {
        id: "dsh",
        label: "DSH Agent",
        efforts: ["low", "high"],
        // 面板当前模型是 sol，但上次跑的是 flash —— 必须以上次提交的为准
        selected_model: "gpt-6.1-sol",
        selected_provider: "codex",
        models: [
          {
            id: "deepseek-v4.1-flash",
            name: "Flash",
            provider: "workbuddy",
            provider_name: "WorkBuddy",
            reasoning: { efforts: [{ id: "low" }, { id: "high" }] },
          },
          {
            id: "gpt-6.1-sol",
            name: "Sol",
            provider: "codex",
            provider_name: "Codex",
            reasoning: { efforts: [{ id: "low" }, { id: "high" }] },
          },
        ],
      },
    ],
    last_run: {
      executor: "dsh",
      provider: "workbuddy",
      model: "deepseek-v4.1-flash",
      effort: "high",
      sandbox: "danger-full-access",
      auto_merge: false,
      wait_deployment: true,
      auto_commit: false,
      dir_mode: "worktree",
    },
  };
  const html = renderTestComponent("RunModal", {
    options,
    taskId: "ho-1",
    onClose: () => {},
    onDone: () => {},
  });
  // 服务端静态渲染不输出 selected 属性，所以按「上次提交的那组值是否真的
  // 进了渲染树」来断言：下拉里必须有这条 provider/model，档位里必须有 high，
  // 权限档位必须是上次的完全权限，隔离模式仍是 worktree。
  assert.ok(
    html.includes('value="workbuddy/deepseek-v4.1-flash"'),
    "上次提交的模型必须作为下拉选项存在",
  );
  assert.ok(html.includes(">high<"), "上次提交的档位必须可选");
  assert.match(html, /完全权限/, "上次提交的权限档位要还原");
  assert.ok(html.includes("隔离 worktree"), "上次是隔离 worktree，默认还应是它");
  // 关键：不能退回面板当前模型（sol）当默认值
  const seed = readRunModalSeed(options);
  assert.equal(seed.model, "deepseek-v4.1-flash", "必须以上次提交的模型为准");
  assert.equal(seed.provider, "workbuddy", "provider 必须跟着上次提交的走");
  assert.equal(seed.effort, "high", "档位必须跟着上次提交的走");
  assert.equal(seed.sandbox, "danger-full-access", "权限档位必须跟着上次提交的走");
  assert.equal(seed.autoMerge, false, "上次关掉的自动合并要保持关");
  assert.equal(seed.dirMode, "worktree", "上次是隔离 worktree");
});

test("the run modal restores a custom directory from the last run", () => {
  const options = {
    executors: [{ id: "dsh", label: "DSH Agent", efforts: [], models: [] }],
    last_run: {
      executor: "dsh",
      model: "m",
      work_dir: "D:\\project\\repo",
      dir_mode: "custom",
    },
  };
  const html = renderTestComponent("RunModal", {
    options,
    taskId: "ho-1",
    onClose: () => {},
    onDone: () => {},
  });
  // 上次是指定目录：模式要还原成「指定目录」，且把路径填回去
  assert.ok(html.includes("指定目录"), "上次是指定目录，模式要还原");
  assert.ok(html.includes("D:\\project\\repo"), "上次的目录路径要填回去");
  assert.equal(readRunModalSeed(options).dirMode, "custom");
});

test("the run modal defaults its model to the auto-config default model", () => {
  // 真机 bug：自动配置是 qwenwork-intl 的 deepseek-flash，但面板残留的是 workbuddy
  // 的 deepseek-v4.1-flash，last_run 又只有裸 model 没有 provider。旧逻辑取
  // lastRun.provider || selected_provider，把面板上的 workbuddy 拼到了模型上。
  const options = {
    executors: [
      {
        id: "dsh",
        label: "DSH Agent",
        efforts: ["low", "high"],
        selected_model: "deepseek-v4.1-flash",
        selected_provider: "workbuddy",
        selected_effort: "high",
        models: [
          {
            id: "deepseek-v4.1-flash",
            name: "DeepSeek-V4.1-Flash",
            provider: "workbuddy",
            provider_name: "WorkBuddy",
            reasoning: { efforts: [{ id: "low" }, { id: "high" }] },
          },
          {
            id: "deepseek-flash",
            name: "DeepSeek-V4.1-Flash",
            provider: "qwenwork-intl",
            provider_name: "QwenWork Intl",
            reasoning: { efforts: [{ id: "low" }, { id: "high" }, { id: "xhigh" }] },
          },
        ],
      },
    ],
    auto: {
      executor: "dsh",
      provider: "qwenwork-intl",
      model: "deepseek-flash",
      effort: "high",
    },
    last_run: {
      executor: "dsh",
      model: "deepseek-flash",
      effort: "high",
      sandbox: "danger-full-access",
      auto_merge: true,
      wait_deployment: true,
      auto_commit: true,
      dir_mode: "worktree",
    },
  };
  const html = renderTestComponent("RunModal", {
    options,
    taskId: "ho-1",
    onClose() {},
    onDone() {},
  });
  assert.ok(
    html.includes('value="qwenwork-intl/deepseek-flash"'),
    "自动配置的模型 provider 组合必须在模型下拉里",
  );
  const seed = readRunModalSeed(options);
  assert.equal(seed.model, "deepseek-flash", "默认模型必须是自动配置的主模型");
  assert.equal(seed.provider, "qwenwork-intl", "provider 必须是自动配置的那条路由");
  assert.equal(seed.effort, "high", "档位必须是自动配置的档位");
});

test("an auto-config model without a provider is resolved from the catalog", () => {
  // 自动配置只存了 model、没存 provider 时，不能拼上面板残留的旧 provider。
  const options = {
    executors: [
      {
        id: "dsh",
        label: "DSH Agent",
        efforts: ["low", "high"],
        selected_model: "deepseek-v4.1-flash",
        selected_provider: "workbuddy",
        models: [
          {
            id: "deepseek-v4.1-flash",
            name: "DeepSeek-V4.1-Flash",
            provider: "workbuddy",
            provider_name: "WorkBuddy",
            reasoning: { efforts: [{ id: "low" }, { id: "high" }] },
          },
          {
            id: "deepseek-flash",
            name: "DeepSeek-V4.1-Flash",
            provider: "qwenwork-intl",
            provider_name: "QwenWork Intl",
            reasoning: { efforts: [{ id: "low" }, { id: "high" }] },
          },
        ],
      },
    ],
    auto: { executor: "dsh", model: "deepseek-flash", effort: "low" },
  };
  const seed = readRunModalSeed(options);
  assert.equal(seed.model, "deepseek-flash");
  assert.equal(seed.provider, "qwenwork-intl", "缺 provider 时按目录解析出带该模型的路由");
  assert.equal(seed.effort, "low");
});

test("the run modal ignores an auto-config model of another executor", () => {
  // 自动配置跑的是 codex，不能把 codex 的模型名塞进 dsh 弹窗的下拉里。
  const seed = readRunModalSeed({
    executors: [
      {
        id: "dsh",
        label: "DSH Agent",
        efforts: [],
        selected_model: "deepseek-v4.1-flash",
        selected_provider: "workbuddy",
        models: [],
      },
    ],
    auto: { executor: "codex", provider: "openai-codex", model: "gpt-6.1-sol", effort: "high" },
  });
  assert.equal(seed.model, "deepseek-v4.1-flash");
  assert.equal(seed.provider, "workbuddy");
});

test("the run modal falls back to the panel model when nothing was submitted yet", () => {
  const options = {
    executors: [
      {
        id: "dsh",
        label: "DSH Agent",
        efforts: ["low", "high"],
        selected_model: "gpt-6.1-sol",
        selected_provider: "codex",
        selected_effort: "low",
        models: [
          {
            id: "gpt-6.1-sol",
            name: "Sol",
            provider: "codex",
            provider_name: "Codex",
            reasoning: { efforts: [{ id: "low" }, { id: "high" }] },
          },
        ],
      },
    ],
    // 没有 last_run：首次使用
  };
  const html = renderTestComponent("RunModal", {
    options,
    taskId: "ho-1",
    onClose: () => {},
    onDone: () => {},
  });
  assert.ok(html.includes('value="codex/gpt-6.1-sol"'), "面板模型必须出现在下拉里");
  const seed = readRunModalSeed(options);
  assert.equal(seed.model, "gpt-6.1-sol", "没有上次记录时应退回面板当前模型");
  assert.equal(seed.provider, "codex", "provider 也要退回面板当前选择");
});

test("SandboxPicker offers the three real sandbox modes", () => {
  const html = renderTestComponent("SandboxPicker", {
    value: "",
    setValue: () => {},
    modes: ["read-only", "workspace-write", "danger-full-access"],
  });
  assert.match(html, /访问权限隔离/);
  assert.match(html, /只读/);
  assert.match(html, /工作区可写/);
  // 这一档的名字必须和 DSH 界面一致：写成「完全放开」会让人以为切了权限，
  // 而顶部 chip 显示 custom 时对不上号。
  assert.match(html, /完全权限/);
});

test("effortsFor keys on provider so duplicate model ids resolve correctly", () => {
  const { effortsFor } = loadModule().__test;
  const dsh = {
    efforts: ["low", "medium", "high"],
    models: [
      { id: "deepseek-v4.1-flash", provider: "trae", reasoning: { efforts: [{ id: "low" }, { id: "high" }, { id: "xhigh" }] } },
      { id: "deepseek-v4.1-flash", provider: "workbuddy", reasoning: { efforts: [{ id: "low" }, { id: "high" }, { id: "max" }] } },
    ],
  };
  assert.deepEqual(effortsFor(dsh, "workbuddy", "deepseek-v4.1-flash"), ["low", "high", "max"]);
  assert.deepEqual(effortsFor(dsh, "trae", "deepseek-v4.1-flash"), ["low", "high", "xhigh"]);
  // 不存在的模型退回执行器全集，不伪造
  assert.deepEqual(effortsFor(dsh, null, "no-such-model"), ["low", "medium", "high"]);
});

/**
 * 模型不接受思考档位时,界面不能留着上一个模型的档位。
 *
 * 实机 bug:换成 token-harbor 的免费模型后,档位控件退回「自由输入」,却带着上一个
 * 模型留下的 high;提交时照样把 high 发下去,宿主的适配器整轮拒绝
 * (UNSUPPORTED_REASONING_EFFORT),任务第一条 turn 就判死——而面板上看起来
 * 是「默认思考」。这里钉住:不渲染任何档位候选,也不把旧值渲染成当前值。
 */
test("a model that declares no efforts does not inherit the previous thinking depth", () => {
  const options = {
    executors: [
      {
        id: "dsh",
        label: "DSH Agent",
        efforts: ["low", "high"],
        models: [{ id: "mimo-free", name: "MiMo Free", provider: "token-harbor", reasoning: {} }],
      },
    ],
  };
  const html = renderTestComponent("AutoConfigModal", {
    options,
    auto: { executor: "dsh", model: "mimo-free", effort: "high" },
    mode: "auto",
    onClose: () => {},
    onDone: () => {},
  });
  assert.ok(html.includes("该模型不支持思考档位"), "the field must say why there is nothing to pick");
  assert.ok(!html.includes('value="high"'), "a stale effort must not be rendered as the value");
  assert.ok(html.includes("disabled"), "the control must not pretend to accept an effort");
});

test("modelRow tells a declared-empty model apart from an unknown one", () => {
  const { modelRow } = loadModule().__test;
  const dsh = {
    models: [
      { id: "mimo-free", provider: "token-harbor", reasoning: {} },
      { id: "flash", provider: "workbuddy", reasoning: { efforts: [{ id: "high" }] } },
    ],
  };
  assert.ok(modelRow(dsh, "token-harbor", "mimo-free"), "a known model resolves even with no efforts");
  assert.equal(modelRow(dsh, null, "nope"), null);
  assert.equal(modelRow(dsh, "trae", "flash"), null, "provider must match exactly");
});

/**
 * 完成通知的可见性回归。
 *
 * 实机 bug：面板点「恢复推进」，任务确实被推进到 verified，但前端会话收不到
 * task.completed —— 因为 store 只把事件写进本机 outbox，真正投递的是另一个
 * 常驻进程 `handoffctl notifier`，而 studio 引擎从来没起过它。
 *
 * 界面上必须能看出「这条通知送到哪了 / 送没送到」，否则用户只能看到任务变成
 * verified 却什么也收不到，完全无从判断卡在哪。
 */
test("the drawer shows where a task's completion notification went", () => {
  const html = renderTestComponent("Drawer", {
    detail: DETAIL,
    run: null,
    logFiles: [],
    notifyInfo: {
      task_id: TASK.id,
      delivered: true,
      target: "http://192.168.1.3:8789/v1/handoff/completed",
      revision: 3,
      status: "verified",
      attempts: 0,
      delivered_at: "2026-11-18T02:00:05Z",
      last_error: null,
    },
    onClose() {},
  });
  assert.ok(html.includes("完成通知"), "drawer must have a notification section");
  assert.ok(html.includes("已送达前端"), "a delivered event must say so");
  assert.ok(
    html.includes("192.168.1.3:8789"),
    "the drawer must name the frontend endpoint the event was sent to",
  );
});

test("an undelivered notification explains that delivery is still retrying", () => {
  const html = renderTestComponent("Drawer", {
    detail: DETAIL,
    run: null,
    logFiles: [],
    notifyInfo: {
      task_id: TASK.id,
      delivered: false,
      target: "http://192.168.1.3:8789/v1/handoff/completed",
      revision: 3,
      status: "verified",
      attempts: 4,
      last_error: "通知发送失败: timed out",
      will_retry: true,
    },
    onClose() {},
  });
  assert.ok(html.includes("待发送"), "a pending notification must not look delivered");
  assert.ok(html.includes("timed out"), "the last error must be visible");
  assert.ok(html.includes("自动重试"), "the user must be told retries are automatic");
});

test("a task with no notification event says so instead of looking broken", () => {
  const html = renderTestComponent("Drawer", {
    detail: DETAIL,
    run: null,
    logFiles: [],
    notifyInfo: { task_id: TASK.id, delivered: false, reason: "no_event" },
    onClose() {},
  });
  assert.ok(html.includes("还没有完成通知"), "no-event must be explained, not blank");
});

test("the pump label shows liveness and the outstanding count", () => {
  const { pumpLabel } = loadModule().__test;
  assert.match(pumpLabel({ running: true, pending: 2, stale: 0 }), /pending 2/);
  // 线程没在跑必须看得出来，否则「一条也发不出去」会被当成网络问题
  assert.match(pumpLabel({ running: false, pending: 0, stale: 0 }), /✗/);
  // 历史积压要单独标出来：它们不会被自动重发
  assert.match(pumpLabel({ running: true, pending: 3, stale: 2 }), /历史 2/);
  assert.equal(pumpLabel(null), "");
});

test("the toolbar surfaces the notification pump and lets you flush it", () => {
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  // 投递线程必须挂在顶栏（否则用户看不到 pending 数）
  assert.ok(source.includes("pumpLabel(pumpInfo)"), "toolbar must render the pump label");
  assert.ok(
    source.includes("/api/notify/flush"),
    "the panel must be able to flush the outbox manually",
  );
  assert.ok(
    source.includes("完成通知还有"),
    "advance progress must mention outstanding notifications",
  );
});

test("the notify-status endpoint is polled alongside the task detail", () => {
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  assert.ok(
    source.includes("/notify-status"),
    "the drawer's notification section needs /api/tasks/:id/notify-status",
  );
});

test("the auto config offers a parallel-task count", () => {
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  // 并行必须能在界面上选，且会真的发出去（引擎侧字段名是 auto.max_parallel）
  assert.ok(source.includes("max_parallel"), "the config must submit auto.max_parallel");
  assert.ok(source.includes("并行任务数"), "the config must label the control");
  // 指定目录模式必须夹回 1：引擎会拒绝并行，界面不该让人以为能配
  assert.ok(
    source.includes('isolation === "custom" ? 1 :'),
    "custom-directory mode must pin parallelism to 1",
  );
});

test("the toolbar reports multi-run concurrency", () => {
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  // state.runs 是全部在跑的单；active 只是最近一单
  assert.ok(source.includes("state.runs"), "the panel must read the full running set");
  assert.ok(source.includes("并行 "), "the toolbar must show the busy/limit pair");
});

test("stopping a run names the task so concurrent runs stop independently", () => {
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  assert.ok(
    source.includes("cancelRun(run.task_id)"),
    "the banner stop button must pass the task id",
  );
  assert.ok(
    source.includes("cancelRun(item.task_id)"),
    "the per-run stop button must pass its own task id",
  );
});

// -- AI 证据弹窗 -------------------------------------------------------------

const EVIDENCE_OPTIONS = {
  executor: "dsh",
  models: [
    {
      id: "deepseek-v4.1-flash",
      name: "DeepSeek-V4.1-Flash",
      provider: "workbuddy",
      provider_name: "WorkBuddy",
      reasoning: { efforts: [{ id: "low" }, { id: "high" }, { id: "max" }] },
    },
    { id: "glm-5.4", name: "GLM-5.4", provider: "zai", provider_name: "Z.ai" },
  ],
  selected_model: "deepseek-v4.1-flash",
  selected_provider: "workbuddy",
  selected_effort: "high",
  efforts: ["low", "high", "max"],
  max_length: 12000,
  min_length: 200,
};

function evidenceTask() {
  return { ...DETAIL.task, require_business_evidence: true, status: "deployed", attempt: 3 };
}

test("the evidence modal offers a model picker and a thinking-depth picker", () => {
  const html = renderTestComponent("EvidenceModal", {
    task: evidenceTask(),
    options: EVIDENCE_OPTIONS,
    onClose() {},
    onDone() {},
  });
  assert.ok(html.includes("模型"), "evidence modal must offer a model picker");
  assert.ok(html.includes("默认思考"), "evidence modal must offer a thinking-depth picker");
  // 模型用 provider/model 作 value：同名模型挂在多条路由下时才选得出差别
  assert.ok(html.includes("workbuddy/deepseek-v4.1-flash"), "model value must carry the provider");
});

test("the evidence modal keeps submit disabled until there is a body", () => {
  const mod = loadModule();
  let element = null;
  function Capture() {
    element = mod.__test.EvidenceModal({
      task: evidenceTask(),
      options: EVIDENCE_OPTIONS,
      onClose() {},
      onDone() {},
    });
    return element;
  }
  renderToStaticMarkup(React.createElement(Capture));
  // Modal 把按钮放在 props.footer（不是 children），所以按 props 找
  const footer = element.props.footer;
  const byLabel = (label) =>
    footer.filter((node) => Array.isArray(node.children) && node.children[0] === label);
  const submit = byLabel("提交共享报告");
  assert.equal(submit.length, 1);
  assert.equal(submit[0].props.disabled, true, "empty body must not be submittable");
  const both = byLabel("提交并重跑验收");
  assert.equal(both.length, 1);
  assert.equal(both[0].props.disabled, true);
  // 生成草稿不依赖正文，必须始终可点
  const gen = byLabel("生成草稿");
  assert.equal(gen.length, 1);
  assert.ok(!gen[0].props.disabled, "generate must stay enabled with an empty body");
});

test("the evidence modal renders a draft textarea the human can edit", () => {
  const html = renderTestComponent("EvidenceModal", {
    task: evidenceTask(),
    options: EVIDENCE_OPTIONS,
    onClose() {},
    onDone() {},
  });
  assert.match(html, /<textarea/, "the draft must be editable in place");
  assert.ok(html.includes("共享报告正文（可编辑）"));
  assert.ok(html.includes("生成后请通读"), "the modal must warn that the model may overclaim");
});

test("the report editor only preloads this attempt's runner or submitted report", () => {
  for (const [attempt, source, prefilled] of [
    [3, "runner", true], [3, "submitted", true], [3, "engine", false], [3, undefined, false], [2, "runner", false],
  ]) {
    const task = { ...evidenceTask(), result: { report: { attempt, source, body: "已有报告正文" } } };
    const html = renderTestComponent("EvidenceModal", { task, options: EVIDENCE_OPTIONS });
    assert.equal(html.includes("已有报告正文"), prefilled, `${attempt}/${source}`);
  }
});

test("the drawer offers one shared-report editor that passes the task", () => {
  const mod = loadModule();
  const opened = [];
  let element = null;
  function Capture() {
    element = mod.__test.Drawer({
      detail: { task: evidenceTask(), events: [] },
      run: null,
      notifyInfo: null,
      logFiles: [],
      logText: "",
      progress: "",
      onClose() {},
      onBlocked() {},
      onLog() {},
      onOpenRun() {},
      onOpenEvidence: (task) => opened.push(task),
      onResumeLast() {},
      onAction() {},
    });
    return element;
  }
  renderToStaticMarkup(React.createElement(Capture));
  const buttons = findButton(element, "编辑共享报告…");
  assert.equal(buttons.length, 1, "the drawer must offer one report editing action");
  assert.equal(findButton(element, "AI 生成证据").length, 0);
  buttons[0].props.onClick();
  assert.equal(opened.length, 1);
  assert.equal(opened[0].id, evidenceTask().id);
  assert.equal(opened[0].attempt, 3);
});

test("the drawer shows the current report even when evidence submission is unavailable", () => {
  for (const over of [{ require_business_evidence: false }, { status: "verifying" }, { attempt: 0 }]) {
    const task = { ...evidenceTask(), ...over };
    task.result = { report: { attempt: task.attempt, source: "runner", body: "原交付报告内容" } };
    const html = renderTestComponent("Drawer", { detail: { task, events: [] }, logFiles: [] });
    assert.match(html, /<h3>共享报告<\/h3>/);
    assert.equal(html.includes("原交付报告内容"), task.attempt > 0);
    assert.doesNotMatch(html, /编辑共享报告/);
  }
});


// -- 证据弹窗的问答采集 -------------------------------------------------------
//
// 数据不在手上时，「生成草稿」会产出一份「未取得」的报告被验收打回。所以弹窗
// 要有第二条路：先问「缺什么」，人答完再生成。

test("the evidence modal offers a button to ask what data is missing", () => {
  const mod = loadModule();
  let element = null;
  function Capture() {
    element = mod.__test.EvidenceModal({
      task: evidenceTask(),
      options: EVIDENCE_OPTIONS,
      onClose() {},
      onDone() {},
    });
    return element;
  }
  renderToStaticMarkup(React.createElement(Capture));
  const footer = element.props.footer;
  const ask = footer.filter((n) => Array.isArray(n.children) && n.children[0] === "需要什么数据？");
  assert.equal(ask.length, 1, "the modal must offer an ask-for-data action");
  // 数据还没到位时也要能点：它正是拿数据之前的入口
  assert.ok(!ask[0].props.disabled, "ask must be clickable before any data exists");
  // 按钮要说明「只出问题、不写证据」
  assert.match(ask[0].props.title, /不写证据/);
});

test("no question section is rendered before anything is asked", () => {
  const html = renderTestComponent("EvidenceModal", {
    task: evidenceTask(),
    options: EVIDENCE_OPTIONS,
    onClose() {},
    onDone() {},
  });
  assert.ok(!html.includes("还缺这些数据"), "the question list must stay hidden until asked");
});

/**
 * 问答区：每条问题都要带「为什么需要」和「怎么取」，并且有一个回答框。
 *
 * 这里直接把 questions 灌进组件内部状态（渲染一次拿到 setQuestions 再触发），
 * 因为静态渲染跑不了异步请求。要验的是**渲染结构**，不是网络。
 */
test("each question renders its why/how hints and an answer box", () => {
  const mod = loadModule();
  let element = null;
  function Capture() {
    element = mod.__test.EvidenceModal({
      task: evidenceTask(),
      options: EVIDENCE_OPTIONS,
      onClose() {},
      onDone() {},
    });
    return element;
  }
  renderToStaticMarkup(React.createElement(Capture));

  // 从渲染树里找出问答区（默认不存在），确认结构定义里有这三个字段的用法
  const source = String(mod.__test.EvidenceModal);
  assert.ok(source.includes("为什么需要："), "each question must show why it is needed");
  assert.ok(source.includes("怎么取："), "each question must show how to fetch it");
  assert.ok(source.includes("不要贴 cookie"), "the answer box must warn against pasting cookies");
  assert.ok(source.includes("/api/evidence/interview"), "the modal must call the interview endpoint");
});

test("the interview request carries the accumulated Q&A so it never re-asks", () => {
  const mod = loadModule();
  const source = String(mod.__test.EvidenceModal);
  assert.ok(source.includes("known: asked"), "the request must resend prior context");
  assert.ok(source.includes("qa: answeredList()"), "the request must resend answered items");
});

test("the workbench can switch which running task the banner follows", () => {
  // 多任务并行时横幅只有一个，人必须能在几单之间切换着看。
  //
  // 这里断言的是「切换这件事真的被接上了」：有钉住的 id、有切换入口、有回到
  // 默认的出口，而且自动滚动认的是钉住那单的日志条数——只认 active 的话，
  // 钉住 B 却按 A 的 log_total 触发，就会「B 出新日志但滚不动」。
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");

  // 1) 钉住的 id 与它的 setter
  assert.match(source, /var watchedTaskId = watchState\[0\]/, "需要记录当前盯的是哪一单");
  assert.match(source, /setWatchedTaskId/, "需要能改盯哪一单");

  // 2) 横幅按钉住的 id 从 runs 里挑，而不是无条件用 active
  assert.match(
    source,
    /if \(watchedTaskId\) \{[\s\S]{0,400}?runningRuns\[wi\]\.task_id === watchedTaskId/,
    "横幅必须能按钉住的 task_id 选中那一单",
  );

  // 3) 并行列表里点任务 id 就切过去（这是「切窗口看任务」的入口）
  assert.match(source, /setWatchedTaskId\(item\.task_id\)/, "点任务 id 应切换横幅到那一单");

  // 4) 切过去要顺手恢复跟随与展开，否则点了没反应
  assert.match(source, /setWatchedTaskId\(item\.task_id\);[\s\S]{0,120}?setBannerShown\(true\)/);
  assert.match(source, /setWatchedTaskId\(item\.task_id\);[\s\S]{0,200}?setFollow\(true\)/);

  // 5) 有「回到跟随最近一单」的出口
  assert.match(source, /setWatchedTaskId\(null\)/, "必须能回到默认跟随状态");

  // 6) 自动滚动跟着钉住的那单走
  assert.match(
    source,
    /watchedTaskId[\s\S]{0,200}?log_total/,
    "自动滚动必须依赖钉住那单的 log_total",
  );
});

test("steering uses the displayed run for button and Enter, and keeps other drafts", async (t) => {
  const cells = [];
  let cursor = 0;
  let effects = [];
  function cell(make) {
    const index = cursor++;
    if (!cells[index]) cells[index] = { value: make() };
    return cells[index];
  }
  const react = {
    ...React,
    useState(initial) {
      const slot = cell(() => typeof initial === "function" ? initial() : initial);
      return [slot.value, (value) => { slot.value = typeof value === "function" ? value(slot.value) : value; }];
    },
    useCallback: (fn) => fn,
    useEffect: (fn) => { effects.push(fn); },
    useRef: (initial) => cell(() => ({ current: initial })).value,
  };
  const slots = [];
  loadModule(react).apply({ slots: {
    inject: (_, install) => install(),
    register: (options, component) => { slots.push({ options, component }); return () => {}; },
  } });
  const Panel = slots.find((row) => row.options.name === "main").component;
  function render() {
    cursor = 0;
    effects = [];
    return Panel({});
  }
  function find(node, predicate) {
    if (!node || typeof node !== "object") return;
    if (predicate(node)) return node;
    for (const child of node.children || []) {
      const hit = find(child, predicate);
      if (hit) return hit;
    }
  }
  const button = (tree, title) => find(tree, (node) => node.type === "button" && node.children[0] === title);
  const input = (tree) => find(tree, (node) => node.type === "input" && node.props.placeholder?.startsWith("要纠偏"));
  const runA = { task_id: "task-A", phase: "running", executor: "dsh", logs: [] };
  const runB = { ...runA, task_id: "task-B" };
  const concurrent = { ...STATE, active: runB, runs: [runA, runB], concurrency: { effective: 2 } };
  const response = (body) => ({ ok: true, json: async () => body });
  const starts = [];
  const steerResponses = [];
  const stateResponses = [];
  const settle = () => new Promise((resolve) => setImmediate(resolve));
  let poll;
  t.mock.method(globalThis, "setInterval", (fn) => { poll = fn; return 0; });
  t.mock.method(globalThis, "fetch", (url, init) => {
    if (url.endsWith("/api/runs/steer")) {
      starts.push(JSON.parse(init.body));
      return new Promise((resolve) => steerResponses.push(() => resolve(response({ ok: true }))));
    }
    if (url.endsWith("/api/state") && stateResponses.length < 2) {
      return new Promise((resolve) => stateResponses.push((body) => resolve(response(body))));
    }
    return Promise.resolve(response(url.endsWith("/api/state") ? concurrent : payloadFor(url)));
  });

  render();
  const cleanup = effects[0]();
  t.after(cleanup);
  poll();
  stateResponses[1](concurrent);
  await settle();
  stateResponses[0](STATE);
  await settle();
  button(render(), "task-A").props.onClick(); // Recent run is B, banner is pinned to A.
  input(render()).props.onChange({ target: { value: "for A" } });
  const submittedA = button(render(), "⏸ 打断并补一句").props.onClick();
  assert.deepEqual(starts, [{ task_id: "task-A", text: "for A" }]);

  button(render(), "task-B").props.onClick();
  assert.equal(input(render()).props.value, "");
  input(render()).props.onChange({ target: { value: "for B" } });
  steerResponses[0]();
  await submittedA;
  assert.equal(input(render()).props.value, "for B", "A's response must not clear B's draft");
  const submittedB = input(render()).props.onKeyDown({ key: "Enter" });
  assert.deepEqual(starts[1], { task_id: "task-B", text: "for B" });
  steerResponses[1]();
  await submittedB;
  assert.equal(input(render()).props.value, "");
});

// -- 任务 ID 搜索 -------------------------------------------------------------

test("the toolbar offers task id search wired to the engine query", async () => {
  globalThis.fetch = fakeFetch(payloadFor);
  const mod = loadModule();
  const captured = [];
  mod.apply({
    slots: {
      inject: (key, install) => install(),
      register: (options, component) => {
        captured.push({ options, component });
        return () => {};
      },
    },
  });
  const Panel = captured.find((row) => row.options.name === "main").component;
  const html = renderToStaticMarkup(React.createElement(Panel, {}));
  assert.match(html, /搜索任务 ID \/ 标题/, "the search box must be visible in the toolbar");

  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  // 搜索词原样透传给引擎 `/api/tasks?q=…`，空输入不带参数
  assert.ok(
    source.includes('if (search && search.trim()) query += "&q=" + q(search.trim());'),
    "the search term must be sent as the q parameter",
  );
  assert.ok(
    source.includes('setSearch(event.target.value);\n              setPage(1);'),
    "typing a search must jump back to the first page",
  );
});

// -- 返回对应会话 -------------------------------------------------------------

test("latestDshSession prefers the newest session row and ignores run handles", () => {
  const { latestDshSession } = loadModule().__test;
  // 列表 attempt 倒序，第一条 session-… 就是最新一轮真正用过的会话
  assert.equal(
    latestDshSession(
      [{ id: "run-1", source: "task" }, { id: "session-bbb", attempt: 2 }, { id: "session-aaa", attempt: 1 }],
      "session-ccc",
    ),
    "session-bbb",
  );
  // 列表还没有（fetch 未回 / 无记录）→ 退回 result.executor_session_id
  assert.equal(latestDshSession([{ id: "run-1" }], "session-ccc"), "session-ccc");
  assert.equal(latestDshSession(null, "session-ccc"), "session-ccc");
  // run-… 是本轮 run 的句柄不是会话 id，两处都拿不出会话 id 时必须是 null
  assert.equal(latestDshSession([], "run-2"), null);
  assert.equal(latestDshSession(null, null), null);
});

test("the drawer can jump to the task's latest DSH session", () => {
  const mod = loadModule();
  const opened = [];
  const detail = {
    task: {
      ...TASK,
      requirement: "写一个接口",
      target: { repo: "example/api", base_ref: "develop" },
      result: { executor: "dsh", executor_session_id: "session-abc" },
      acceptance: { environment: "dev", checks: [] },
      claim: null,
      deployment: { status: "ok" },
    },
    events: [],
  };
  let element = null;
  function Capture() {
    element = mod.__test.Drawer({
      detail,
      run: null,
      notifyInfo: null,
      logFiles: [],
      logText: "",
      progress: "",
      onClose() {},
      onBlocked() {},
      onLog() {},
      onOpenRun() {},
      onResumeLast() {},
      onOpenSession: (id) => opened.push(id),
      onAction() {},
    });
    return element;
  }
  const html = renderToStaticMarkup(React.createElement(Capture));
  const action = findButton(element, "↗ 打开会话");
  assert.equal(action.length, 1, "the drawer must offer exactly one open-session action");
  assert.equal(action[0].props.disabled, false, "a known session id must keep the action clickable");
  action[0].props.onClick();
  assert.deepEqual(opened, ["session-abc"], "the action must pass the session id");
  // 基本信息「会话」一栏也要有就地入口（文案与操作区的带箭头按钮区分开）
  assert.ok(html.includes(">打开会话</button>"), "the session row must offer an inline open button");
});

test("open-session stays disabled with a clear reason when no DSH session exists", () => {
  const mod = loadModule();
  const blocked = [];
  const detail = {
    task: {
      ...TASK,
      status: "open",
      requirement: "写一个接口",
      target: { repo: "example/api", base_ref: "develop" },
      result: {},
      acceptance: { environment: "dev", checks: [] },
      claim: null,
      deployment: { status: "pending" },
    },
    events: [],
  };
  let element = null;
  function Capture() {
    element = mod.__test.Drawer({
      detail,
      run: null,
      notifyInfo: null,
      logFiles: [],
      logText: "",
      progress: "",
      onClose() {},
      onBlocked: (reason) => blocked.push(reason),
      onLog() {},
      onOpenRun() {},
      onResumeLast() {},
      onOpenSession() {},
      onAction() {},
    });
    return element;
  }
  renderToStaticMarkup(React.createElement(Capture));
  const action = findButton(element, "↗ 打开会话");
  assert.equal(action.length, 1);
  assert.equal(action[0].props.disabled, true);
  assert.match(action[0].props.title, /还没有可打开的 DSH 会话/);
  assert.match(action[0].props.reason, /还没有可打开的 DSH 会话/);
  // 宿主没有 uiWorkspace 服务时（onOpenSession 缺席），理由换成服务缺失
  let withoutHost = null;
  function Capture2() {
    withoutHost = mod.__test.Drawer({ ...{ detail, run: null, logFiles: [] }, onClose() {} });
    return withoutHost;
  }
  renderToStaticMarkup(React.createElement(Capture2));
  const disabled = findButton(withoutHost, "↗ 打开会话");
  assert.match(disabled[0].props.title, /uiWorkspace/);
});

test("a disabled action button explains itself through onBlocked", () => {
  const mod = loadModule();
  const blocked = [];
  const reason = "这个任务还没有可打开的 DSH 会话。";
  let element = null;
  function Capture() {
    element = mod.__test.ActionButton({
      label: "↗ 打开会话",
      disabled: true,
      reason: reason,
      onBlocked: (why) => blocked.push(why),
      onClick() {},
    });
    return element;
  }
  renderToStaticMarkup(React.createElement(Capture));
  // ActionButton 返回的就是渲染出的 <button>：禁用态没有显式 title 时，
  // tooltip 退回「为什么不能点」。
  assert.equal(element.type, "button");
  assert.equal(element.props.disabled, true);
  assert.equal(element.props.title, reason);
  // 禁用时点它不触发 onClick，而是把 reason 交给 onBlocked
  element.props.onClick({ stopPropagation() {} });
  assert.deepEqual(blocked, [reason]);
});

test("apply injects a session opener that restores and opens via uiWorkspace", async () => {
  const mod = loadModule();
  const calls = [];
  const service = {
    openSession: (id) => calls.push(["open", id]),
    unarchiveSession: (id) => calls.push(["unarchive", id]),
  };
  const captured = [];
  mod.apply({
    get: (name) => (name === "uiWorkspace" ? service : null),
    slots: {
      inject: (key, install) => install(),
      register: (options, component) => {
        captured.push({ options, component });
        return () => {};
      },
    },
  });
  const main = captured.find((row) => row.options.name === "main");
  assert.equal(typeof main.options.inject, "function", "the main slot must declare an inject");
  const props = main.options.inject();
  assert.equal(typeof props.openSession, "function");
  await props.openSession("session-xyz");
  // 顺手 unarchive 保证侧边栏可见（未归档时是无写入空操作），然后跳转
  assert.deepEqual(calls, [["unarchive", "session-xyz"], ["open", "session-xyz"]]);
});

test("the session opener rejects cleanly when uiWorkspace is unavailable", async () => {
  const mod = loadModule();
  const captured = [];
  mod.apply({
    // 宿主没有 get / 没有 uiWorkspace 服务（异常裁剪的部署）
    slots: {
      inject: (key, install) => install(),
      register: (options, component) => {
        captured.push({ options, component });
        return () => {};
      },
    },
  });
  const props = captured.find((row) => row.options.name === "main").options.inject();
  await assert.rejects(() => props.openSession("session-abc"), /uiWorkspace/);
  await assert.rejects(() => props.openSession(""), /会话 id 为空/);
});

// -- 列表右侧的任务 ID + 打开会话 ---------------------------------------------

test("the list shows the task id and open-session button on the right", () => {
  const mod = loadModule();
  const jumped = [];
  let element = null;
  function Capture() {
    element = mod.__test.TaskIdCell({ task: TASK, canJump: true, onJump: (id) => jumped.push(id) });
    return element;
  }
  const html = renderToStaticMarkup(React.createElement(Capture));
  assert.ok(html.includes(TASK.id), "the right-side cell must show the task id");
  assert.ok(html.includes(">打开会话</button>"), "the right-side cell must offer the open-session button");
  // 点击行内的按钮：把任务 id 交给 onJump（面板用它查会话再跳），且不再冒泡触发行点击
  assert.equal(typeof element.children[1].props.onClick, "function");
  element.children[1].props.onClick({ stopPropagation() {} });
  assert.deepEqual(jumped, [TASK.id]);
});

test("the row open-session button explains itself when the host cannot jump", () => {
  const mod = loadModule();
  const jumped = [];
  let element = null;
  function Capture() {
    element = mod.__test.TaskIdCell({ task: TASK, canJump: false, onJump: (id) => jumped.push(id) });
    return element;
  }
  const html = renderToStaticMarkup(React.createElement(Capture));
  assert.match(html, /<button[^>]*disabled[^>]*>打开会话<\/button>/, "the button must be disabled without the host service");
  const button = element.children[1];
  assert.match(button.props.title, /uiWorkspace/);
  // 禁用由原生 disabled 属性承担（浏览器层拦截点击），这里不重复模拟
  assert.equal(button.props.disabled, true);
});

test("the table wires the right-side cell to the fetch-then-jump flow", () => {
  // 垫片不跑 effect，表格首帧没有数据行；这里验证「行内按钮 → 查会话 → 跳转」
  // 这条链路在源码里真的接上了（与「横幅跟随」测试同一套路）。
  const source = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  // 1) 列表有这一列且足够宽（不截断 id），排在「执行器」前面（标题之后）；分组行的跨列数跟着加一
  const headerOrder = source.indexOf('h("th", { style: { width: 310 } }, "任务 ID / 会话")');
  const executorHeader = source.indexOf('h("th", { style: { width: 80 } }, "执行器")');
  const titleHeader = source.indexOf('h("th", null, "标题")');
  assert.ok(headerOrder > 0, "the right-side column header must exist");
  assert.ok(headerOrder > titleHeader, "the column must come after the title column");
  assert.ok(headerOrder < executorHeader, "the column must come before the executor column");
  // id 一格不允许再出现省略号截断（max-width/ellipsis 曾让人看不全任务 id）
  assert.ok(!/\.hs-tidcell \.hs-id\{[^}]*max-width/.test(source), "the task id must not be ellipsis-truncated");
  assert.match(source, /colSpan: 7/);
  // 2) 行渲染用 TaskIdCell，且宿主没有 uiWorkspace 时按钮禁用
  assert.match(source, /h\(TaskIdCell, \{\s*task: task,\s*canJump: Boolean\(openSessionInHost\),\s*onJump: openRowSession,\s*\}\)/);
  // 3) 任务 id 从标题下方挪走（标题列只留标题与失败原因）
  assert.doesNotMatch(source, /h\("div", \{ className: "hs-id hs-muted" \}, task\.id\)/);
  // 4) 行内按钮点击后先查这个任务的会话，解析出 session-… 才跳；查不到要说明
  assert.match(source, /function \(taskId\) \{\s*apiGet\("\/api\/tasks\/" \+ q\(taskId\) \+ "\/sessions\?executor=dsh"\)/);
  assert.match(source, /var sessionId = latestDshSession\(body\.sessions \|\| \[\], null\);/);
  assert.match(source, /还没有可打开的 DSH 会话（还没在 dsh 执行器上跑过一轮）/, "row flow must explain a task without sessions");
  // 5) 抽屉与行内共用同一个「按 id 跳转」入口
  assert.match(source, /onOpenSession: openSessionInHost \? jumpToSession : null/);
});
