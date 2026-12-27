import { ref } from 'vue'
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

// The real useOperator and useApi, with the Nuxt auto-imports stubbed and $fetch faked.
type Call = { url: string, method: string, headers: Record<string, string> }
const calls: Call[] = []
let answer: (call: Call) => unknown = () => ({})
const state = new Map<string, ReturnType<typeof ref>>()

// An in-memory localStorage: Node 25's own global (no --localstorage-file) has no methods.
const stored = new Map<string, string>()
vi.stubGlobal('localStorage', {
  getItem: (k: string) => stored.get(k) ?? null,
  setItem: (k: string, v: string) => { stored.set(k, String(v)) },
  removeItem: (k: string) => { stored.delete(k) },
  clear: () => { stored.clear() },
})

function httpError(status: number, headers: Record<string, string> = {}) {
  return Object.assign(new Error(`HTTP ${status}`), {
    status,
    statusCode: status,
    response: { status, headers: new Headers(headers) },
  })
}

const fakeFetch = vi.fn(async (url: string, opts: { baseURL?: string, method?: string, headers?: Record<string, string> } = {}) => {
  const call = { url: (opts.baseURL || '') + url, method: (opts.method || 'GET').toUpperCase(), headers: { ...(opts.headers || {}) } }
  calls.push(call)
  return answer(call)
})

vi.stubGlobal('$fetch', fakeFetch)
vi.stubGlobal('useState', <T>(key: string, init: () => T) => {
  if (!state.has(key)) state.set(key, ref(init()))
  return state.get(key)
})
vi.stubGlobal('useRuntimeConfig', () => ({ public: { apiBase: '/imdb/api/v1' }, app: { baseURL: '/imdb/' } }))

type OperatorModule = typeof import('./useOperator')
type ApiModule = typeof import('./useApi')
let useOperator: OperatorModule['useOperator']
let useApi: ApiModule['useApi']

beforeAll(async () => {
  ({ useOperator } = await import('./useOperator'))
  ;({ useApi } = await import('./useApi'))
  vi.stubGlobal('useOperator', useOperator)
})

const TOKEN = 'operator-token-0123456789abcd'

function reset() {
  calls.length = 0
  state.clear()
  window.localStorage.clear()
  answer = () => ({})
}

// Unlock the way the page does: mount, learn operator_enabled, check a token.
async function unlock(status: Record<string, unknown>, check: (c: Call) => unknown) {
  answer = (c) => {
    if (c.url.endsWith('/status')) return status
    if (c.url.endsWith('/operator/check')) return check(c)
    return {}
  }
  const op = useOperator()
  op.init()
  await op.fetchStatus()
  const ok = await op.verify(TOKEN)
  return { op, ok }
}

describe('useOperator', () => {
  beforeEach(reset)

  it('is locked before mount and with no token', () => {
    const op = useOperator()
    expect(op.isOperator.value).toBe(false)
    expect(op.authHeaders()).toEqual({})
  })

  it('checks the token with X-Operator-Token and keeps it on 204', async () => {
    const { op, ok } = await unlock({ operator_enabled: true }, () => undefined)
    expect(ok).toBe(true)
    expect(op.isOperator.value).toBe(true)
    const check = calls.find(c => c.url === '/imdb/api/v1/operator/check')!
    expect(check.method).toBe('GET')
    expect(check.headers['X-Operator-Token']).toBe(TOKEN)
    expect(window.localStorage.getItem('imdb-operator-token')).toBe(TOKEN)
  })

  it('forgets a wrong token (401) and says so', async () => {
    window.localStorage.setItem('imdb-operator-token', 'stale')
    const { op, ok } = await unlock({ operator_enabled: true }, () => { throw httpError(401) })
    expect(ok).toBe(false)
    expect(op.isOperator.value).toBe(false)
    expect(op.message.value).toBe('Wrong token')
    expect(window.localStorage.getItem('imdb-operator-token')).toBeNull()
  })

  it('reports a disabled gate (403)', async () => {
    const { op, ok } = await unlock({ operator_enabled: true }, () => { throw httpError(403) })
    expect(ok).toBe(false)
    expect(op.isOperator.value).toBe(false)
    expect(op.message.value).toMatch(/disabled on this deployment/)
  })

  it('treats a backend without operator_enabled as disabled, even with a valid token', async () => {
    const { op, ok } = await unlock({ watchlist_ready: true }, () => undefined)
    expect(ok).toBe(true)
    expect(op.enabled.value).toBe(false)
    expect(op.isOperator.value).toBe(false)
  })

  it('re-checks a saved token on mount', async () => {
    window.localStorage.setItem('imdb-operator-token', TOKEN)
    answer = c => (c.url.endsWith('/status') ? { operator_enabled: true } : undefined)
    const op = useOperator()
    op.init()
    await vi.waitFor(() => expect(op.isOperator.value).toBe(true))
    expect(calls.filter(c => c.url.endsWith('/status'))).toHaveLength(1)
  })

  it('needs no token where the deployment is open to everyone', async () => {
    answer = () => ({ operator_enabled: true, open_to_everyone: true })
    const op = useOperator()
    await op.fetchStatus()
    expect(op.isOperator.value).toBe(false) // not before mount: SSR renders the read-only view
    op.init()
    expect(op.isOperator.value).toBe(true)
    expect(op.authHeaders()).toEqual({})
  })

  it('shares one /status request between concurrent callers', async () => {
    let release!: (v: unknown) => void
    answer = () => new Promise((resolve) => { release = resolve })
    const op = useOperator()
    const a = op.fetchStatus()
    const b = op.fetchStatus()
    release({ operator_enabled: true })
    await Promise.all([a, b])
    expect(calls).toHaveLength(1)
    expect(op.enabled.value).toBe(true)
  })
})

describe('useApi operator gate', () => {
  beforeEach(reset)

  it('a visitor may read and filter, and nothing else reaches the network', async () => {
    answer = () => ({ movies: [], series: [], anime: [] })
    const api = useApi()
    await api.getStatus()
    await api.filterRecommendations()
    const refused = await Promise.allSettled([
      api.startRecommendations(undefined, true),
      api.getRecommendations(),
      api.downloadDatasets(),
      api.dismissTitle('tt1'),
      api.restoreTitle('tt1'),
      api.addToWatchlist('tt1'),
      api.removeFromWatchlist('tt1'),
      api.recordFeedback('tt1', 'up'),
      api.clearFeedback('tt1'),
      api.uploadWatchlist(new File(['x'], 'ratings.csv')),
    ])
    expect(refused.every(r => r.status === 'rejected')).toBe(true)
    expect(calls.map(c => `${c.method} ${c.url}`)).toEqual([
      'GET /imdb/api/v1/status',
      'POST /imdb/api/v1/recommendations/filter',
    ])
  })

  it('the operator sends X-Operator-Token on every non-GET and not on GETs', async () => {
    await unlock({ operator_enabled: true }, () => undefined)
    calls.length = 0
    answer = () => ({})
    const api = useApi()
    await api.startRecommendations()
    await api.dismissTitle('tt1')
    await api.getWatchlist()
    expect(calls.map(c => [c.method, c.headers['X-Operator-Token'] ?? null])).toEqual([
      ['POST', TOKEN],
      ['POST', TOKEN],
      ['GET', null],
    ])
  })

  it('a 401 on a gated call locks operator mode again', async () => {
    const { op } = await unlock({ operator_enabled: true }, () => undefined)
    answer = () => { throw httpError(401) }
    const api = useApi()
    const err = await api.addToWatchlist('tt1').catch(e => e)
    expect(err.operatorMessage).toMatch(/token was rejected/)
    expect(op.isOperator.value).toBe(false)
    expect(window.localStorage.getItem('imdb-operator-token')).toBeNull()
  })

  it('where the deployment is open to everyone, writes go out without a token', async () => {
    answer = () => ({ open_to_everyone: true })
    const op = useOperator()
    op.init()
    await op.fetchStatus()
    calls.length = 0
    const api = useApi()
    await api.startRecommendations(undefined, true)
    await api.uploadWatchlist(new File(['x'], 'ratings.csv'))
    await api.dismissTitle('tt1')
    expect(calls.map(c => [c.method, c.headers['X-Operator-Token'] ?? null])).toEqual([
      ['POST', null],
      ['POST', null],
      ['POST', null],
    ])
    // Closed in the meantime: the API asks for a token, and the controls go.
    answer = () => { throw httpError(401) }
    await api.dismissTitle('tt2').catch(() => {})
    expect(op.isOperator.value).toBe(false)
  })

  it('a 429 carries the Retry-After wait', async () => {
    await unlock({ operator_enabled: true }, () => undefined)
    answer = () => { throw httpError(429, { 'Retry-After': '45' }) }
    const err = await useApi().startRecommendations(undefined, true).catch(e => e)
    expect(err.operatorMessage).toContain('45 s')
  })
})
