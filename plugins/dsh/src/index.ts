import type { Context } from '@deepseek-ai/cordis'
import type { ToolDispatchExecution, ToolExecutionResult } from '@deepseek-ai/dsh-tools'
import { interpreter, recover, trace, type Route, type Recovery } from './worker.js'

export const name = 'webresearch-fallback'
export const inject = ['tools']

type Recover = (url: string, ms: number, signal: AbortSignal, route: Route) => Promise<Recovery | undefined>

type Policy = 'standard' | 'quality'
type Sample = { text: string, dynamic?: boolean }

const networkFailures = new Set([
  'WEB_FETCH_TIMEOUT', 'WEB_FETCH_CONNECTION_TIMEOUT', 'WEB_FETCH_NETWORK_UNREACHABLE',
  'WEB_FETCH_DNS_FAILED', 'WEB_FETCH_CONNECTION_INTERRUPTED', 'WEB_FETCH_NETWORK_ERROR',
])

// A provider may stop mid-attribute. Never score the unfinished tag's
// remaining JSON, URLs or script source as visible words. Scan once and
// respect quoted '>' characters without constructing a DOM in the host.
function* htmlTokens(raw: string) {
  let pos = 0
  while (pos < raw.length) {
    const start = raw.indexOf('<', pos)
    if (start < 0) {
      yield raw.slice(pos)
      return
    }
    if (start > pos) yield raw.slice(pos, start)
    if (raw.startsWith('<!--', start)) {
      const end = raw.indexOf('-->', start + 4)
      if (end < 0) return
      pos = end + 3
      continue
    }
    if (!/[a-z!?/]/i.test(raw[start + 1] ?? '')) {
      pos = start + 1
      continue
    }
    let quote = ''
    pos = start + 1
    while (pos < raw.length) {
      const ch = raw[pos++]
      if (quote) {
        if (ch === quote) quote = ''
      } else if (ch === '"' || ch === "'") quote = ch
      else if (ch === '>') {
        const tag = raw.slice(start, pos)
        yield tag
        const hidden = /^<(script|style|title|template)\b/i.exec(tag)
        if (hidden) {
          const close = new RegExp('</' + hidden[1] + '\\s*>', 'ig')
          close.lastIndex = pos
          if (!close.exec(raw)) return
          pos = close.lastIndex
        }
        break
      }
    }
  }
}

// The HTTP provider returns HTML before DSH's model-facing Markdown renderer.
// Only route high-confidence shells. An ordinary short answer is still useful.
function shell(raw: string, html: boolean, truncated = false, sample?: Sample): boolean | 'restricted' {
  if (!raw.trim()) return true
  if (raw.length > 512_000) return false
  let text = raw
  let mounted = false
  let scripted = false
  let table = false
  if (html) {
    if (/<title\b[^>]*>\s*(?:captcha|access denied|verify you are human|just a moment|sign in to continue|too many requests|验证码|拒绝访问|请登录)/i.test(raw)) return 'restricted'
    const visible: string[] = []
    let chrome = ''
    for (const token of htmlTokens(raw)) {
      const tag = /^<(\/?)([a-z0-9-]+)\b/i.exec(token)
      if (!tag) { if (!chrome && !token.startsWith('<')) visible.push(token); continue }
      if (tag[1]) {
        if (chrome === tag[2].toLowerCase()) chrome = ''
        continue
      }
      const name = tag[2].toLowerCase()
      if (name === 'script') scripted = true
      if (name === 'table' || /\brole\s*=\s*["']?(?:grid|table)\b/i.test(token)) table = true
      if (!chrome && ['nav', 'footer'].includes(name)) chrome = name
      if (/^(div|main|section)$/.test(name) && /\bid\s*=\s*["']?(?:root|app|__next|__nuxt)["'\s>]/i.test(token)) mounted = true
    }
    if ((truncated || /<title\b/i.test(raw)) && !visible.some(line => line.trim())) return true
    text = visible.join('\n').replace(/&nbsp;|&#160;/gi, ' ')
  }
  if (/captcha|access denied|verify you are human|just a moment|sign in to continue|too many requests|验证码|拒绝访问|请登录/i.test(text)) return 'restricted'
  if (sample) {
    sample.dynamic = scripted && (table || mounted)
    // Markdown link destinations inflate size and contribute no visible words.
    sample.text = text.replace(/\]\([^)\n]{0,4096}\)/g, ']').replace(/\s+/g, ' ').trim()
  }
  if (text.length > 2000) return false
  const lines = text.split(/\r?\n/).map(x => x.trim()).filter(Boolean)
  const rest = lines.filter(x => !/^(?:home|menu|products|about(?: us)?|contact(?: us)?|privacy(?: policy)?|terms|首页|导航|关于我们|(?:©|copyright)\s*.{0,80})$/i.test(x))
  if (!rest.length) return mounted || (html && !lines.length && (scripted || /<nav\b/i.test(raw)))
  return rest.every(x => /^(?:loading|正在加载|加载中|(?:please |you need to )?enable javascript(?: to (?:continue|run this app))?|javascript (?:is )?required|请启用javascript)[.…。! ]*$/i.test(x))
}

function decide(result: ToolExecutionResult, nativeTimedOut: boolean, sample: Sample, policy: Policy): 'cascade' | 'upgrade' | undefined {
  if (result.isError) {
    const code = result.error.info?.code
    if (nativeTimedOut && (code === 'WEB_ABORTED' || code === 'ABORTED')) return 'cascade'
    if (code && networkFailures.has(code)) return 'cascade'
    // In DSH 0.3.0-rc.4 billing, credential and transport errors share a code.
    // Only positive matches for recoverable provider failures may trigger local I/O.
    return code === 'WEB_PROVIDER_ERROR' &&
      /^(?:DeepSeek API error \(HTTP (?:404|408|5\d\d)\)|DeepSeek web request failed:|DeepSeek returned an (?:invalid|unprocessable) response body\b)/.test(result.error.message) ? 'cascade' : undefined
  }
  const page = result.value
  if (!page || typeof page !== 'object' || Array.isArray(page)) return undefined
  const body = page.body
  if (!body || typeof body !== 'object' || Array.isArray(body) || typeof body.content !== 'string') return undefined
  if (typeof page.statusCode !== 'number') return undefined
  if ([404, 408, 500, 502, 503, 504].includes(page.statusCode)) return 'cascade'
  if (page.statusCode !== 200) return undefined
  if (body.kind !== 'html' && body.kind !== 'text') return
  // DSH 0.3.0-rc.4 also caps the HTML input before Markdown rendering.
  const cut = page.truncated === true || body.content.length > 200_000
  const state = shell(body.content.slice(0, 200_000), body.kind === 'html', cut, sample)
  if (state === 'restricted') return
  if (state) return 'cascade'
  if (cut) return sample.text ? 'upgrade' : 'cascade'
  if (policy === 'quality' && sample.text && (sample.text.length < 400 || sample.dynamic)) {
    return 'upgrade'
  }
}

// Compare visible text, keeping the original standard policy as the baseline.
// Never use the evaluation queries or host-specific rules to decide.
function improves(before: string, candidate: Recovery, started: number, policy: Policy): boolean {
  if (candidate.truncated || candidate.content.length > 190_000) {
    trace(candidate.truncated ? 'candidate_partial' : 'candidate_too_large', started)
    return false
  }
  const after = candidate.content.replace(/\s+/g, ' ').trim()
  const minimum = policy === 'quality' ? 0.8 : 1.5
  if (after.length < Math.max(200, before.length * minimum)) {
    trace('candidate_short', started)
    return false
  }
  const words = (s: string) => new Set(s.toLowerCase().match(/[\p{L}\p{N}]+/gu))
  const old = words(before)
  const next = words(after)
  const hits = [...old].filter(word => next.has(word)).length
  const anchors = [...old].slice(0, 6)
  const matched = anchors.filter(word => next.has(word)).length
  trace(`overlap=${hits}/${old.size} anchors=${matched}/${anchors.length}`, started)
  if (!old.size || hits * 2 < old.size || matched < Math.min(2, anchors.length)) return false
  if (policy === 'standard') return true
  if (after.length >= before.length * 1.5) return next.size - hits >= 2
  // For smaller gains require stronger continuity plus new vocabulary.
  const required = after.length < before.length ? 0.85 : 0.7
  return hits >= old.size * required && next.size - hits >= 2 && next.size > old.size
}

// Use DSH's dispatch waterfall. Never re-enter ctx.web.fetch or replace provider settings.
export function wrap(local: Recover, nativeMs = 10_000, policy: Policy = 'standard') {
  return async (exec: ToolDispatchExecution, next: () => Promise<ToolExecutionResult>): Promise<ToolExecutionResult> => {
    const args = exec.arguments
    if (exec.name !== 'web_fetch' || exec.definition?.host !== 'independent'
      || exec.host !== undefined || !args || typeof args !== 'object' || !('url' in args)
      || typeof args.url !== 'string' || args.url.length > 8192 || !/^https:\/\//i.test(args.url)
      || exec.signal.aborted) return next()

    const url = args.url
    const started = performance.now()
    const total = Math.min(exec.definition.timeoutMs ?? 30_000, 60_000)
    const upstream = exec.signal
    const cutoff = new AbortController()
    const timer = setTimeout(() => cutoff.abort(), Math.min(nativeMs, total))
    let original: ToolExecutionResult
    try {
      exec.signal = AbortSignal.any([upstream, cutoff.signal])
      original = await next()
    } finally {
      clearTimeout(timer)
      exec.signal = upstream
    }
    const sample = { text: '' }
    const route = decide(original, cutoff.signal.aborted, sample, policy)
    const remaining = Math.floor(total - (performance.now() - started) - 100)
    if (remaining < 500 || upstream.aborted || !route) {
      trace(upstream.aborted ? 'cancelled' : remaining < 500 ? 'budget' : 'pass', started)
      return original
    }
    if (policy === 'quality') trace('quality', started)
    trace(route, started)

    try {
      let recovered = await local(url, remaining, upstream, 'cascade')
      const assess = (candidate: Recovery | undefined) => {
        if (!candidate) return 'no_result'
        const state = shell(candidate.content, false)
        if (state === 'restricted') return 'restricted'
        if (state) return 'shell'
        if (route === 'upgrade' && !improves(sample.text, candidate, started, policy)) return 'no_gain'
        return 'accepted'
      }
      let decision = assess(recovered)
      // CascadeReader already tries P2 on failed or partial P1. Only a complete
      // static result can have stopped it before the host's comparison.
      const compare = policy === 'quality' && route === 'upgrade' && decision === 'accepted'
      if (recovered?.reader === 'static-v1' && !recovered.truncated
        && (compare || decision === 'no_gain' || decision === 'shell') && !upstream.aborted) {
        trace('p1_' + decision, started)
        const left = Math.floor(total - (performance.now() - started) - 100)
        if (left >= 500) {
          trace('browser', started)
          const browser = await local(url, left, upstream, 'browser').catch(() => undefined)
          const verdict = assess(browser)
          // A failed or weaker browser result must not discard an accepted P1.
          if (!compare || (browser && verdict === 'accepted'
            && improves(recovered.content.replace(/\s+/g, ' ').trim(), browser, started, policy))) {
            recovered = browser
            decision = verdict
          }
        } else trace('budget', started)
      }
      if (!recovered || upstream.aborted || decision !== 'accepted') {
        trace(upstream.aborted ? 'cancelled' : 'preserved_' + decision, started)
        return original
      }
      trace(recovered.reader, started)
      // DSH validates value and rebuilds its own untrusted-content envelope and card.
      return {
        isError: false, content: [],
        value: {
          url, statusCode: 200, body: { kind: 'text', content: recovered.content },
          truncated: recovered.truncated,
        },
        ...(original.additionalContexts ? { additionalContexts: original.additionalContexts } : {}),
      }
    } catch {
      return original
    }
  }
}

export function apply(ctx: Context) {
  const python = interpreter()
  if (!python) throw new Error('Set WEBRESEARCH_PYTHON to the absolute Python executable with WebResearch installed.')
  const policy = process.env.WEBRESEARCH_FETCH_MODE === 'quality' ? 'quality' : 'standard'
  ctx.on('tools/execute', wrap((url, ms, signal, route) => recover(python, url, ms, signal, route), 10_000, policy))
}
