import type { ApiError, RecommendationFilters, RecommendationResponse, DismissResponse, DismissedListResponse, PipelineStatus, TitleSearchResult, SimilarResponse, PersonSearchResult, PersonTitlesResponse, WatchlistResponse, WatchlistListResponse, TitleMedia, FeedbackEntry, FeedbackKind, FeedbackListResponse, TasteProfileResponse, WatchlistUploadResult } from '../types'

// The one non-GET route the API leaves public: it is how visitors read results
// (it queries the last run's scores and never starts work). See docs/operator.md.
const PUBLIC_WRITES = new Set(['/recommendations/filter'])

function formatWait(seconds: number): string {
  if (seconds < 60) return `${seconds} s`
  const minutes = Math.ceil(seconds / 60)
  return `${seconds} s (about ${minutes} min)`
}

function statusOf(e: unknown): number | undefined {
  const err = e as ApiError
  return err?.status ?? err?.statusCode ?? err?.response?.status
}

// Retry-After from a 429, in whole seconds (the API sends an integer >= 1).
export function retryAfterSeconds(e: unknown): number | null {
  const raw = (e as ApiError)?.response?.headers?.get?.('retry-after')
  const n = raw == null ? Number.NaN : Number(raw)
  return Number.isFinite(n) && n > 0 ? Math.ceil(n) : null
}

// What to tell the operator when a gated call fails, or null for any other failure.
export function operatorErrorMessage(e: unknown): string | null {
  const err = e as ApiError
  if (err?.operatorMessage) return err.operatorMessage
  switch (statusOf(e)) {
    case 401:
      return 'The operator token was rejected: unlock again with ?operator'
    case 403:
      return 'Operator actions are disabled on this deployment'
    case 409:
      return 'A run is already in progress'
    case 429: {
      const wait = retryAfterSeconds(e)
      return wait
        ? `Too soon after the last heavy run: try again in ${formatWait(wait)}`
        : 'Too soon after the last heavy run: try again later'
    }
    default:
      return null
  }
}

export function useApi() {
  const config = useRuntimeConfig()
  const baseURL = config.public.apiBase as string
  const operator = useOperator()

  async function fetchApi<T>(path: string, options?: Parameters<typeof $fetch>[1]): Promise<T> {
    const method = ((options?.method as string) || 'GET').toUpperCase()
    const isWrite = method !== 'GET' && method !== 'HEAD'
    console.log(`[api] ${method} ${path}`, options?.query ?? '')
    if (isWrite && !PUBLIC_WRITES.has(path) && !operator.isOperator.value) {
      // Defence in depth: the buttons are hidden and the store refuses too, but no
      // visitor request may ever reach a gated route from this client.
      console.warn(`[api] ${method} ${path} — refused: operator mode is locked`)
      throw Object.assign(new Error('Operator mode is locked'), {
        operatorMessage: 'Operator mode is locked: unlock it with ?operator',
      })
    }
    const headers = isWrite
      ? { ...(options?.headers as Record<string, string> | undefined), ...operator.authHeaders() }
      : options?.headers
    try {
      const result = await $fetch<T>(path, { baseURL, ...options, headers })
      console.log(`[api] ${method} ${path} — OK`)
      return result
    } catch (e) {
      console.error(`[api] ${method} ${path} — FAILED`, e)
      const status = statusOf(e)
      if (isWrite && !PUBLIC_WRITES.has(path) && status != null) {
        if (status === 401 || status === 403) operator.onRejected(status)
        const msg = operatorErrorMessage(e)
        if (msg && e && typeof e === 'object') {
          try {
            (e as ApiError).operatorMessage = msg
          } catch { /* frozen error: callers fall back to operatorErrorMessage() */ }
        }
      }
      throw e
    }
  }

  function buildFilterQuery(filters?: RecommendationFilters): Record<string, unknown> {
    const query: Record<string, unknown> = {}
    if (!filters) return query
    if (filters.min_year != null) query.min_year = filters.min_year
    if (filters.max_year != null) query.max_year = filters.max_year
    if (filters.genres?.length) query.genres = filters.genres
    if (filters.exclude_genres?.length) query.exclude_genres = filters.exclude_genres
    if (filters.languages?.length) query.languages = filters.languages
    if (filters.exclude_languages?.length) query.exclude_languages = filters.exclude_languages
    if (filters.min_imdb_rating != null) query.min_imdb_rating = filters.min_imdb_rating
    if (filters.min_runtime != null) query.min_runtime = filters.min_runtime
    if (filters.max_runtime != null) query.max_runtime = filters.max_runtime
    if (filters.min_predicted_score != null) query.min_predicted_score = filters.min_predicted_score
    if (filters.top_n_movies != null) query.top_n_movies = filters.top_n_movies
    if (filters.top_n_series != null) query.top_n_series = filters.top_n_series
    if (filters.top_n_anime != null) query.top_n_anime = filters.top_n_anime
    if (filters.min_vote_count != null) query.min_vote_count = filters.min_vote_count
    return query
  }

  function getRecommendations(filters?: RecommendationFilters, retrain = false, imdbUrl?: string) {
    const query: Record<string, unknown> = { ...buildFilterQuery(filters), retrain }
    if (imdbUrl) {
      query.imdb_url = imdbUrl
    }
    return fetchApi<RecommendationResponse>('/recommendations', { method: 'POST', query })
  }

  function startRecommendations(filters?: RecommendationFilters, retrain = false, imdbUrl?: string, force = false) {
    const query: Record<string, unknown> = { ...buildFilterQuery(filters), retrain }
    if (imdbUrl) {
      query.imdb_url = imdbUrl
    }
    if (force) {
      query.force = true
    }
    return fetchApi<{ status: string, started_at: string }>('/recommendations/start', { method: 'POST', query })
  }

  async function uploadWatchlist(file: File): Promise<WatchlistUploadResult> {
    const formData = new FormData()
    formData.append('file', file)
    return fetchApi<WatchlistUploadResult>('/upload-watchlist', {
      method: 'POST',
      body: formData,
    })
  }

  function filterRecommendations(filters?: RecommendationFilters) {
    const query = buildFilterQuery(filters)
    return fetchApi<RecommendationResponse>('/recommendations/filter', { method: 'POST', query })
  }

  function dismissTitle(imdbId: string) {
    return fetchApi<DismissResponse>(`/dismiss/${imdbId}`, { method: 'POST' })
  }

  function restoreTitle(imdbId: string) {
    return fetchApi<DismissResponse>(`/dismiss/${imdbId}`, { method: 'DELETE' })
  }

  function getDismissedList() {
    return fetchApi<DismissedListResponse>('/dismissed')
  }

  function addToWatchlist(imdbId: string) {
    return fetchApi<WatchlistResponse>(`/watchlist/${imdbId}`, { method: 'POST' })
  }

  function removeFromWatchlist(imdbId: string) {
    return fetchApi<WatchlistResponse>(`/watchlist/${imdbId}`, { method: 'DELETE' })
  }

  function getWatchlist() {
    return fetchApi<WatchlistListResponse>('/watchlist')
  }

  function getTitleMedia(imdbId: string) {
    return fetchApi<TitleMedia>(`/title/${imdbId}/media`)
  }

  // T3.13: Feedback
  function recordFeedback(imdbId: string, kind: FeedbackKind) {
    return fetchApi<FeedbackEntry>(`/feedback/${imdbId}`, {
      method: 'POST',
      body: { kind },
    })
  }

  function clearFeedback(imdbId: string) {
    return fetchApi<{ imdb_id: string; action: string }>(`/feedback/${imdbId}`, {
      method: 'DELETE',
    })
  }

  function listFeedback() {
    return fetchApi<FeedbackListResponse>('/feedback')
  }

  // T3.14: Taste profile
  function getProfile() {
    return fetchApi<TasteProfileResponse>('/profile')
  }

  function downloadDatasets() {
    return fetchApi<{ status: string }>('/download-datasets', { method: 'POST' })
  }

  function getStatus() {
    return fetchApi<PipelineStatus>('/status')
  }

  function searchTitles(query: string, limit = 20) {
    return fetchApi<TitleSearchResult[]>('/search', { query: { q: query, limit } })
  }

  function searchPeople(q: string): Promise<PersonSearchResult[]> {
    if (q.length < 2) return Promise.resolve([])
    return fetchApi<PersonSearchResult[]>('/people/search', { query: { q } })
  }

  function getTitlesByPerson(
    nameId: string,
    filters: Record<string, unknown> = {},
  ): Promise<PersonTitlesResponse> {
    return fetchApi<PersonTitlesResponse>(`/people/${nameId}`, { query: filters })
  }

  function getSimilarTitles(
    imdbId: string,
    filters?: RecommendationFilters,
    topN = 50,
    seen?: boolean | null,
  ) {
    const query: Record<string, unknown> = { ...buildFilterQuery(filters), top_n: topN }
    if (seen != null) query.seen = seen
    return fetchApi<SimilarResponse>(`/similar/${imdbId}`, { query })
  }

  return {
    getRecommendations,
    startRecommendations,
    filterRecommendations,
    uploadWatchlist,
    dismissTitle,
    restoreTitle,
    getDismissedList,
    downloadDatasets,
    getStatus,
    searchTitles,
    getSimilarTitles,
    searchPeople,
    getTitlesByPerson,
    addToWatchlist,
    removeFromWatchlist,
    getWatchlist,
    getTitleMedia,
    // T3.13
    recordFeedback,
    clearFeedback,
    listFeedback,
    // T3.14
    getProfile,
  }
}
