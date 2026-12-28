import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { createContext, runInContext } from "node:vm";

const html = readFileSync(new URL("../../src/handoff/panel/web/frontend.html", import.meta.url), "utf8");
const script = html.split("<script>")[1].split("</script>")[0];
const boot = script.lastIndexOf("\nrefreshState();");
assert.ok(boot > 0);

// Exercise the real handlers without starting unrelated task-list and health polling.
function loadConversation(fetch, task = { status: "frontend_accepted" }) {
  const byId = new Map();
  const window = { addEventListener() {} };
  window.parent = window;
  function element(tag, id = "") {
    const listeners = new Map();
    return {
      tag, id, textContent: "", value: "", children: [], options: [{}, {}], dataset: {}, attributes: {},
      addEventListener(event, callback) { listeners.set(event, callback); },
      fire(event) { return listeners.get(event)({ target: this, preventDefault() {} }); },
      setAttribute(name, value) { this.attributes[name] = value; },
      focus() {},
      classList: { toggle() {} },
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children = children; },
      set innerHTML(_) {
        if (id !== "status-filter") throw new Error("Conversation must not inject HTML");
      },
    };
  }
  const get = (id) => {
    if (!byId.has(id)) byId.set(id, element("", id));
    return byId.get(id);
  };
  const context = createContext({
    window, URL, TextEncoder, crypto: webcrypto, fetch,
    document: { getElementById: get, createElement: element, addEventListener() {} },
  });
  const run = (code) => runInContext(code, context);
  run(script.slice(0, boot));
  run(`selectedTask = { id: "task/a", task: ${JSON.stringify(task)} };`);
  return {
    node: get,
    refresh: () => run('refreshTaskConversation("task/a")'),
    selectTaskState: (state) => run(`Object.assign(selectedTask.task, ${JSON.stringify(state)}); paintTaskConversation("task/a");`),
    send: () => get("conversation-form").fire("submit"),
    edit(id, value) {
      get(id).value = value;
      get(id).fire(id === "conversation-kind" ? "change" : "input");
    },
  };
}

const response = (body, status = 200) => ({ ok: status < 400, status, json: async () => body });
const settle = () => new Promise((resolve) => setImmediate(resolve));
const flatten = (node) => [node, ...node.children.flatMap(flatten)];

test("frontend distinguishes sending and queued, and an unchanged retry reuses the request ID", async () => {
  const messages = [];
  const posts = [];
  let finishFirst;
  const panel = loadConversation((url, options) => {
    assert.equal(url, "/api/tasks/task%2Fa/conversation");
    if (!options) return response({ messages: [...messages] });
    const request = JSON.parse(options.body);
    posts.push(request);
    if (posts.length === 1) return new Promise((resolve) => { finishFirst = resolve; });
    const message = { ...request, id: `message-${posts.length}`, status: "queued" };
    messages.push(message);
    return response({ message });
  });
  await panel.refresh();
  assert.equal(panel.node("conversation-kind-row").hidden, true);
  const text = "  只读提问\n<script> ";
  panel.edit("conversation-text", text);
  const send = panel.send();
  assert.equal(panel.node("conversation-send").disabled, true);
  assert.match(panel.node("conversation-feedback").textContent, /正在发送/);
  await panel.send();
  assert.equal(posts.length, 1, "repeat click cannot submit while a POST is pending");
  finishFirst(response({ error: "连接失败" }, 503));
  await send;
  await settle();
  assert.equal(panel.node("conversation-text").value, text);
  assert.match(panel.node("conversation-feedback").textContent, /发送未确认/);
  await panel.send();
  await settle();
  assert.deepEqual(posts[0], posts[1]);
  assert.equal(posts[1].kind, "question");
  assert.equal(posts[1].text, text);
  assert.match(panel.node("conversation-feedback").textContent, /已提交并排队/);
  assert.equal(panel.node("conversation-text").value, "");
  assert.ok(flatten(panel.node("conversation-list")).some((node) => node.textContent === text));

  panel.edit("conversation-text", text);
  await panel.send();
  await settle();
  assert.notEqual(posts[1].request_id, posts[2].request_id, "a new message after confirmation needs a new ID");
});

test("frontend reconciles lost POST responses and only offers explicitly advertised code changes", async () => {
  let canChange = true;
  const messages = [];
  const panel = loadConversation((url, options) => {
    if (!options) return response({ messages: [...messages], ...(canChange ? { capabilities: { change: true } } : {}) });
    const request = JSON.parse(options.body);
    assert.equal(request.kind, "change");
    messages.push({ ...request, id: "server-id", status: "replied", reply: "<img>\n第二行" });
    throw new Error("lost response after commit");
  });
  await panel.refresh();
  assert.equal(panel.node("conversation-kind-row").hidden, false);
  panel.edit("conversation-kind", "change");
  panel.edit("conversation-text", "请修改");
  canChange = false;
  await panel.refresh();
  assert.equal(panel.node("conversation-kind").value, "change", "do not silently turn a change into a question");
  assert.equal(panel.node("conversation-send").disabled, true);
  canChange = true;
  await panel.refresh();
  assert.equal(panel.node("conversation-send").disabled, false);
  await panel.send();
  await settle();
  assert.equal(panel.node("conversation-text").value, "");
  assert.match(panel.node("conversation-feedback").textContent, /已提交/);
  assert.ok(flatten(panel.node("conversation-list")).some((node) => node.textContent === "<img>\n第二行"));
  assert.ok(flatten(panel.node("conversation-list")).every((node) => node.tag !== "img"));
  assert.equal(messages.length, 1);

  panel.edit("conversation-text", "中".repeat(5462));
  assert.equal(panel.node("conversation-send").disabled, true);
  assert.match(panel.node("conversation-feedback").textContent, /超过 16 KB/);
  panel.edit("conversation-text", "中".repeat(5461));
  assert.equal(panel.node("conversation-send").disabled, false);
});


test("frontend: an older read cannot clear a newer POST receipt", async () => {
  let reads = 0;
  let finishStaleRead;
  const panel = loadConversation((url, options) => {
    if (options) return response({ message: { ...JSON.parse(options.body), id: "accepted", status: "queued" } });
    if (++reads === 1) return response({ messages: [] });
    return new Promise((resolve) => { finishStaleRead = resolve; });
  });
  await panel.refresh();
  panel.edit("conversation-text", "保留新留言");
  const older = panel.refresh();
  await panel.send();
  finishStaleRead(response({ messages: [] }));
  await older;
  assert.equal(reads, 2, "do not start concurrent GETs for the same task");
  assert.ok(flatten(panel.node("conversation-list")).some((node) => node.textContent === "保留新留言"));
});


test("frontend posts native answers once and sends free text with native single-select semantics", async () => {
  const created = "2026-12-28T01:00:00Z";
  const record = {
    id: "question-record", task_id: "task/a", status: "waiting", attempt: 2, created_at: created,
    questions: [
      { id: "scope", question: "处理哪些数据？", header: "范围", detail: "只处理已确认的订单", multiSelect: false,
        options: [{ label: "是", description: "最近三天" }, { label: "否" }] },
      { id: "kind", question: "要执行哪些动作？", multiSelect: true, options: [{ label: "汇总" }, { label: "导出" }] },
    ],
  };
  let saved = record;
  let finishPost;
  let finishStaleRead;
  let holdRead = false;
  const posts = [];
  const panel = loadConversation((url, options) => {
    if (options) {
      assert.equal(url, "/api/tasks/task%2Fa/agent-questions/question-record/answer");
      const request = JSON.parse(options.body);
      posts.push(request);
      return new Promise((resolve) => { finishPost = resolve; });
    }
    if (holdRead) return new Promise((resolve) => { finishStaleRead = resolve; });
    return response({ messages: [], agent_questions: [saved] });
  }, { status: "in_progress", attempt: 2 });
  await panel.refresh();
  const nodes = () => flatten(panel.node("agent-question-list"));
  assert.ok(nodes().some((node) => node.textContent === "需要人工回答"));
  assert.ok(nodes().some((node) => node.textContent === "只处理已确认的订单"));
  const options = nodes().filter((node) => node.tag === "input");
  const yes = options.find((node) => node.value === "是");
  const both = options.find((node) => node.value === "汇总");
  assert.equal(yes.type, "radio");
  assert.equal(both.type, "checkbox");
  const custom = nodes().filter((node) => node.tag === "textarea")[0];
  const second = nodes().filter((node) => node.tag === "textarea")[1];
  yes.checked = true;
  yes.fire("change");
  custom.value = "只处理近三天";
  custom.fire("input");
  both.checked = true;
  both.fire("change");
  second.value = "脱敏后";
  second.fire("input");
  const form = nodes().find((node) => node.tag === "form");
  const pending = form.fire("submit");
  assert.equal(posts.length, 1);
  assert.equal(posts[0].request_id.length > 0, true);
  assert.deepEqual(posts[0].answers, [
    { id: "scope", selected: [], custom: "只处理近三天" },
    { id: "kind", selected: ["汇总"], custom: "脱敏后" },
  ]);
  await form.fire("submit"); // repeat while sending is a no-op
  assert.equal(posts.length, 1);
  holdRead = true;
  const staleRead = panel.refresh();
  saved = { ...record, status: "answered", answered_by: "human", answers: posts[0].answers, answered_at: created };
  finishPost(response({ question: saved }));
  await pending;
  holdRead = false;
  finishStaleRead(response({ messages: [], agent_questions: [record] }));
  await staleRead;
  assert.ok(nodes().some((node) => node.textContent === "已提交回答 · 等待后端接收"));
  assert.ok(nodes().some((node) => node.textContent === "回答来源：人工"));
  assert.ok(nodes().some((node) => node.textContent.includes("只处理近三天")));
  assert.ok(!nodes().some((node) => node.textContent.includes("后端已接收")));
  assert.equal(nodes().filter((node) => node.tag === "form").length, 0);

  saved = { ...saved, status: "delivered", delivered_at: created };
  await panel.refresh();
  assert.ok(nodes().some((node) => node.textContent === "后端已接收"));
  assert.ok(nodes().some((node) => node.textContent === "回答来源：人工"));
});

const waitingQuestion = {
  id: "agent-question", task_id: "task/a", status: "waiting", response_mode: "agent", attempt: 2,
  questions: [{ id: "scope", question: "处理哪些数据？", options: [] }],
};

test("frontend offers manual takeover without reserving the answer; an agent race refreshes the winner", async () => {
  const posts = [];
  let saved = waitingQuestion;
  const panel = loadConversation((_url, options) => {
    if (!options) return response({ messages: [], agent_questions: [saved] });
    posts.push(JSON.parse(options.body));
    saved = { ...waitingQuestion, status: "answered", answered_by: "agent",
      answers: [{ id: "scope", selected: [], custom: "已确认的订单" }] };
    return response({ error: "问题已经回答，请刷新任务对话" }, 409);
  }, { status: "in_progress", attempt: 2 });
  await panel.refresh();
  const nodes = () => flatten(panel.node("agent-question-list"));
  assert.ok(nodes().some((node) => node.textContent === "前端 Agent 处理中"));
  assert.ok(!nodes().some((node) => node.tag === "form" || node.tag === "input" || node.tag === "textarea"));
  const takeover = nodes().find((node) => node.tag === "button" && node.textContent === "手动接管");
  assert.ok(takeover);
  takeover.fire("click");
  assert.equal(posts.length, 0, "opening a form must not submit or reserve the answer");
  const text = nodes().find((node) => node.tag === "textarea");
  text.value = "最近三天";
  text.fire("input");
  const form = nodes().find((node) => node.tag === "form");
  await form.fire("submit");
  await settle();
  assert.deepEqual(posts[0].answers, [{ id: "scope", selected: [], custom: "最近三天" }]);
  assert.ok(nodes().some((node) => node.textContent === "已提交回答 · 等待后端接收"));
  assert.ok(nodes().some((node) => node.textContent === "回答来源：前端 Agent"));
  assert.ok(nodes().some((node) => node.textContent === "已确认的订单"));
  assert.ok(!nodes().some((node) => node.tag === "form" || node.textContent === "手动接管"));
  await form.fire("submit");
  assert.equal(posts.length, 1, "a detached form cannot submit after an agent response");
});

test("frontend exposes human fallback after refresh and never lets prior or inactive attempts be answered", async () => {
  const old = { ...waitingQuestion, id: "prior", attempt: 1 };
  let saved = waitingQuestion;
  let posts = 0;
  const panel = loadConversation((_url, options) => {
    if (options) posts += 1;
    return response({ messages: [], agent_questions: [old, saved] });
  }, { status: "in_progress", attempt: 2 });
  const card = (id) => flatten(panel.node("agent-question-list").children.find((node) => node.dataset.questionId === id));
  await panel.refresh();
  assert.ok(card("prior").some((node) => node.textContent === "已失效"));
  assert.ok(!card("prior").some((node) => node.tag === "form" || node.tag === "button"));
  assert.ok(card(saved.id).some((node) => node.textContent === "手动接管"));
  for (const mode of ["human", "unknown_mode"]) {
    saved = { ...waitingQuestion, response_mode: mode };
    await panel.refresh();
    assert.ok(card(saved.id).some((node) => node.textContent === "需要人工回答"));
    assert.ok(card(saved.id).some((node) => node.tag === "form"));
  }
  const textarea = card(saved.id).find((node) => node.tag === "textarea");
  textarea.value = "草稿";
  textarea.fire("input");
  const form = card(saved.id).find((node) => node.tag === "form");
  panel.selectTaskState({ status: "claimed" });
  assert.ok(card(saved.id).some((node) => node.textContent === "已失效"));
  assert.ok(!card(saved.id).some((node) => node.tag === "form" || node.tag === "button"));
  await form.fire("submit");
  panel.selectTaskState({ status: "in_progress", attempt: 3 });
  assert.ok(!card(saved.id).some((node) => node.tag === "form" || node.tag === "button"));
  await form.fire("submit");
  assert.equal(posts, 0, "task detail alone invalidates forms even with unchanged question records");
});

test("frontend retains a legacy undelivered answer without claiming the backend received it", async () => {
  const panel = loadConversation(() => response({
    messages: [],
    agent_questions: [{
      id: "expired-question", task_id: "task/a", status: "expired", created_at: "2026-12-28T01:00:00Z",
      questions: [{ id: "scope", question: "还可以继续吗？", multiSelect: false, options: [{ label: "可以" }] }],
      answers: [{ id: "scope", selected: [], custom: "只处理最近三天" }],
    }],
  }));
  await panel.refresh();
  const nodes = flatten(panel.node("agent-question-list"));
  assert.ok(nodes.some((node) => node.textContent === "已失效 · 未确认回答送达后端"));
  assert.ok(nodes.some((node) => node.textContent === "回答来源：人工"));
  assert.ok(nodes.some((node) => node.textContent === "只处理最近三天"));
  assert.equal(nodes.filter((node) => node.tag === "form").length, 0);
});


test("frontend labels pending approval and displays only safe independent PR links", async () => {
  const messages = [
    { id: "pending", kind: "change", status: "queued", text: "等待批准" },
    { id: "linked", kind: "change", status: "replied", text: "变更", delivery: { task_id: "child <img>", pr_url: "https://example.test/pull/42" } },
    { id: "id-only", kind: "change", status: "failed", text: "失败", delivery: { task_id: "child without PR", pr_url: "javascript:alert(1)" } },
    { id: "relative", kind: "change", status: "failed", text: "失败", delivery: { pr_url: "//example.test/pull/1" } },
    { id: "credentials", kind: "change", status: "failed", text: "失败", delivery: { pr_url: "https://user:password@example.test/pull/1" } },
  ];
  const panel = loadConversation(() => response({ messages, capabilities: { change: true } }));
  await panel.refresh();
  panel.edit("conversation-kind", "change");
  assert.match(panel.node("conversation-hint").textContent, /需要后端手动批准/);
  const nodes = flatten(panel.node("conversation-list"));
  assert.ok(nodes.some((node) => node.textContent === "已排队 · 待后端批准"));
  assert.ok(nodes.some((node) => node.textContent === "交付任务：child <img>"));
  assert.ok(nodes.some((node) => node.textContent === "交付任务：child without PR"));
  const links = nodes.filter((node) => node.tag === "a");
  assert.deepEqual(links.map(({ href, target, rel }) => [href, target, rel]), [
    ["https://example.test/pull/42", "_blank", "noopener noreferrer"],
  ]);
});
