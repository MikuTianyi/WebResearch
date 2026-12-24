import type { Context } from '@deepseek-ai/cordis'
import type { ToolDispatchExecution, ToolExecutionResult } from '@deepseek-ai/dsh-tools'
import { interpreter, recover, type Recovery } from './worker.js'

export const name = 'webresearch-fallback'
export const inject = ['tools']

type Recover = (url: string, ms: number, signal: AbortSignal) => Promise<Recovery | undefined>

const networkFailures = new Set([
  'WEB_FETCH_TIMEOUT', 'WEB_FETCH_CONNECTION_TIMEOUT', 'WEB_FETCH_NETWORK_UNREACHABLE',
  'WEB_FETCH_DNS_FAILED', 'WEB_FETCH_CONNECTION_INTERRUPTED', 'WEB_FETCH_NETWORK_ERROR',
])

function canRecover(result: ToolExecutionResult, nativeTimedOut: boolean): boolean {
  if (result.isError) {
    const code = result.error.info?.code
    if (nativeTimedOut && (code === 'WEB_ABORTED' || code === 'ABORTED')) return true
    if (code && networkFailures.has(code)) return true
    // In DSH 0.3.0-rc.4 billing, credential and transport errors share a code.
    // Only positive matches for recoverable provider failures may trigger local I/O.
    return code === 'WEB_PROVIDER_ERROR' &&
      /^(?:DeepSeek API error \(HTTP (?:404|408|5\d\d)\)|DeepSeek web request failed:|DeepSeek returned an (?:invalid|unprocessable) response body\b)/.test(result.error.message)
  }
  const page = result.value
  if (!page || typeof page !== 'object' || Array.isArray(page)) return false
  const body = page.body
  if (!body || typeof body !== 'object' || Array.isArray(body) || typeof body.content !== 'string') return false
  if (typeof page.statusCode !== 'number') return false
  if ([404, 408, 500, 502, 503, 504].includes(page.statusCode)) return true
  if (page.statusCode !== 200) return false
  const text = body.content.trim()
  return !text || /^(?:loading(?:\.{3}|…)?|please enable javascript(?: to continue)?\.?)$/i.test(text)
}

// Use DSH's dispatch waterfall. Never re-enter ctx.web.fetch or replace provider settings.
export function wrap(local: Recover, nativeMs = 10_000) {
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
    const remaining = Math.floor(total - (performance.now() - started) - 100)
    if (remaining < 500 || upstream.aborted || !canRecover(original, cutoff.signal.aborted)) return original

    try {
      const recovered = await local(url, remaining, upstream)
      if (!recovered || upstream.aborted) return original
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
  ctx.on('tools/execute', wrap((url, ms, signal) => recover(python, url, ms, signal)))
}
