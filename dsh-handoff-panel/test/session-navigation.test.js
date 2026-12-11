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

function frontend({ embedded = true, parentOrigin = hostOrigin, registration = {executor: 'dsh', thread_id: 'session-exact'} } = {}) {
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
  const context = createContext({ window, URL, URLSearchParams,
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
    render(rows) { context.testRows = rows; runInContext('tasks = testRows; renderTasks()', context) },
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
  page.render([
    {id: 'ho-1', title: '<task>', frontend_executor: 'dsh'},
    {id: 'ho-2', executor: 'dsh'},
    {id: 'ho-3', frontend_executor: 'codex'},
  ])
  const rows = page.getElementById('task-rows').innerHTML
  assert.deepEqual([...rows.matchAll(/data-return-session="([^"]+)"/g)].map((match) => match[1]), ['ho-1'])
  assert.match(html, /<th scope="col" class="task-actions">操作<\/th>/)
  assert.match(rows, /<td class="task-actions"><button[^>]*data-return-session="ho-1"[^>]*aria-label="返回会话：&lt;task&gt;">返回会话<\/button><\/td>/)
  assert.equal(rows.match(/<td class="task-actions"><span class="muted">—<\/span><\/td>/g).length, 2)
  page.render([])
  assert.match(page.getElementById('task-rows').innerHTML, /colspan="9"/)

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
