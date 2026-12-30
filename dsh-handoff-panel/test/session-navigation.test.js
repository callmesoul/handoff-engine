import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { createContext, runInContext } from 'node:vm'

const hostOrigin = 'http://127.0.0.1:61150'
const desktopOrigin = 'dsh-app://app'
const frameOrigin = 'http://127.0.0.1:8790'
const client = readFileSync(new URL('../lib/client.js', import.meta.url), 'utf8')
const html = readFileSync(new URL('../../src/handoff/panel/web/frontend.html', import.meta.url), 'utf8')
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1]

function host(openSession, child, origin = hostOrigin) {
  const listeners = new Map()
  const slots = new Map()
  const window = {
    location: { origin },
    addEventListener: (name, listener) => listeners.set(name, listener),
    removeEventListener: (name) => listeners.delete(name),
  }
  const react = {
    createElement: (tag, props, ...children) => ({tag, props, children}),
    useCallback: (fn) => fn,
    useEffect: (fn, deps) => { if (deps.length !== 1) fn() },
    useRef: () => ({current: {contentWindow: child}}),
    useState: (value) => [value ?? {url: frameOrigin, reachable: true}, () => {}],
  }
  window.__ModuleLoader__ = { load: ({factory}) => {
    factory(() => react).apply({
      slots: { inject: (_, fn) => fn(), register: ({name}, component) => slots.set(name, component) },
      uiWorkspace: { openSession },
    })
  } }
  runInContext(client, createContext({window, URL, document: {querySelector: () => true}}))
  const panel = slots.get('main')()
  const iframe = panel.tag(panel.props).children[1].children[0]
  assert.equal(new URL(iframe.props.src).searchParams.get('dsh_parent_origin'), origin)
  return (data, messageOrigin = frameOrigin, source = child) => listeners.get('message')({data, origin: messageOrigin, source})
}

function frontend({ embedded = true, parentOrigin = hostOrigin, registration = {executor: 'dsh', thread_id: 'session-exact'}, now = Date.now } = {}) {
  const elements = new Map()
  const timers = new Map()
  const listeners = new Map()
  function getElementById(id) {
    if (!elements.has(id)) elements.set(id, {
      value: '', open: false, style: {}, addEventListener() {}, contains: () => false,
      querySelectorAll: () => [], showModal() { this.open = true },
    })
    return elements.get(id)
  }
  const posted = []
  const window = {
    location: { search: `?dsh_parent_origin=${encodeURIComponent(parentOrigin)}` },
    addEventListener: (name, listener) => listeners.set(name, listener),
  }
  window.parent = embedded ? {postMessage: (data, origin) => posted.push({data, origin})} : window
  let timerId = 0
  const fetched = []
  class PanelDate extends Date { static now() { return now() } }
  const context = createContext({ window, URL, URLSearchParams, TextEncoder, Date: PanelDate,
    document: { getElementById, addEventListener() {} },
    fetch: async (path) => {
      fetched.push(path)
      return {ok: true, json: async () => ({frontend: registration})}
    },
    setInterval() {},
    setTimeout: (fn) => { timers.set(++timerId, fn); return timerId },
    clearTimeout: (id) => timers.delete(id),
  })
  runInContext(script, context)
  return { getElementById, posted, fetched, timers, window,
    drawerHTML() { return ['drawer-detail', 'drawer-detail-rest'].map(id => getElementById(id).innerHTML || '').join('') },
    render(rows) { context.testRows = rows; runInContext('tasks = testRows; renderTasks()', context) },
    renderDetail(task, events = [], frontendAcceptedAt = null) {
      context.testSelection = {id: task.id, task, events, frontendAcceptedAt}
      runInContext('selectedTask = testSelection; renderDrawer()', context)
    },
    async filter(status) {
      getElementById('status-filter').value = status
      await context.refreshTasks(true)
    },
    async click(taskId) {
      let stopped = false
      await context.returnToSession({ currentTarget: {dataset: {returnSession: taskId}}, stopPropagation() { stopped = true } })
      assert.equal(stopped, true)
    },
    receive: (data, origin = parentOrigin, source = window.parent) => listeners.get('message')({data, origin, source}),
  }
}

test('only linked DSH rows show the button, and the exact session opens via the trusted frame', async () => {
  const page = frontend()
  const navigated = []
  const child = {postMessage: (data, origin) => { assert.equal(origin, frameOrigin); page.receive(data) }}
  const receive = host((id) => navigated.push(id), child)
  assert.doesNotMatch(html, /新建后端任务|id="new-button"|id="new-task-overlay"/)
  page.render([
    {id: 'ho-1', title: '<task>', frontend_executor: 'dsh'},
    {id: 'ho-2', executor: 'dsh'},
    {id: 'ho-3', frontend_executor: 'codex'},
  ])
  const rows = page.getElementById('task-rows').innerHTML
  assert.deepEqual([...rows.matchAll(/data-return-session="([^"]+)"/g)].map((match) => match[1]), ['ho-1'])
  assert.match(html, /<th scope="col" class="task-actions">操作<\/th>/)
  assert.match(rows, /<td class="task-actions"><button[^>]*data-return-session="ho-1"[^>]*aria-label="返回会话：&lt;task&gt;">返回会话<\/button>/)
  assert.equal(rows.match(/<td class="task-actions"><span class="muted">—<\/span><\/td>/g).length, 1)
  assert.deepEqual([...rows.matchAll(/data-edit-session="([^"]+)"/g)].map(match => match[1]), ['ho-1', 'ho-3'])
  page.render([])
  assert.match(page.getElementById('task-rows').innerHTML, /colspan="10"/)

  await page.click('ho-1')
  assert.ok(page.fetched.includes('/api/tasks/ho-1'))
  const [{data, origin}] = page.posted
  assert.equal(origin, hostOrigin)
  receive(data, 'http://localhost:8790')
  receive(data, frameOrigin, {})
  receive({...data, sessionId: {parent: 'invalid'}})
  assert.deepEqual(navigated, [])
  receive(data)
  assert.deepEqual(navigated, ['session-exact'])
  assert.equal(page.timers.size, 0)
  assert.equal(page.getElementById('session-dialog').open, false)
})

test('unopenable session falls back to the exact selectable ID; unrelated replies are ignored', async () => {
  const page = frontend()
  const receive = host(() => { throw new Error('unknown session') }, {
    postMessage: (data) => page.receive(data),
  })
  await page.click('ho-1')
  const {data} = page.posted[0]
  const reply = {type: 'handoff-panel:open-session-result', result: 'not-found', requestId: data.requestId}
  page.receive(reply, 'https://example.com')
  page.receive(reply, hostOrigin, {})
  page.receive({...reply, requestId: data.requestId + 1})
  assert.equal(page.getElementById('session-dialog').open, false)
  receive(data)
  assert.equal(page.getElementById('session-dialog').open, true)
  assert.equal(page.getElementById('session-id').value, 'session-exact')
  assert.match(page.getElementById('session-message').textContent, /无法打开此会话/)
})

test('standalone and unresponsive hosts offer the ID without changing sessions', async () => {
  const standalone = frontend({embedded: false})
  await standalone.click('ho-1')
  assert.deepEqual(standalone.posted, [])
  assert.equal(standalone.getElementById('session-dialog').open, true)
  const embedded = frontend()
  await embedded.click('ho-1')
  const [timeout] = embedded.timers.values()
  timeout()
  for (const page of [standalone, embedded]) {
    assert.equal(page.getElementById('session-id').value, 'session-exact')
    assert.match(page.getElementById('session-message').textContent, /请在支持会话跳转的 DSH/)
  }
})

test('the registered Desktop origin can return to the exact session', async () => {
  const page = frontend({parentOrigin: desktopOrigin})
  const navigated = []
  const child = {postMessage: (data, origin) => {
    assert.equal(origin, frameOrigin)
    page.receive(data, desktopOrigin)
  }}
  const receive = host((id) => navigated.push(id), child, desktopOrigin)
  await page.click('ho-1')
  const [{data, origin}] = page.posted
  assert.equal(origin, desktopOrigin)
  page.receive({type: 'handoff-panel:open-session-result', requestId: data.requestId, result: 'opened'}, 'dsh-app://shell')
  assert.equal(page.timers.size, 1)
  receive(data)
  assert.deepEqual(navigated, ['session-exact'])
  assert.equal(page.timers.size, 0)
  assert.equal(page.getElementById('session-dialog').open, false)
})

test('remote and other Desktop origins cannot receive the local session ID', async () => {
  for (const origin of ['https://example.com', 'dsh-app://shell', 'dsh-app://app.evil', 'dsh-app://app/']) {
    const page = frontend({parentOrigin: origin})
    await page.click('ho-1')
    assert.deepEqual(page.posted, [])
    assert.equal(page.getElementById('session-dialog').open, true)
  }
})

test('a removed or changed registration never sends a navigation request', async () => {
  for (const registration of [null, {executor: 'codex', thread_id: 'unrelated'}]) {
    const page = frontend({registration})
    await page.click('ho-1')
    assert.deepEqual(page.posted, [])
    assert.match(page.getElementById('toast').textContent, /没有关联的 DSH 会话/)
  }
})


test('frontend status options show Chinese labels but filter by the original schema values', async () => {
  const page = frontend()
  const taskSchema = JSON.parse(readFileSync(new URL('../../src/handoff/schemas/task.schema.json', import.meta.url), 'utf8'))
  const options = [...page.getElementById('status-filter').innerHTML.matchAll(/<option value="([^"]*)">([^<]+)<\/option>/g)]
  assert.deepEqual(options.slice(1).map((match) => match[1]), taskSchema.$defs.status.enum)
  assert.deepEqual(options.map((match) => match[2]), [
    '全部状态', '待认领', '已认领', '进行中', '已交付', '待合并', '已合并', '已部署',
    '验收中', '后端验收通过', '前端验收通过', '失败', '已取消',
  ])
  await page.filter('awaiting_merge')
  assert.equal(new URL(page.fetched.at(-1), frameOrigin).searchParams.get('status'), 'awaiting_merge')
})

test('frontend list, detail and events localize statuses without hiding pending evidence', () => {
  const page = frontend()
  page.render([
    {id: 'ho-1', status: 'verified', deployment: 'deployed'},
    {id: 'ho-2', status: 'frontend_accepted', deployment: 'pending'},
    {id: 'ho-3', status: 'deployed', deployment: 'deployed', verification_outcome: 'awaiting_business_evidence'},
    {id: 'ho-4', status: 'failed', deployment: 'timeout'},
  ])
  const rows = page.getElementById('task-rows').innerHTML
  assert.match(rows, /class="chip st-verified">后端验收通过</)
  assert.match(rows, /class="chip st-frontend_accepted">前端验收通过</)
  assert.match(rows, /class="chip st-awaiting_business_evidence" title="任务状态：已部署">自动检查通过，待补证据</)
  assert.match(rows, /<td>已部署<\/td>/)
  assert.match(rows, /<td>待部署<\/td>/)
  assert.match(rows, /<td>部署超时<\/td>/)

  page.renderDetail({id: 'ho-1', status: 'verified', deployment: {status: 'deployed'}}, [
    {type: 'task.status_changed', to_status: 'in_progress', occurred_at: '2026-12-14T00:00:00Z'},
    {type: 'verification.completed', status: 'verified'},
  ])
  const status = page.getElementById('drawer-status')
  assert.equal(status.textContent, '后端验收通过')
  const drawer = page.drawerHTML()
  assert.match(drawer, /部署状态<\/span><span>已部署</)
  assert.match(drawer, /class="chip st-in_progress">进行中</)
  assert.match(drawer, /2026-12-14T00:00:00Z/)
  assert.match(drawer, /class="chip st-verified">后端验收通过</)
  assert.match(drawer, /id="accept-button">确认前端验收通过</)

  page.renderDetail({id: 'ho-2', status: 'failed', deployment: {status: 'failed'}})
  assert.match(page.drawerHTML(), /部署状态<\/span><span>部署失败</)
  page.renderDetail({id: 'ho-3', status: 'deployed', result: {verification_outcome: 'awaiting_business_evidence'}})
  assert.equal(status.textContent, '自动检查通过，待补证据')
  assert.equal(status.title, '任务状态：已部署')
})


test('task duration keeps counting until frontend acceptance and then uses the recorded end time', () => {
  const started = '2026-12-14T08:00:00Z'
  const accepted = '2026-12-15T09:01:01Z'
  let now = Date.parse('2026-12-16T08:12:34Z')
  const page = frontend({now: () => now})
  const tasks = [
    {id: 'accepted', status: 'frontend_accepted', created_at: started, frontend_accepted_at: accepted, updated_at: '2026-12-16T08:10:00Z'},
    {id: 'verified', status: 'verified', created_at: started, updated_at: accepted, frontend_accepted_at: accepted},
    {id: 'missing', status: 'frontend_accepted', created_at: started, updated_at: accepted},
    {id: 'skewed', status: 'frontend_accepted', created_at: started, frontend_accepted_at: '2026-12-13T08:00:00Z'},
    {id: 'cancelled', status: 'cancelled', created_at: started},
  ]
  const durations = () => {
    page.render(tasks)
    return [...page.getElementById('task-rows').innerHTML.matchAll(/class="task-duration">([^<]*)</g)].map(match => match[1])
  }
  assert.deepEqual(durations(), ['1天 1小时 1分 1秒', '已等待 2天 12分 34秒', '—', '—', '已取消'])
  now += 5000
  assert.deepEqual(durations(), ['1天 1小时 1分 1秒', '已等待 2天 12分 39秒', '—', '—', '已取消'])

  page.renderDetail(tasks[1], [], accepted)
  assert.match(page.drawerHTML(), /前端验收通过<\/span><span>未通过/)
  assert.match(page.drawerHTML(), /当前用时<\/span><strong>已等待 2天 12分 39秒/)
  page.renderDetail(tasks[2])
  assert.match(page.drawerHTML(), /总用时<\/span><strong>—/)
})

test('task detail retains early status transitions and shows elapsed time from creation', () => {
  const started = '2026-12-14T08:00:00Z'
  const accepted = '2026-12-14T08:05:03Z'
  const page = frontend()
  page.renderDetail({id: 'accepted', status: 'frontend_accepted', created_at: started}, [
    {type: 'task.created', to_status: 'open', occurred_at: started},
    {type: 'task.claimed', to_status: 'claimed', occurred_at: '2026-12-14T08:00:15Z', summary: '<claimed>'},
    {type: 'older-observation'},
    ...Array.from({length: 50}, () => ({type: 'heartbeat'})),
    {type: 'frontend.accepted', to_status: 'frontend_accepted', occurred_at: accepted},
  ], accepted)
  const drawer = page.drawerHTML()
  assert.match(drawer, /发起时间<\/span><span><time datetime="2026-12-14T08:00:00Z"/)
  assert.match(drawer, /前端验收通过<\/span><span><time datetime="2026-12-14T08:05:03Z"/)
  assert.match(drawer, /总用时<\/span><strong>5分 3秒/)
  assert.match(drawer, /发起后 15秒 · &lt;claimed&gt;/)
  assert.match(drawer, /发起后 5分 3秒/)
  assert.doesNotMatch(drawer, /older-observation/)
})
