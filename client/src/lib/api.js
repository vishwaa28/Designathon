// Where the API lives.
//  1. VITE_API_BASE, when set at build time (e.g. https://arro-oki9.onrender.com or .../api).
//  2. A known split deployment: the Render frontend talks to the Render backend directly, because a static site
//     has no /api proxy.
//  3. Otherwise the same-origin /api path, served by the Vite proxy locally and by the vercel.json rewrite.
const SPLIT_BACKENDS = {
  'arro-discruption-recovery.onrender.com': 'https://arro-oki9.onrender.com',
}

function resolveBase() {
  const configured = (import.meta.env.VITE_API_BASE || '').trim().replace(/\/+$/, '')
  const host = typeof window !== 'undefined' ? window.location.hostname : ''
  const raw = configured || SPLIT_BACKENDS[host] || ''
  if (!raw) return '/api'
  return /\/api$/.test(raw) ? raw : `${raw}/api`
}

const BASE = resolveBase()

// WebSocket URL for a path under the API base (the voice agent), valid for both same-origin and cross-origin.
function wsUrl(path) {
  const abs = /^https?:\/\//.test(BASE) ? BASE : `${window.location.origin}${BASE}`
  return `${abs.replace(/^http/, 'ws')}${path}`
}

const RETRY_STATUS = new Set([502, 503, 504])
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

// A hosted backend on a free plan sleeps when idle and answers 502/503 (or drops the connection) while it wakes.
// Reads are safe to repeat, so they get a few patient retries; writes are never repeated.
async function send(path, method, body) {
  const attempts = method === 'GET' ? 4 : 1
  let lastError
  for (let i = 0; i < attempts; i += 1) {
    try {
      const res = await fetch(`${BASE}${path}`, {
        method,
        headers: body ? { 'Content-Type': 'application/json' } : undefined,
        body: body ? JSON.stringify(body) : undefined,
      })
      if (!RETRY_STATUS.has(res.status) || i === attempts - 1) return res
    } catch (err) {
      lastError = err
      if (i === attempts - 1) throw err
    }
    await sleep(1500 * (i + 1))
  }
  throw lastError
}

async function request(path, { method = 'GET', body } = {}) {
  const res = await send(path, method, body)
  if (!res.ok) {
    let detail = res.statusText
    try {
      const data = await res.json()
      detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)
    } catch {
      /* keep status text */
    }
    throw new Error(detail || `Request failed (${res.status})`)
  }
  if (res.status === 204) return null
  return res.json()
}

export const api = {
  get: (path) => request(path),
  post: (path, body) => request(path, { method: 'POST', body: body ?? {} }),
  put: (path, body) => request(path, { method: 'PUT', body }),
  patch: (path, body) => request(path, { method: 'PATCH', body }),
  base: BASE,
  streamUrl: `${BASE}/stream`,
  wsUrl,
}
