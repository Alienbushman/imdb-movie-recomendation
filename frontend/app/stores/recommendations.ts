import { defineStore } from 'pinia'
import type { RecommendationResponse, ContentTab, ApiError, SortOption } from '../types'
import { CONTENT_TABS } from '../types'
import { useFiltersStore } from './filters'
import { operatorErrorMessage } from '../composables/useApi'

export const useRecommendationsStore = defineStore('recommendations', () => {
  const filtersStore = useFiltersStore()
  const api = useApi()
  const operator = useOperator()

  const data = ref<RecommendationResponse | null>(null)
  // false until the first loadOrGenerate() settles (data, 409 or error). Until then the
  // page shows a loading state, never "Showing 0" or an empty state (SSR included).
  const initialized = ref(false)
  // The backend answered 409 to a read: nothing has been generated on this deployment yet.
  const notGenerated = ref(false)
  const loading = ref(false)
  const error = ref<string | null>(null)
  const tab = ref<ContentTab>('movies')
  // pipelineReady: the backend has scored results to filter (a read or a run succeeded).
  // Reset when a read answers 409. Nothing falls back to generate() any more: a run is
  // only ever started by an explicit operator action, never by a read.
  const pipelineReady = ref(false)
  const lastOperation = ref<'filter' | 'generate' | null>(null)
  // Last IMDB ratings URL used with generate(). Persisted so the Rescrape button
  // can re-fetch without the user re-entering the URL after a refresh or partial run.
  const savedImdbUrl = ref<string>('')

  // Progress reporting while a generate() call is running. Populated by polling
  // GET /status; cleared when the pipeline finishes (success or error).
  const generateProgress = ref<{ step: number | null, label: string | null } | null>(null)

  const sortBy = ref<Record<ContentTab, SortOption>>({
    movies: 'score',
    series: 'score',
    anime: 'score',
  })

  const currentList = computed(() => {
    if (!data.value) return []
    const list = [...(data.value[tab.value] || [])]
    const sort = sortBy.value[tab.value]
    switch (sort) {
      case 'imdb_rating':
        return list.sort((a, b) => (b.imdb_rating ?? -1) - (a.imdb_rating ?? -1))
      case 'year_desc':
        return list.sort((a, b) => (b.year ?? -1) - (a.year ?? -1))
      case 'year_asc':
        return list.sort((a, b) => (a.year ?? 9999) - (b.year ?? 9999))
      case 'votes':
        return list.sort((a, b) => b.num_votes - a.num_votes)
      case 'title':
        return list.sort((a, b) => a.title.localeCompare(b.title))
      default: // 'score'
        return list.sort((a, b) => (b.rank_score ?? b.predicted_score) - (a.rank_score ?? a.predicted_score))
    }
  })

  function extractErrorMessage(e: unknown, fallback: string): string {
    const err = e as ApiError
    return err.data?.detail || err.message || fallback
  }

  // Gated calls (401/403/409/429, or a locked-mode refusal) get a plain-language message.
  function describeError(e: unknown, fallback: string): string {
    return operatorErrorMessage(e) || extractErrorMessage(e, fallback)
  }

  // A read answered 409: nothing generated yet. A visitor must not start a run for it.
  function markNotGenerated() {
    pipelineReady.value = false
    notGenerated.value = true
  }

  // Poll /status until the background pipeline finishes, then fetch results.
  // Tolerates transient status-poll failures (network blips, 502/504 on the proxy,
  // backend restart) by retrying — the pipeline itself runs on a backend daemon
  // thread and continues regardless of the frontend's connection state.
  async function waitForPipelineAndFetch() {
    const POLL_INTERVAL_MS = 1500
    let consecutiveFailures = 0
    const WARN_AFTER_FAILURES = 3  // show a reconnecting note after ~5s of flakes
    while (true) {
      await new Promise(resolve => setTimeout(resolve, POLL_INTERVAL_MS))
      try {
        const status = await api.getStatus()
        consecutiveFailures = 0
        if (status.pipeline_running) {
          generateProgress.value = {
            step: status.pipeline_step,
            label: status.pipeline_step_label,
          }
          continue
        }
        if (status.pipeline_error) {
          throw new Error(status.pipeline_error)
        }
        break
      } catch (e: unknown) {
        // Only bail if it's an error from the pipeline itself (already thrown above).
        // Transient /status failures get retried forever — the backend keeps running.
        if (e instanceof Error && !(e as ApiError).status) {
          // Pipeline-reported error — re-throw.
          throw e
        }
        consecutiveFailures++
        console.warn(`[recommendations] status poll failed (attempt ${consecutiveFailures})`, e)
        if (consecutiveFailures >= WARN_AFTER_FAILURES) {
          generateProgress.value = {
            step: generateProgress.value?.step ?? null,
            label: 'Reconnecting to server…',
          }
        }
        // keep polling indefinitely
      }
    }

    data.value = await api.filterRecommendations(filtersStore.buildFilters())
    pipelineReady.value = true
    notGenerated.value = false
    lastOperation.value = 'generate'
    console.log('[recommendations] waitForPipelineAndFetch — OK |', data.value.movies.length, 'movies,', data.value.series.length, 'series,', data.value.anime.length, 'anime')
  }

  async function generate(retrain = false, imdbUrl?: string, force = false) {
    if (!operator.isOperator.value) {
      // Visitors never start runs: return before any request (the API would 401/403 anyway).
      console.log('[recommendations] generate — operator mode locked, no request')
      return
    }
    console.log('[recommendations] generate — retrain:', retrain, '| force:', force, '| pipelineReady:', pipelineReady.value)
    if (loading.value) {
      console.log('[recommendations] generate — already running, ignoring duplicate call')
      return
    }
    if (imdbUrl) {
      savedImdbUrl.value = imdbUrl
    }
    loading.value = true
    error.value = null
    generateProgress.value = { step: 1, label: 'Starting…' }
    try {
      try {
        await api.startRecommendations(filtersStore.buildFilters(), retrain, imdbUrl, force)
      } catch (e: unknown) {
        const err = e as ApiError
        // 409 = a pipeline is already running (e.g. after a page refresh mid-run).
        // Attach to it by polling instead of surfacing an error.
        if ((err.status ?? err.statusCode) !== 409) {
          throw e
        }
        console.log('[recommendations] generate — pipeline already running, attaching to it')
        generateProgress.value = { step: null, label: 'A run is already in progress: following it…' }
      }
      await waitForPipelineAndFetch()
    } catch (e: unknown) {
      error.value = describeError(e, 'Failed to generate recommendations')
      console.error('[recommendations] generate — FAILED:', error.value)
    } finally {
      loading.value = false
      generateProgress.value = null
    }
  }

  // Force-refetch the IMDB ratings from the saved URL and re-run the pipeline.
  // Bypasses the scored-cache shortcut via force=true so a partial/failed prior
  // scrape can't leave us stuck serving cached scores.
  async function rescrape() {
    if (!operator.isOperator.value) {
      console.log('[recommendations] rescrape — operator mode locked, no request')
      return
    }
    console.log('[recommendations] rescrape — savedImdbUrl:', savedImdbUrl.value)
    if (!savedImdbUrl.value) {
      error.value = 'No IMDB URL saved — enter one in Data Source first.'
      return
    }
    return generate(false, savedImdbUrl.value, true)
  }

  // Attach to a pipeline run that's already in progress (e.g. started in a prior
  // tab or before a page refresh). Just polls for progress and fetches results
  // when done — does NOT kick off a new run.
  async function attachToRunningPipeline() {
    console.log('[recommendations] attachToRunningPipeline — attaching to in-flight run')
    if (loading.value) return
    loading.value = true
    error.value = null
    generateProgress.value = { step: 1, label: 'Continuing…' }
    try {
      await waitForPipelineAndFetch()
    } catch (e: unknown) {
      error.value = extractErrorMessage(e, 'Failed to generate recommendations')
      console.error('[recommendations] attachToRunningPipeline — FAILED:', error.value)
    } finally {
      loading.value = false
      generateProgress.value = null
    }
  }

  // Re-query the last run's scores with the current filters (POST /recommendations/filter,
  // the public read path). Never starts a run: a 409 means nothing is generated yet.
  async function applyFilters() {
    console.log('[recommendations] applyFilters — pipelineReady:', pipelineReady.value)
    loading.value = true
    error.value = null
    try {
      data.value = await api.filterRecommendations(filtersStore.buildFilters())
      pipelineReady.value = true
      notGenerated.value = false
      lastOperation.value = 'filter'
      console.log('[recommendations] applyFilters — OK |', data.value.movies.length, 'movies,', data.value.series.length, 'series,', data.value.anime.length, 'anime')
    } catch (e: unknown) {
      const err = e as ApiError
      if ((err.status ?? err.statusCode) === 409) {
        console.log('[recommendations] applyFilters — 409: nothing generated yet')
        markNotGenerated()
      } else {
        error.value = extractErrorMessage(e, 'Failed to filter recommendations')
        console.error('[recommendations] applyFilters — FAILED:', error.value)
      }
    } finally {
      loading.value = false
    }
  }

  // First load of the page. Despite the name (kept: callers and checks use it) it only
  // reads: a 409 shows "being prepared", and only the operator can start a run.
  async function loadOrGenerate() {
    console.log('[recommendations] loadOrGenerate — reading cached scores')
    loading.value = true
    error.value = null
    try {
      data.value = await api.filterRecommendations(filtersStore.buildFilters())
      pipelineReady.value = true
      notGenerated.value = false
      lastOperation.value = 'filter'
      console.log('[recommendations] loadOrGenerate — OK')
    } catch (e: unknown) {
      const err = e as ApiError
      if ((err.status ?? err.statusCode) === 409) {
        console.log('[recommendations] loadOrGenerate — 409: nothing generated yet')
        markNotGenerated()
      } else {
        error.value = extractErrorMessage(e, 'Failed to load recommendations')
        console.error('[recommendations] loadOrGenerate — FAILED:', error.value)
      }
    } finally {
      loading.value = false
      initialized.value = true
    }
  }

  function handleDismissed(imdbId: string) {
    console.log('[recommendations] handleDismissed:', imdbId)
    if (!data.value) return
    for (const cat of CONTENT_TABS) {
      data.value[cat] = data.value[cat].filter(r => r.imdb_id !== imdbId)
    }
  }

  function clearError() {
    error.value = null
  }

  return {
    data,
    initialized,
    notGenerated,
    loading,
    error,
    tab,
    sortBy,
    pipelineReady,
    lastOperation,
    generateProgress,
    savedImdbUrl,
    currentList,
    generate,
    rescrape,
    attachToRunningPipeline,
    loadOrGenerate,
    applyFilters,
    handleDismissed,
    clearError,
  }
}, {
  persist: {
    pick: ['pipelineReady', 'lastOperation', 'sortBy', 'savedImdbUrl'],
  },
})
