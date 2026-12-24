import assert from 'node:assert/strict'
import test from 'node:test'
import { channel } from 'node:diagnostics_channel'
import * as plugin from '../lib/index.js'
import { decode, recover, workerEnv } from '../lib/worker.js'
import { harness } from './host.mjs'

const url = 'https://example.org/article?part=2'
const body = { content: '补回的正文', reader: 'static-v1', truncated: false }
const failure = (code, message = 'failure') => ({
  isError: true, content: [], error: { message, info: { name: 'WebError', code } },
})
const page = (statusCode, content) => ({
  isError: false, content: [],
  value: { url, statusCode, body: { kind: 'text', content }, truncated: false },
})
const execution = () => ({
  name: 'web_fetch', arguments: { url }, signal: new AbortController().signal,
  definition: { host: 'independent', timeoutMs: 30_000 },
})

test('a native tool guard can deny the whole call before either reader starts', async t => {
  const { ctx, fetchPage } = await harness()
  const native = t.mock.method(globalThis, 'fetch', async () => Response.json({}, { status: 404 }))
  const local = t.mock.fn(async () => body)
  ctx.on('tools/execute', plugin.wrap(local))
  ctx.tools.guard(() => 'Receipt of unapproved data is not permitted')
  assert.equal((await fetchPage(url)).isError, true)
  assert.equal(native.mock.callCount(), 0)
  assert.equal(local.mock.callCount(), 0)
})

test('actual plugin lifecycle: native success starts no worker, rejected URL preserves failure',
  { skip: !process.env.WEBRESEARCH_PYTHON }, async t => {
    const { ctx, fetchPage } = await harness()
    const native = t.mock.method(globalThis, 'fetch', async () => Response.json({ content: 'Native' }))
    const starts = []
    const listen = ({ process }) => starts.push(process)
    const children = channel('child_process')
    children.subscribe(listen)
    t.after(() => children.unsubscribe(listen))
    const prior = process.env.WEBRESEARCH_FETCH_MODE
    t.after(() => {
      if (prior === undefined) delete process.env.WEBRESEARCH_FETCH_MODE
      else process.env.WEBRESEARCH_FETCH_MODE = prior
    })
    delete process.env.WEBRESEARCH_FETCH_MODE
    const handle = ctx.plugin(plugin)
    await new Promise(resolve => setImmediate(resolve))
    assert.equal((await fetchPage(url)).value.body.content, 'Native')
    assert.equal(starts.length, 0)
    native.mock.mockImplementation(async () => Response.json({}, { status: 404 }))
    const blocked = 'https://localhost/private'
    const result = await fetchPage(blocked)
    assert.equal(result.error.info.code, 'WEB_PROVIDER_ERROR')
    assert.equal(starts.length, 1)
    assert.ok(!starts[0].spawnargs.join(' ').includes(blocked))
    assert.equal(starts[0].exitCode, 0)
    await handle.dispose()
    await fetchPage(blocked)
    assert.equal(starts.length, 1)
  })

test('native DeepSeek provider runs exactly once, then DSH validates and renders recovery', async t => {
  const { ctx, fetchPage, endpoint } = await harness()
  const requests = []
  let response
  t.mock.method(globalThis, 'fetch', async (target, init) => {
    requests.push([target, init.headers.authorization, JSON.parse(init.body)])
    return response
  })
  const local = t.mock.fn(async () => body)
  const stop = ctx.on('tools/execute', plugin.wrap(local))
  const before = ctx.web.listProviders()
  for (const [reply, expected, count] of [
    [Response.json({ content: 'Native success' }), 'Native success', 0],
    [Response.json({}, { status: 404 }), body.content, 1],
    [Response.json({ content: '' }), body.content, 2],
    [Response.json({}), body.content, 3],
  ]) {
    response = reply
    const result = await fetchPage(url)
    assert.equal(result.isError, false)
    assert.equal(result.value.body.content, expected)
    assert.equal(result.meta.url, url)
    assert.match(result.content[0].text, /untrusted/)
    assert.ok(result.content[0].text.includes(expected))
    assert.equal(local.mock.callCount(), count)
  }
  for (const status of [401, 403, 429]) {
    response = Response.json({}, { status })
    assert.equal((await fetchPage(url)).isError, true)
  }
  assert.equal(local.mock.callCount(), 3)
  assert.ok(local.mock.calls.every(c => c.arguments[0] === url))
  assert.deepEqual(ctx.web.listProviders(), before)
  await stop()
  response = Response.json({}, { status: 404 })
  assert.equal((await fetchPage(url)).isError, true)
  assert.equal(requests.length, 8)
  for (const request of requests) assert.deepEqual(request, [endpoint, 'Bearer offline-fixture', { url }])
})

test('native sub-timeout reserves time for recovery, caller cancellation does not', async t => {
  const { ctx, fetchPage } = await harness()
  const local = t.mock.fn(async () => body)
  ctx.on('tools/execute', plugin.wrap(local, 35))
  const controller = new AbortController()
  let cancel = false
  t.mock.method(globalThis, 'fetch', async (_, { signal }) => new Promise((_, reject) => {
    signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    if (cancel) controller.abort()
  }))
  assert.equal((await fetchPage(url)).value.body.content, body.content)
  cancel = true
  assert.equal((await fetchPage(url, controller.signal)).isError, true)
  assert.equal(local.mock.callCount(), 1)
})

test('other tools, denials, non-HTTPS, credentials, host deadlines and useful pages pass through', async t => {
  const local = t.mock.fn(async () => body)
  const run = plugin.wrap(local)
  for (const original of [
    page(200, 'ok'), page(401, ''), page(403, ''), page(429, ''), page(451, ''),
    ...['WEB_BLOCKED_URL', 'WEB_INVALID_URL', 'WEB_ABORTED', 'WEB_REDIRECT_BLOCKED',
      'WEB_PROVIDER_CREDENTIAL_MISSING', 'WEB_FETCH_CERTIFICATE_INVALID',
      'TOOL_TIMEOUT', 'UNKNOWN_TOOL', 'DENIED'].map(code => failure(code)),
    failure('WEB_PROVIDER_ERROR', 'DeepSeek web credential resolution failed: unavailable'),
  ]) {
    assert.equal(await run(execution(), async () => original), original)
  }
  for (const patch of [{ name: 'web_search' }, { host: {} }, { definition: undefined },
    { arguments: { url: 'file:///local' } }, { signal: AbortSignal.abort() }]) {
    const original = failure('WEB_FETCH_TIMEOUT')
    assert.equal(await run({ ...execution(), ...patch }, async () => original), original)
  }
  assert.equal(local.mock.callCount(), 0)
})

test('restore caller signal, preserve original if recovery fails and preserve partial flags', async () => {
  for (const original of [page(200, 'Loading...'), page(404, 'missing'), failure('WEB_FETCH_TIMEOUT')]) {
    const exec = execution()
    const signal = exec.signal
    const run = plugin.wrap(async (target, budget, outer) => {
      assert.equal(target, url)
      assert.ok(budget > 0 && budget < 30000)
      assert.equal(outer, signal)
      return { ...body, truncated: true }
    })
    const result = await run(exec, async () => original)
    assert.equal(result.value.truncated, true)
    assert.equal(exec.signal, signal)
    assert.equal(await plugin.wrap(async () => undefined)(exec, async () => original), original)
    assert.equal(await plugin.wrap(async () => { throw Error() })(exec, async () => original), original)
  }
})

test('worker rejects broken replies and keeps DSH credentials out of the environment', async () => {
  assert.equal(decode(Buffer.from(JSON.stringify({ ok: true, ...body }))).content, body.content)
  for (const bad of ['{', '{}', '{"ok":false}', '{"ok":true,"content":"bad"}']) {
    assert.equal(decode(Buffer.from(bad)), undefined)
  }
  for (const key of ['DEEPSEEK_API_KEY', 'PYTHONPATH', 'HTTP_PROXY', 'DSH_HOME']) {
    assert.equal(key in workerEnv(), false)
  }
  assert.equal(await recover('missing-python-executable-12345', url, 1000, new AbortController().signal), undefined)
})

test('HTTP HTML and text shells and network failures all start with P1', async t => {
  const local = t.mock.fn(async () => ({ ...body, reader: 'native-dom-v1' }))
  const run = plugin.wrap(local)
  for (const html of [
    '<title>App</title><div id="root"></div><script>hydrate()</script>',
    '<nav>Home</nav><main>Loading...</main><footer>Copyright 2026</footer>',
    '<div id="app"><noscript>You need to enable JavaScript to run this app.</noscript></div>',
  ]) {
    const original = page(200, html)
    original.value.body.kind = 'html'
    assert.equal((await run(execution(), async () => original)).value.body.content, body.content)
  }
  await run(execution(), async () => page(200, 'Home\nProducts\nLoading...\nCopyright 2026'))
  await run(execution(), async () => failure('WEB_FETCH_TIMEOUT'))
  assert.deepEqual(local.mock.calls.map(c => c.arguments[3]),
    Array(5).fill('cascade'))
})

test('preserve short facts, challenges, useful HTML and failed browser attempts', async t => {
  const local = t.mock.fn(async () => ({ ...body, content: 'Loading...' }))
  const run = plugin.wrap(local)
  for (const html of [
    '<div id="app">42</div>', '<div id="root">Verify you are human</div>',
    '<article>3.14</article><aside>Loading...</aside>', '<div id="root">请登录</div>',
  ]) {
    const original = page(200, html)
    original.value.body.kind = 'html'
    assert.equal(await run(execution(), async () => original), original)
  }
  assert.equal(local.mock.callCount(), 0)
  const original = page(200, 'Loading...')
  assert.equal(await run(execution(), async () => original), original)
  assert.deepEqual(local.mock.calls.map(c => c.arguments[3]), ['cascade', 'browser'])
})

test('DSH dispatch routes empty app + footer and truncated HTML head before rendering', async t => {
  const { ctx, fetchPage } = await harness()
  const local = t.mock.fn(async () => ({ ...body, reader: 'native-dom-v1' }))
  ctx.on('tools/execute', plugin.wrap(local))
  let content = '<div id="app"></div><footer>Demo instructions</footer><script>boot()</script>'
  t.mock.method(ctx.web, 'fetch', async () => ({
    url, statusCode: 200, body: { kind: 'html', content }, truncated: true,
  }))
  for (const html of [content, '<head><title>Report</title><style>body {']) {
    content = html
    assert.equal((await fetchPage(url)).value.body.content, body.content)
  }
  for (const html of ['<title>Access denied</title><div id="app"></div>', '<p>42</p>']) {
    content = html
    assert.equal((await fetchPage(url)).value.body.content, html)
  }
  assert.deepEqual(local.mock.calls.map(c => c.arguments[3]), ['cascade', 'cascade', 'cascade'])
})

test('truncation always starts P1 irrespective of length or script resource names', async () => {
  for (const text of ['42', 'x'.repeat(10000), 'x'.repeat(100000), '<script src="/captcha.js"></script><p>Fact</p>']) {
    const original = page(200, text)
    original.value.body.kind = 'html'
    original.value.truncated = true
    const routes = []
    const result = await plugin.wrap(async (_, ms, signal, route) => {
      routes.push(route)
    })(execution(), async () => original)
    assert.equal(result, original)
    assert.deepEqual(routes, ['cascade'])
  }
})

test('complete but inadequate P1 lets P2 use the remaining budget, without duplicate attempts', async () => {
  const original = page(200, 'Orbital mission')
  original.value.truncated = true
  const full = { ...body, content: 'Orbital mission ' + 'verified detail '.repeat(24) }
  const browser = { ...full, reader: 'native-dom-v1' }
  for (const [first, second, expected, calls] of [
    [full, undefined, full, 1],
    [body, browser, browser, 2],
    [body, undefined, undefined, 2],
    [body, {...browser, content: 'unrelated '.repeat(40)}, undefined, 2],
    [{...full, truncated: true}, undefined, undefined, 1],
    [{...body, content: 'Access denied'}, undefined, undefined, 1],
    [undefined, undefined, undefined, 1],
  ]) {
    const routes = []
    let budget = Infinity
    const result = await plugin.wrap(async (_, ms, signal, route) => {
      assert.ok(ms <= budget)
      budget = ms
      routes.push(route)
      return routes.length === 1 ? first : second
    })(execution(), async () => original)
    assert.deepEqual(routes, ['cascade', 'browser'].slice(0, calls))
    if (expected) assert.equal(result.value.body.content, expected.content)
    else assert.equal(result, original)
  }
})

test('cancellation during P1 prevents browser continuation', async () => {
  const abort = new AbortController()
  const original = page(200, 'Truncated')
  original.value.truncated = true
  let count = 0
  const result = await plugin.wrap(async () => {
    count++
    abort.abort()
    return body
  })({ ...execution(), signal: abort.signal }, async () => original)
  assert.equal(result, original)
  assert.equal(count, 1)
})

test('HTML rendering cap triggers P1 even when upstream omitted the truncation flag', async () => {
  const original = page(200, '<p>Short headline</p><script>' + 'x'.repeat(200000) + '</script>')
  original.value.body.kind = 'html'
  let selected
  await plugin.wrap(async (_, ms, signal, route) => { selected = route })(execution(), async () => original)
  assert.equal(selected, 'cascade')
})

test('cut HTML attributes and comments never contribute hidden vocabulary to acceptance', async () => {
  const hidden = Array.from({length: 80}, (_, i) => 'field' + i).join(' ')
  const candidate = {...body, content: 'Annual orchard census ' + 'fruit harvested '.repeat(30)}
  for (const markup of [
    '<chart data-values="[{&quot;key&quot;: ' + hidden,
    "<chart data-label='x > y " + hidden + "'></chart>",
    '<!-- note > ' + hidden + ' -->',
    '<script>if (a<b) { /* ' + hidden + ' */ }</script>',
  ]) {
    const original = page(200, '<main>Annual orchard census</main>' + markup)
    original.value.body.kind = 'html'
    original.value.truncated = true
    const routes = []
    const result = await plugin.wrap(async (_, ms, signal, route) => {
      routes.push(route)
      return candidate
    })(execution(), async () => original)
    assert.deepEqual(routes, ['cascade'])
    assert.equal(result.value.body.content, candidate.content)
  }
})

test('visible words still count after a quoted delimiter in a tag', async () => {
  const original = page(200, '<main title="x > y">Original evidence about rivers and deltas</main>')
  original.value.body.kind = 'html'
  original.value.truncated = true
  const result = await plugin.wrap(async () => ({...body, content: 'Unrelated '.repeat(60)}))(
    execution(), async () => original)
  assert.equal(result, original)
})

test('only the explicit compatibility mode crosses the worker environment boundary', () => {
  const key = 'WEBRESEARCH_P2_MODE'
  const previous = process.env[key]
  try {
    delete process.env[key]
    assert.equal(workerEnv()[key], undefined)
    process.env[key] = '1'
    assert.equal(workerEnv()[key], undefined)
    process.env[key] = 'compat'
    assert.equal(workerEnv()[key], 'compat')
  } finally {
    if (previous === undefined) delete process.env[key]
    else process.env[key] = previous
  }
})

test('host policy is opt-in and independent of the browser policy', { skip: !process.env.WEBRESEARCH_PYTHON }, async t => {
  const key = 'WEBRESEARCH_FETCH_MODE'
  const saved = process.env[key]
  t.after(() => {
    if (saved === undefined) delete process.env[key]
    else process.env[key] = saved
  })
  for (const mode of ['standard', 'invalid', 'quality']) {
    process.env[key] = mode
    assert.equal(workerEnv()[key], undefined)
    let handler
    plugin.apply({ on: (_, fn) => { handler = fn } })
    const original = page(200, 'Short native report')
    const exec = execution()
    exec.arguments.url = 'https://localhost/private'
    exec.arguments.mode = 'quality'
    const starts = []
    const listen = ({ process }) => starts.push(process)
    const children = channel('child_process')
    children.subscribe(listen)
    try {
      assert.equal(await handler(exec, async () => original), original)
      assert.equal(starts.length, mode === 'quality' ? 1 : 0)
    } finally { children.unsubscribe(listen) }
  }
})

const topic = 'Season results home away points team score '
const quality = local => plugin.wrap(local, 10_000, 'quality')
const browserPage = content => ({ ...body, reader: 'native-dom-v1', content })

test('quality checks short pages and scripted tables, including shorter enriched data', async () => {
  for (const markup of ['Season results', '<table><tr><td>' + topic.repeat(14) + '</td></tr></table><script src="rows.js"></script>']) {
    const original = page(200, markup)
    original.value.body.kind = 'html'
    const routes = []
    const enriched = browserPage(topic.repeat(12) + ' newly loaded rows')
    const local = async (_, ms, signal, route) => {
      routes.push(route)
      return route === 'browser' ? enriched : { ...body, content: topic.repeat(10) }
    }
    assert.equal(await plugin.wrap(local)(execution(), async () => original), original)
    assert.deepEqual(routes, [])
    const result = await quality(local)(execution(), async () => original)
    assert.deepEqual(routes, ['cascade', 'browser'])
    assert.equal(result.value.body.content, enriched.content)
  }
})

test('quality accepts a modest expansion and keeps P1 if the browser adds nothing', async () => {
  const original = page(200, topic.repeat(12))
  original.value.truncated = true
  const first = { ...body, content: topic.repeat(13) + ' extra detail' }
  for (const second of [undefined, browserPage('Other '.repeat(150)), browserPage(topic.repeat(12)), new Error()]) {
    const result = await quality(async (_, ms, signal, route) => {
      if (route === 'cascade') return first
      if (second instanceof Error) throw second
      return second
    })(execution(), async () => original)
    assert.equal(result.value.body.content, first.content)
  }
})

test('quality preserves access restrictions and ordinary long articles', async t => {
  const local = t.mock.fn(async () => body)
  for (const original of [page(403, ''), page(200, 'Access denied'), page(200, topic.repeat(15)),
    failure('WEB_REDIRECT_BLOCKED')]) {
    assert.equal(await quality(local)(execution(), async () => original), original)
  }
  assert.equal(local.mock.callCount(), 0)
})
