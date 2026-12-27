import { defineStore } from 'pinia'
import type { RecommendationResponse, ContentTab, ApiError, SortOption, PipelineStatus, UnfinishedRun } from '../types'
import { CONTENT_TABS } from '../types'
import { useFiltersStore } from './filters'
import { useOwnRunStore } from './ownRun'
import { operatorErrorMessage } from '../composables/useApi'

/** Where the lists on the page come from: stored results, a run, or a run that trained the model. */
export type LastOperation = 'filter' | 'generate' | 'train'

/** Say which run did not finish, how far it got, and that the lists are the same as before. */
export function describeUnfinishedRun(run: Partial<UnfinishedRun>): string {
  const what = run.retrain ? 'The training run' : 'The last run'
  const started = run.started_at ? new Date(run.started_at) : null
  const when = started && !Number.isNaN(started.getTime())
    ? ` of ${started.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })}`
    : ''
  const where = run.step ? ` in step ${run.step} of 4` : ''
  return run.error
    ? `${what}${when} failed${where}: ${run.error.replace(/[.\s]+$/, '')}. The lists have not changed.`
    : `${what}${when} was cut off${where}, because the server restarted. The lists have not changed. `
      + (run.retrain ? 'Press Retrain Model to start it again.' : 'Please start it again the same way, or retrain the model.')
      + ' If it keeps being cut off, the server may be running out of memory.'
}

// Also true if the run going on is our own, because the answer to its start got lost.
const NOT_STARTED = 'A run was going on already, so no second one was started. If you still want yours, '
  + 'please start it again. If it is too soon for that, the page says how long to wait.'

export const useRecommendationsStore = defineStore('recommendations', () => {
  const filtersStore = useFiltersStore()
  const own = useOwnRunStore()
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
  const lastOperation = ref<LastOperation | null>(null)
  // The most recent run if it failed or was cut off, as /status tells it. It stays until
  // another run completes, so it is also there for whoever opens the page later.
  const unfinishedRun = ref<UnfinishedRun | null>(null)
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
    const detail = err.data?.detail
    if (Array.isArray(detail)) return detail.map(d => `${d.loc?.at(-1)}: ${d.msg}`).join('. ')
    return detail || err.message || fallback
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

  function noteStatus(status: PipelineStatus) {
    unfinishedRun.value = status.pipeline_running ? null : status.unfinished_run ?? null
  }

  // Poll /status until the background pipeline finishes, then fetch results.
  // Tolerates transient status-poll failures (network blips, 502/504 on the proxy,
  // backend restart) by retrying — the pipeline itself runs on a backend daemon
  // thread and continues regardless of the frontend's connection state. Only a restart
  // of the backend ends it, and then /status no longer knows of any run.
  // /status speaks of the latest run, and somebody else may start one after ours. If our own
  // brought nothing, that is an error. Of any other, `unfinishedRun` tells if it is of concern.
  async function waitForPipelineAndFetch() {
    // What the page says about earlier runs is over now. A start that was refused does not get here.
    lastOperation.value = null
    unfinishedRun.value = null
    let status: PipelineStatus
    let followed = own.startedAt // or somebody else's, from the first answer on
    let completed = false // the followed run brought new lists, but /status speaks of another one or of none
    const POLL_INTERVAL_MS = 1500
    let consecutiveFailures = 0
    const WARN_AFTER_FAILURES = 3  // show a reconnecting note after ~5s of flakes
    while (true) {
      await new Promise(resolve => setTimeout(resolve, POLL_INTERVAL_MS))
      try {
        status = await api.getStatus()
      } catch (e: unknown) {
        // No answer says nothing about the run: retry forever, the backend keeps running.
        consecutiveFailures++
        console.warn(`[recommendations] status poll failed (attempt ${consecutiveFailures})`, e)
        if (consecutiveFailures >= WARN_AFTER_FAILURES) {
          generateProgress.value = {
            step: generateProgress.value?.step ?? null,
            label: 'Reconnecting to server…',
          }
        }
        continue
      }
      consecutiveFailures = 0
      completed = !!followed && followed !== status.pipeline_started_at
        && !!status.last_run && status.last_run > followed
      if (completed || !status.pipeline_running) break
      followed = status.pipeline_started_at // a later run, if ours ended without new lists
      generateProgress.value = {
        step: status.pipeline_step,
        label: status.pipeline_step_label,
      }
    }
    noteStatus(status)

    // A server that knows of no run has restarted in the middle of the one we followed.
    const cutOff = !completed && !status.pipeline_started_at
    const failure = completed ? null : status.pipeline_error
    const mine = own.startedAt
    const ours = !!mine && (cutOff || status.pipeline_started_at === mine)
    own.startedAt = null
    const note = status.unfinished_run
    if (ours && note && note.started_at >= mine) { // and not about an earlier run
      error.value = describeUnfinishedRun(note)
      unfinishedRun.value = null // no need to say it twice; on later visits the banner does
      return
    }
    // Nobody else knows of the rest. It is thrown, and so kept until it has been read.
    if (ours && cutOff) throw new Error(describeUnfinishedRun({ step: generateProgress.value?.step }))
    if (ours && failure) throw Object.assign(new Error(failure), { refused: status.pipeline_result === 'refused' })

    try {
      data.value = await api.filterRecommendations(filtersStore.buildFilters())
    } catch (e: unknown) {
      const err = e as ApiError
      if ((err.status ?? err.statusCode) === 409) {
        markNotGenerated() // the first run on this server, and it has failed
      } else {
        // Not thrown, as it says nothing about the run: the next visit reads the lists again.
        error.value = extractErrorMessage(e, 'Failed to load recommendations')
        console.error('[recommendations] waitForPipelineAndFetch — FAILED to read the lists:', error.value)
      }
      return
    }
    pipelineReady.value = true
    notGenerated.value = false
    if (cutOff || failure) {
      lastOperation.value = 'filter'
    } else {
      // Unknown if /status no longer speaks of our run: then there is no badge.
      const operations = { trained: 'train', scored: 'generate', unchanged: 'filter', refused: 'filter' } as const
      lastOperation.value = !completed && status.pipeline_result ? operations[status.pipeline_result] : null
    }
    console.log('[recommendations] waitForPipelineAndFetch — OK |', data.value.movies.length, 'movies,', data.value.series.length, 'series,', data.value.anime.length, 'anime')
  }

  // Why a press on a button brought nothing. The page also tells it later if nobody sees it now.
  function reportFailure(message: string) {
    error.value = message
    own.untold = message
  }

  // A refused address is forgotten, or every later run would send it again. One entered since is not.
  function forgetRefusedAddress(e: unknown): string {
    const err = e as ApiError & { refused?: boolean }
    const refused = err.refused || (err.status ?? err.statusCode) === 400
    if (!refused || !own.address || savedImdbUrl.value !== own.address) return ''
    savedImdbUrl.value = ''
    return ' The address is no longer saved, so later runs do not use it.'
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
    own.$patch({ startedAt: null, address: imdbUrl ?? '', untold: null })
    let turnedAway = false
    try {
      try {
        own.startedAt = (await api.startRecommendations(filtersStore.buildFilters(), retrain, imdbUrl, force)).started_at
      } catch (e: unknown) {
        const err = e as ApiError
        // 409 = a pipeline is already running, on an open deployment maybe somebody else's.
        // Follow it first, so that the page has its lists.
        if ((err.status ?? err.statusCode) !== 409) {
          throw e
        }
        turnedAway = true
        console.log('[recommendations] generate — pipeline already running, attaching to it')
        generateProgress.value = { step: null, label: 'A run is already in progress: following it…' }
      }
      await waitForPipelineAndFetch()
      const wantsMore = retrain || force || !!imdbUrl // than the lists that are there
      const trainedToo = retrain && !imdbUrl && lastOperation.value === 'train'
      if (turnedAway && wantsMore && !trainedToo) throw new Error(NOT_STARTED)
    } catch (e: unknown) {
      reportFailure(describeError(e, 'Failed to generate recommendations') + forgetRefusedAddress(e))
      console.error('[recommendations] generate — FAILED:', error.value)
    } finally {
      own.address = ''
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
  // tab or before a page refresh), or to one of ours that has ended unseen. Just polls
  // for progress and fetches results when done — does NOT kick off a new run.
  async function attachToRunningPipeline(startedAt: string | null) {
    console.log('[recommendations] attachToRunningPipeline — attaching to the run of', startedAt)
    if (loading.value) return
    if (own.startedAt !== startedAt) own.startedAt = null // ours has ended, and /status no longer says how
    loading.value = true
    error.value = null
    generateProgress.value = { step: 1, label: 'Continuing…' }
    try {
      await waitForPipelineAndFetch()
    } catch (e: unknown) {
      reportFailure(extractErrorMessage(e, 'Failed to generate recommendations') + forgetRefusedAddress(e))
      console.error('[recommendations] attachToRunningPipeline — FAILED:', error.value)
    } finally {
      own.address = ''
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
      loading.value = !!generateProgress.value // a run that is being followed goes on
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
    unfinishedRun,
    noteStatus,
    generateProgress,
    savedImdbUrl,
    reportFailure,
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
