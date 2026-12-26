import { ref, computed } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import type { RecommendationResponse } from '../types'

// Stub the Nuxt auto-imports the store uses, then load the store dynamically so the
// stubs are in place first (a static import would be hoisted above them).
const mockApi = {
  filterRecommendations: vi.fn(),
  startRecommendations: vi.fn(),
  getStatus: vi.fn(),
}
const operator = { isOperator: ref(false) }
vi.stubGlobal('ref', ref)
vi.stubGlobal('computed', computed)
vi.stubGlobal('useApi', () => mockApi)
vi.stubGlobal('useOperator', () => operator)

type StoreModule = typeof import('./recommendations')
type FiltersModule = typeof import('./filters')
let useRecommendationsStore: StoreModule['useRecommendationsStore']
let useFiltersStore: FiltersModule['useFiltersStore']

beforeAll(async () => {
  ({ useRecommendationsStore } = await import('./recommendations'))
  ;({ useFiltersStore } = await import('./filters'))
})

function makeFakeResponse(overrides: Partial<RecommendationResponse> = {}): RecommendationResponse {
  return {
    movies: [
      { title: 'Movie A', title_type: 'movie', year: 2020, genres: ['Action'], predicted_score: 8, imdb_rating: 7.5, explanation: [], actors: [], director: null, similar_to: [], language: null, imdb_id: 'tt0000001', imdb_url: null, num_votes: 0 },
    ],
    series: [
      { title: 'Series B', title_type: 'tvSeries', year: 2021, genres: ['Drama'], predicted_score: 7, imdb_rating: 8, explanation: [], actors: [], director: null, similar_to: [], language: null, imdb_id: 'tt0000002', imdb_url: null, num_votes: 0 },
    ],
    anime: [],
    model_accuracy: 0.85,
    ...overrides,
  }
}

// What $fetch throws for an HTTP error status.
function httpError(status: number, headers: Record<string, string> = {}, detail?: string) {
  return Object.assign(new Error(`HTTP ${status}`), {
    status,
    statusCode: status,
    data: detail ? { detail } : undefined,
    response: { status, headers: new Headers(headers) },
  })
}

const idleStatus = { pipeline_running: false, pipeline_error: null, pipeline_step: null, pipeline_step_label: null }

describe('useRecommendationsStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    operator.isOperator.value = false
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  describe('initial state', () => {
    it('starts with no data, not initialized and loading false', () => {
      const store = useRecommendationsStore()
      expect(store.data).toBeNull()
      expect(store.initialized).toBe(false)
      expect(store.notGenerated).toBe(false)
      expect(store.loading).toBe(false)
      expect(store.error).toBeNull()
      expect(store.tab).toBe('movies')
      expect(store.pipelineReady).toBe(false)
      expect(store.lastOperation).toBeNull()
    })
  })

  describe('currentList', () => {
    it('returns empty array when data is null', () => {
      const store = useRecommendationsStore()
      expect(store.currentList).toEqual([])
    })

    it('returns movies when tab is movies', () => {
      const store = useRecommendationsStore()
      const resp = makeFakeResponse()
      store.data = resp
      store.tab = 'movies'
      expect(store.currentList).toEqual(resp.movies)
    })

    it('returns series when tab is series', () => {
      const store = useRecommendationsStore()
      const resp = makeFakeResponse()
      store.data = resp
      store.tab = 'series'
      expect(store.currentList).toEqual(resp.series)
    })

    it('returns anime when tab is anime', () => {
      const store = useRecommendationsStore()
      store.data = makeFakeResponse()
      store.tab = 'anime'
      expect(store.currentList).toEqual([])
    })

    it('sorts Best Match by rank, not by the predicted rating alone', () => {
      const store = useRecommendationsStore()
      const [movie] = makeFakeResponse().movies
      const obscure = { ...movie!, title: 'Obscure', predicted_score: 9.5, rank_score: 7.1 }
      const likely = { ...movie!, title: 'Likely', predicted_score: 8.4, rank_score: 8.2 }
      // A response from before the rank existed has none, and falls back to the rating.
      const unranked = { ...movie!, title: 'Unranked', predicted_score: 7.9, rank_score: null }
      store.data = makeFakeResponse({ movies: [obscure, unranked, likely] })
      expect(store.currentList.map(m => m.title)).toEqual(['Likely', 'Unranked', 'Obscure'])
    })
  })

  describe('loadOrGenerate (first load)', () => {
    it('stays uninitialized while the first read is in flight, then stores the data', async () => {
      const resp = makeFakeResponse()
      let answer!: (r: RecommendationResponse) => void
      mockApi.filterRecommendations.mockReturnValue(new Promise((resolve) => { answer = resolve }))

      const store = useRecommendationsStore()
      const pending = store.loadOrGenerate()
      expect(store.initialized).toBe(false)
      expect(store.loading).toBe(true)

      answer(resp)
      await pending
      expect(store.initialized).toBe(true)
      expect(store.data).toEqual(resp)
      expect(store.pipelineReady).toBe(true)
      expect(store.lastOperation).toBe('filter')
      expect(store.loading).toBe(false)
    })

    it('passes filters from the filters store to the read', async () => {
      mockApi.filterRecommendations.mockResolvedValue(makeFakeResponse())
      useFiltersStore().minYear = 2015

      await useRecommendationsStore().loadOrGenerate()

      expect(mockApi.filterRecommendations.mock.calls[0]![0]).toMatchObject({ min_year: 2015 })
    })

    it('on a 409 marks the deployment not generated and never starts a run (visitor)', async () => {
      mockApi.filterRecommendations.mockRejectedValue(httpError(409, {}, 'No scored results available.'))

      const store = useRecommendationsStore()
      await store.loadOrGenerate()

      expect(store.initialized).toBe(true)
      expect(store.notGenerated).toBe(true)
      expect(store.pipelineReady).toBe(false)
      expect(store.error).toBeNull()
      expect(mockApi.startRecommendations).not.toHaveBeenCalled()
    })

    it('on a 409 does not start a run for the operator either (no fallback)', async () => {
      operator.isOperator.value = true
      mockApi.filterRecommendations.mockRejectedValue(httpError(409))

      const store = useRecommendationsStore()
      await store.loadOrGenerate()

      expect(store.notGenerated).toBe(true)
      expect(mockApi.startRecommendations).not.toHaveBeenCalled()
    })

    it('on another failure sets the error and still initializes', async () => {
      mockApi.filterRecommendations.mockRejectedValue({ data: { detail: 'Backend unavailable' } })

      const store = useRecommendationsStore()
      await store.loadOrGenerate()

      expect(store.initialized).toBe(true)
      expect(store.error).toBe('Backend unavailable')
      expect(store.notGenerated).toBe(false)
      expect(mockApi.startRecommendations).not.toHaveBeenCalled()
    })
  })

  describe('generate / rescrape (operator gate)', () => {
    it('a visitor generate() sends no request at all', async () => {
      const store = useRecommendationsStore()
      await store.generate(true, 'https://www.imdb.com/user/ur0/ratings/', true)

      expect(mockApi.startRecommendations).not.toHaveBeenCalled()
      expect(mockApi.getStatus).not.toHaveBeenCalled()
      expect(mockApi.filterRecommendations).not.toHaveBeenCalled()
      expect(store.loading).toBe(false)
    })

    it('a visitor rescrape() sends no request at all', async () => {
      const store = useRecommendationsStore()
      store.savedImdbUrl = 'https://www.imdb.com/user/ur0/ratings/'
      await store.rescrape()

      expect(mockApi.startRecommendations).not.toHaveBeenCalled()
      expect(mockApi.filterRecommendations).not.toHaveBeenCalled()
    })

    it('the operator starts a run, polls /status and reads the results', async () => {
      vi.useFakeTimers()
      operator.isOperator.value = true
      const resp = makeFakeResponse()
      mockApi.startRecommendations.mockResolvedValue({ status: 'started' })
      mockApi.getStatus.mockResolvedValue(idleStatus)
      mockApi.filterRecommendations.mockResolvedValue(resp)
      useFiltersStore().minYear = 2015

      const store = useRecommendationsStore()
      const run = store.generate(true)
      await vi.advanceTimersByTimeAsync(2000)
      await run

      expect(mockApi.startRecommendations).toHaveBeenCalledOnce()
      expect(mockApi.startRecommendations.mock.calls[0]![0]).toMatchObject({ min_year: 2015 })
      expect(mockApi.startRecommendations.mock.calls[0]![1]).toBe(true)
      expect(store.data).toEqual(resp)
      expect(store.lastOperation).toBe('generate')
      expect(store.pipelineReady).toBe(true)
      expect(store.error).toBeNull()
    })

    it('a 409 on start attaches to the run in progress', async () => {
      vi.useFakeTimers()
      operator.isOperator.value = true
      mockApi.startRecommendations.mockRejectedValue(httpError(409))
      mockApi.getStatus.mockResolvedValue(idleStatus)
      mockApi.filterRecommendations.mockResolvedValue(makeFakeResponse())

      const store = useRecommendationsStore()
      const run = store.generate()
      await vi.advanceTimersByTimeAsync(2000)
      await run

      expect(mockApi.getStatus).toHaveBeenCalled()
      expect(store.data).not.toBeNull()
      expect(store.error).toBeNull()
    })

    it('a 429 shows the Retry-After wait', async () => {
      operator.isOperator.value = true
      mockApi.startRecommendations.mockRejectedValue(httpError(429, { 'Retry-After': '120' }))

      const store = useRecommendationsStore()
      await store.generate(true)

      expect(store.error).toContain('120 s')
      expect(store.error).toContain('2 min')
      expect(mockApi.getStatus).not.toHaveBeenCalled()
      expect(store.loading).toBe(false)
    })

    it('a 403 says operator actions are disabled', async () => {
      operator.isOperator.value = true
      mockApi.startRecommendations.mockRejectedValue(httpError(403, {}, 'operator actions are disabled on this deployment'))

      const store = useRecommendationsStore()
      await store.generate()

      expect(store.error).toBe('Operator actions are disabled on this deployment')
    })

    it('a 401 asks for the token again', async () => {
      operator.isOperator.value = true
      mockApi.startRecommendations.mockRejectedValue(httpError(401))

      const store = useRecommendationsStore()
      await store.generate()

      expect(store.error).toMatch(/token was rejected/)
    })

    it('uses the detail of any other failure', async () => {
      operator.isOperator.value = true
      mockApi.startRecommendations.mockRejectedValue({ data: { detail: 'No watchlist found' } })

      const store = useRecommendationsStore()
      await store.generate()

      expect(store.error).toBe('No watchlist found')
      expect(store.data).toBeNull()
      expect(store.loading).toBe(false)
    })

    it('uses the fallback message when there is no detail or message', async () => {
      operator.isOperator.value = true
      mockApi.startRecommendations.mockRejectedValue({})

      const store = useRecommendationsStore()
      await store.generate()

      expect(store.error).toBe('Failed to generate recommendations')
    })
  })

  describe('applyFilters', () => {
    it('reads with the filters even when the pipeline is not marked ready, never starting a run', async () => {
      const resp = makeFakeResponse()
      mockApi.filterRecommendations.mockResolvedValue(resp)

      const store = useRecommendationsStore()
      expect(store.pipelineReady).toBe(false)
      await store.applyFilters()

      expect(mockApi.filterRecommendations).toHaveBeenCalledOnce()
      expect(mockApi.startRecommendations).not.toHaveBeenCalled()
      expect(store.data).toEqual(resp)
      expect(store.lastOperation).toBe('filter')
    })

    it('on a 409 marks not generated instead of falling back to generate()', async () => {
      operator.isOperator.value = true
      mockApi.filterRecommendations.mockRejectedValue(httpError(409))

      const store = useRecommendationsStore()
      store.pipelineReady = true
      await store.applyFilters()

      expect(mockApi.startRecommendations).not.toHaveBeenCalled()
      expect(store.notGenerated).toBe(true)
      expect(store.pipelineReady).toBe(false)
      expect(store.error).toBeNull()
    })

    it('sets the error on any other failure', async () => {
      mockApi.filterRecommendations.mockRejectedValue({ data: { detail: 'Internal server error' } })

      const store = useRecommendationsStore()
      store.pipelineReady = true
      await store.applyFilters()

      expect(store.error).toBe('Internal server error')
    })
  })

  describe('handleDismissed', () => {
    it('removes the title from all categories', () => {
      const store = useRecommendationsStore()
      store.data = makeFakeResponse()

      store.handleDismissed('tt0000001')
      expect(store.data!.movies).toEqual([])
      expect(store.data!.series).toHaveLength(1) // unaffected
    })

    it('is a no-op when data is null', () => {
      const store = useRecommendationsStore()
      store.handleDismissed('tt0000001') // should not throw
      expect(store.data).toBeNull()
    })
  })

  describe('clearError', () => {
    it('clears the error', async () => {
      mockApi.filterRecommendations.mockRejectedValue({ message: 'fail' })

      const store = useRecommendationsStore()
      await store.loadOrGenerate()
      expect(store.error).toBeTruthy()

      store.clearError()
      expect(store.error).toBeNull()
    })
  })
})
