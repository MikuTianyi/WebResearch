import { spawn } from 'node:child_process'
import { isAbsolute, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const script = fileURLToPath(new URL('../worker.py', import.meta.url))
const MAX_REPLY = 4 * 1024 * 1024

export interface Recovery {
  content: string
  reader: 'static-v1' | 'native-dom-v1'
  truncated: boolean
}

export function interpreter(): string | undefined {
  const env = process.env.VIRTUAL_ENV
  const path = process.env.WEBRESEARCH_PYTHON ??
    (env && join(env, process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python'))
  return path && isAbsolute(path) ? path : undefined
}

// Never pass a session, provider credentials, proxy, PYTHONPATH or shell to the worker.
export function workerEnv(): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = {}
  for (const key of ['SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'USERPROFILE', 'LOCALAPPDATA',
    'TEMP', 'TMP', 'HOME', 'LANG', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS']) {
    if (process.env[key]) env[key] = process.env[key]
  }
  return env
}

export function decode(bytes: Buffer): Recovery | undefined {
  try {
    const reply = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes))
    if (reply?.ok === true && ['static-v1', 'native-dom-v1'].includes(reply.reader)
      && typeof reply.content === 'string' && reply.content.trim()
      && Buffer.byteLength(reply.content) <= 2 * 1024 * 1024
      && typeof reply.truncated === 'boolean') {
      return { content: reply.content, reader: reply.reader, truncated: reply.truncated }
    }
  } catch { /* Fail closed on incomplete or malformed output. */ }
}

export async function recover(python: string, url: string, ms: number, signal: AbortSignal) {
  if (signal.aborted || ms < 500) return
  const child = spawn(python, ['-I', '-B', script], {
    windowsHide: true, shell: false, env: workerEnv(), stdio: ['pipe', 'pipe', 'ignore'],
  })
  return new Promise<Recovery | undefined>((resolve) => {
    let failed = false
    const chunks: Buffer[] = []
    let size = 0
    const stop = () => {
      failed = true
      if (child.pid && !child.killed) child.kill()
    }
    const timer = setTimeout(stop, ms)
    signal.addEventListener('abort', stop, { once: true })
    child.on('error', () => { failed = true })
    child.stdin.on('error', stop)
    child.stdout.on('error', stop)
    child.stdout.on('data', (chunk: Buffer) => {
      size += chunk.length
      if (size > MAX_REPLY) stop()
      else chunks.push(chunk)
    })
    child.once('close', (code) => {
      clearTimeout(timer)
      signal.removeEventListener('abort', stop)
      resolve(!failed && !signal.aborted && code === 0 ? decode(Buffer.concat(chunks)) : undefined)
    })
    child.stdin.end(JSON.stringify({ url, budgetMs: Math.min(30_000, ms - 250) }))
  })
}
