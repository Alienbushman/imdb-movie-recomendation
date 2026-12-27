import { computed } from 'vue'
import type { PipelineStatus } from '../types'

// Who may start runs and change things from this page (`isOperator`). The API decides
// it for every non-GET route except POST /recommendations/filter, see docs/operator.md.
//
// Where GET /status says open_to_everyone, everybody may, and no token is involved.
// Otherwise only the operator: the token is kept in localStorage and trusted only once
// GET /operator/check has answered 204 for it AND GET /status says operator_enabled ===
// true (a backend that predates the gate has no such field: treated as disabled).
// Everything here is client-only: SSR and hydration always render the read-only view.

export const OPERATOR_HEADER = 'X-Operator-Token'
const STORAGE_KEY = 'imdb-operator-token'

// One GET /status per page load, shared by every caller (client only; never set during SSR).
let statusRequest: Promise<PipelineStatus> | null = null

// Node 25 ships a server-side localStorage global whose methods are not functions,
// so never test `typeof localStorage`: go through window and check the method.
function storage(): Storage | null {
  try {
    if (typeof window === 'undefined') return null
    const s = window.localStorage
    return s && typeof s.getItem === 'function' ? s : null
  }
  catch {
    return null
  }
}

function statusOf(e: unknown): number | undefined {
  const err = e as { status?: number, statusCode?: number, response?: { status?: number } }
  return err?.status ?? err?.statusCode ?? err?.response?.status
}

export function useOperator() {
  const token = useState<string>('operator-token', () => '')
  const verified = useState<boolean>('operator-verified', () => false)
  // null = not known yet; false also covers a backend without operator_enabled
  const enabled = useState<boolean | null>('operator-enabled', () => null)
  const openToEveryone = useState<boolean>('operator-open-to-everyone', () => false)
  const ready = useState<boolean>('operator-ready', () => false)
  const checking = useState<boolean>('operator-checking', () => false)
  const message = useState<string | null>('operator-message', () => null)

  const unlocked = computed(() => enabled.value === true && verified.value && !!token.value)
  const isOperator = computed(() => ready.value && (openToEveryone.value || unlocked.value))

  function recordStatus(status: Partial<PipelineStatus> | null | undefined) {
    enabled.value = status?.operator_enabled === true
    openToEveryone.value = status?.open_to_everyone === true
  }

  function fetchStatus(): Promise<PipelineStatus> {
    if (!statusRequest) {
      const base = useRuntimeConfig().public.apiBase as string
      statusRequest = $fetch<PipelineStatus>('/status', { baseURL: base })
        .then((s) => {
          recordStatus(s)
          return s
        })
        .finally(() => {
          statusRequest = null
        })
    }
    return statusRequest
  }

  function forget() {
    token.value = ''
    verified.value = false
    try {
      storage()?.removeItem(STORAGE_KEY)
    }
    catch { /* storage unavailable */ }
  }

  // Validate a token with GET /operator/check: 204 keeps it, 401 forgets it,
  // 403 means operator actions are disabled on this deployment.
  async function verify(candidate: string, opts: { silent?: boolean } = {}): Promise<boolean> {
    const value = candidate.trim()
    if (!value) {
      message.value = 'Enter the operator token'
      return false
    }
    const base = useRuntimeConfig().public.apiBase as string
    checking.value = true
    try {
      await $fetch('/operator/check', { baseURL: base, headers: { [OPERATOR_HEADER]: value } })
      token.value = value
      verified.value = true
      message.value = null
      try {
        storage()?.setItem(STORAGE_KEY, value)
      }
      catch { /* storage unavailable: unlocked for this page only */ }
      return true
    }
    catch (e: unknown) {
      const status = statusOf(e)
      verified.value = false
      if (status === 401) {
        forget()
        message.value = opts.silent ? 'The saved operator token was rejected: enter it again' : 'Wrong token'
      }
      else if (status === 403) {
        enabled.value = false
        message.value = 'Operator actions are disabled on this deployment'
      }
      else {
        message.value = `Could not check the operator token${status ? ` (HTTP ${status})` : ''}`
      }
      return false
    }
    finally {
      checking.value = false
    }
  }

  // Client only, once per page load (app.vue onMounted): read the saved token and
  // check it, and learn operator_enabled from /status.
  function init() {
    if (ready.value) return
    ready.value = true
    fetchStatus().catch(() => { /* a later status read records it */ })
    const saved = storage()?.getItem(STORAGE_KEY) || ''
    if (saved) {
      token.value = saved
      void verify(saved, { silent: true })
    }
  }

  function lock() {
    forget()
    message.value = null
  }

  // A gated call answered 401 (token rotated or wrong) or 403 (gate disabled). Either way
  // the deployment is not open to everyone, or not any more.
  function onRejected(status: number) {
    openToEveryone.value = false
    if (status === 401) {
      forget()
      message.value = 'The operator token was rejected: unlock again with ?operator'
    }
    else if (status === 403) {
      enabled.value = false
      message.value = 'Operator actions are disabled on this deployment'
    }
  }

  function authHeaders(): Record<string, string> {
    return token.value ? { [OPERATOR_HEADER]: token.value } : {}
  }

  return {
    token,
    verified,
    enabled,
    openToEveryone,
    ready,
    checking,
    message,
    isOperator,
    init,
    fetchStatus,
    recordStatus,
    verify,
    lock,
    onRejected,
    authHeaders,
  }
}
