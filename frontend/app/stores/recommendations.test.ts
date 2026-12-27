import { ref, computed } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PipelineStatus, RecommendationResponse, UnfinishedRun } from '../types'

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
type OwnRunModule = typeof import('./ownRun')
let useRecommendationsStore: StoreModule['useRecommendationsStore']
let useFiltersStore: FiltersModule['useFiltersStore']
let useOwnRunStore: OwnRunModule['useOwnRunStore']
let describeUnfinishedRun: StoreModule['describeUnfinishedRun']

beforeAll(async () => {
  ({ useRecommendationsStore, describeUnfinishedRun } = await import('./recommendations'))
  ;({ useFiltersStore } = await import('./filters'))
  ;({ useOwnRunStore } = await import('./ownRun'))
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
function httpError(status: number, headers: Record<string, string> = {}, detail?: string | object[]) {
  return Object.assign(new Error(`HTTP ${status}`), {
    status,
    statusCode: status,
    data: detail ? { detail } : undefined,
    response: { status, headers: new Headers(headers) },
  })
}

const STARTED = '2026-12-27T10:00:00+00:00'

// What /status says after a run that scored every title with the model there was.
const idleStatus: Partial<PipelineStatus> = {
  pipeline_running: false, pipeline_error: null, pipeline_step: null, pipeline_step_label: null,
  pipeline_started_at: STARTED, pipeline_result: 'scored', last_run: '2026-12-27T10:12:00+00:00', unfinished_run: null,
}
const runningStatus: Partial<PipelineStatus> = {
  ...idleStatus, pipeline_running: true, pipeline_step: 3, pipeline_step_label: 'Training taste model…',
  pipeline_result: null, last_run: '2026-09-19T08:00:00+00:00',
}
const cutOffRun: UnfinishedRun = { started_at: STARTED, retrain: true, step: 3, step_label: 'Training taste model…', error: null }
// After a restart the server knows of no run, except from the record it left on disk.
const restartedStatus: Partial<PipelineStatus> = {
  ...runningStatus, pipeline_running: false, pipeline_step: null, pipeline_step_label: null,
  pipeline_started_at: null, unfinished_run: cutOffRun,
}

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
      mockApi.startRecommendations.mockResolvedValue({ status: 'started', started_at: STARTED })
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

    // Somebody else's run is going on when we want to start ours, and it ends like this.
    async function turnedAway(end: Partial<PipelineStatus>, ...wanted: [boolean?, string?, boolean?]) {
      vi.useFakeTimers()
      operator.isOperator.value = true
      mockApi.startRecommendations.mockRejectedValue(httpError(409, {}, 'A pipeline run is already in progress.'))
      mockApi.getStatus.mockResolvedValue(end)
      mockApi.filterRecommendations.mockResolvedValue(makeFakeResponse())

      const store = useRecommendationsStore()
      const run = store.generate(...wanted)
      await vi.advanceTimersByTimeAsync(2000)
      await run

      expect(mockApi.getStatus).toHaveBeenCalled()
      expect(store.data).toEqual(makeFakeResponse())
      expect(store.loading).toBe(false)
      return store
    }
    const ADDRESS = 'https://www.imdb.com/user/ur0/ratings/'

    it('a 409 on start attaches to the run in progress', async () => {
      const store = await turnedAway(idleStatus)
      expect(store.error).toBeNull()
      expect(store.lastOperation).toBe('generate')
    })

    it.each<[string, Partial<PipelineStatus>, [boolean?, string?, boolean?]]>([
      ['training, and the other run trained nothing', idleStatus, [true]],
      ['training, and the other run failed', { ...idleStatus, pipeline_result: null, pipeline_error: 'Out of disk space.' }, [true]],
      ['the ratings from an address', { ...idleStatus, pipeline_result: 'trained' }, [true, ADDRESS]],
      ['all titles scored again', idleStatus, [false, undefined, true]],
    ])('a 409 says that no second run was started if we wanted %s', async (_, end, wanted) => {
      const store = await turnedAway(end, ...wanted)
      expect(store.error).toMatch(/^A run was going on already, so no second one was started\./)
      expect(useOwnRunStore().untold).toBe(store.error)
      expect(store.savedImdbUrl).toBe(wanted[1] ?? '')
    })

    it('a 409 is no loss if we wanted training and the other run has trained', async () => {
      const store = await turnedAway({ ...idleStatus, pipeline_result: 'trained' }, true)
      expect(store.error).toBeNull()
      expect(store.lastOperation).toBe('train')
    })

    it('a 400 explains what is wrong with the address, which is not sent again', async () => {
      operator.isOperator.value = true
      mockApi.startRecommendations.mockRejectedValue(httpError(400, {}, 'No valid IMDB user ID found in: \'me\'.'))

      const store = useRecommendationsStore()
      await store.generate(true, 'me')

      expect(store.error).toMatch(/^No valid IMDB user ID found in: 'me'\. The address is no longer saved/)
      expect(store.savedImdbUrl).toBe('')
      expect(mockApi.getStatus).not.toHaveBeenCalled()
      expect(store.loading).toBe(false)
    })

    it('a 429 shows the Retry-After wait and changes nothing else', async () => {
      operator.isOperator.value = true
      mockApi.startRecommendations.mockRejectedValue(httpError(429, { 'Retry-After': '120' }))

      const store = useRecommendationsStore()
      store.unfinishedRun = cutOffRun
      store.lastOperation = 'filter'
      await store.generate(true)

      expect(store.error).toContain('120 s')
      expect(store.error).toContain('2 min')
      expect(useOwnRunStore().untold).toBe(store.error)
      expect(mockApi.getStatus).not.toHaveBeenCalled()
      expect(store.loading).toBe(false)
      expect(store.unfinishedRun).toEqual(cutOffRun)
      expect(store.lastOperation).toBe('filter')
    })

    it('a 422 names each value the server does not take', async () => {
      operator.isOperator.value = true
      mockApi.startRecommendations.mockRejectedValue(httpError(422, {}, [
        { type: 'less_than_equal', loc: ['query', 'top_n_movies'], msg: 'Input should be less than or equal to 100' },
        { type: 'int_parsing', loc: ['query', 'top_n_anime'], msg: 'Input should be a valid integer' },
      ]))

      const store = useRecommendationsStore()
      await store.generate()

      expect(store.error).toBe('top_n_movies: Input should be less than or equal to 100. top_n_anime: Input should be a valid integer')
      expect(useOwnRunStore().untold).toBe(store.error)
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

  describe('what became of a run', () => {
    // Follow a run whose polls of /status get these answers, an Error meaning no good answer.
    async function follow(
      answers: (Partial<PipelineStatus> | Error)[],
      start: 'generate' | 'attach' = 'generate',
      lists: RecommendationResponse | Error = makeFakeResponse(),
      address?: string,
    ) {
      vi.useFakeTimers()
      vi.spyOn(console, 'warn').mockImplementation(() => {})
      mockApi.startRecommendations.mockResolvedValue({ status: 'started', started_at: STARTED })
      if (lists instanceof Error) mockApi.filterRecommendations.mockRejectedValue(lists)
      else mockApi.filterRecommendations.mockResolvedValue(lists)
      mockApi.getStatus.mockReset()
      for (const a of answers) {
        if (a instanceof Error) mockApi.getStatus.mockRejectedValueOnce(a)
        else mockApi.getStatus.mockResolvedValueOnce(a)
      }
      const store = useRecommendationsStore()
      const run = start === 'generate' ? store.generate(true, address) : store.attachToRunningPipeline(STARTED)
      await vi.advanceTimersByTimeAsync(1500 * answers.length + 100)
      await run
      return store
    }

    it.each([['trained', 'train'], ['scored', 'generate'], ['unchanged', 'filter']] as const)(
      'a run that ends as %s is shown as %s', async (result, operation) => {
        operator.isOperator.value = true
        const store = await follow([runningStatus, { ...idleStatus, pipeline_result: result }])
        expect(store.lastOperation).toBe(operation)
        expect(store.error).toBeNull()
        expect(store.unfinishedRun).toBeNull()
      })

    it('tells the operator that a restart cut the run off', async () => {
      operator.isOperator.value = true
      const store = await follow([runningStatus, httpError(502), restartedStatus])
      expect(store.error).toMatch(/^The training run of .* was cut off in step 3 of 4, because the server restarted\./)
      expect(store.error).toContain('Press Retrain Model to start it again.')
      expect(store.lastOperation).toBeNull()
      expect(store.loading).toBe(false)
      // The server knows it, too: the banner tells it on later visits, and not a second time now.
      expect(store.unfinishedRun).toBeNull()
      expect(useOwnRunStore().$state).toEqual({ startedAt: null, address: '', untold: null })
    })

    it('notices the restart without a record of the run, too', async () => {
      operator.isOperator.value = true
      const store = await follow([runningStatus, { ...restartedStatus, unfinished_run: null }])
      expect(store.error).toMatch(/^The last run was cut off in step 3 of 4/)
      expect(useOwnRunStore().untold).toBe(store.error)
      expect(store.lastOperation).toBeNull()
    })

    it('a restart after the run was completed is no failure', async () => {
      operator.isOperator.value = true
      const store = await follow([
        runningStatus,
        { ...restartedStatus, unfinished_run: null, last_run: '2026-12-27T10:12:00+00:00' },
      ])
      expect(store.error).toBeNull()
      expect(store.data).toEqual(makeFakeResponse())
      expect(store.lastOperation).toBeNull() // the server no longer knows what it did
    })

    // Everyone may start runs on an open deployment, and /status speaks of the latest one.
    const NEXT = '2026-12-27T10:12:01+00:00'
    it.each([
      ['is going on', { ...runningStatus, pipeline_started_at: NEXT, last_run: idleStatus.last_run }],
      ['has failed', { ...idleStatus, pipeline_started_at: NEXT, pipeline_result: null, pipeline_error: 'No ratings found.' }],
    ])('shows our new lists when somebody else\'s run %s by the next poll', async (_, next) => {
      operator.isOperator.value = true
      const store = await follow([runningStatus, next])
      expect(store.error).toBeNull()
      expect(store.data).toEqual(makeFakeResponse())
      expect(store.lastOperation).toBeNull()
      expect(store.loading).toBe(false)
    })

    it('follows somebody else\'s run when ours ended without new lists', async () => {
      operator.isOperator.value = true
      const store = await follow([
        runningStatus,
        { ...runningStatus, pipeline_started_at: NEXT },
        { ...idleStatus, pipeline_started_at: NEXT, pipeline_result: 'trained', last_run: '2026-12-27T10:25:00+00:00' },
      ])
      expect(store.error).toBeNull()
      expect(store.lastOperation).toBe('train')
    })

    // A laptop that was asleep may hear of our run only when somebody has started another one.
    const failure = { ...cutOffRun, step: 1, error: 'Out of disk space.' }
    it.each<[string, Partial<PipelineStatus>]>([
      ['ours before a run that changed nothing', { pipeline_result: 'unchanged', unfinished_run: failure }],
      ['the one after ours', { pipeline_result: null, pipeline_error: failure.error, unfinished_run: { ...failure, started_at: NEXT } }],
    ])('does not mistake whose run failed: %s', async (_, end) => {
      operator.isOperator.value = true
      const store = await follow([runningStatus, { ...idleStatus, last_run: runningStatus.last_run, pipeline_started_at: NEXT, ...end }])
      expect(store.error).toBeNull()
      expect(store.unfinishedRun).toEqual(end.unfinished_run) // the note on the page names its start
      expect(store.lastOperation).toBe('filter')
    })

    describe('a run that was refused', () => {
      const ADDRESS = 'https://www.imdb.com/user/ur0/ratings/'
      const refused = { ...idleStatus, pipeline_result: 'refused', pipeline_error: 'This list looks like another person\'s.' } as const

      it('is explained to whoever started it, and its address is not sent again', async () => {
        operator.isOperator.value = true
        const store = await follow([runningStatus, refused], 'generate', makeFakeResponse(), ADDRESS)
        expect(store.error).toBe('This list looks like another person\'s. The address is no longer saved, so later runs do not use it.')
        expect(store.savedImdbUrl).toBe('')
        expect(store.unfinishedRun).toBeNull()
        expect(store.loading).toBe(false)
        // The message is kept until the page has shown it, and the address is nowhere any more.
        expect(useOwnRunStore().$state).toEqual({ startedAt: null, address: '', untold: store.error })
      })

      it.each(['generate', 'attach'] as const)('leaves an address alone that was entered since (%s)', async (start) => {
        operator.isOperator.value = true
        if (start === 'attach') useOwnRunStore().$patch({ startedAt: STARTED, address: ADDRESS })
        const run = follow([runningStatus, refused], start, makeFakeResponse(), ADDRESS)
        const store = useRecommendationsStore()
        store.savedImdbUrl = `${ADDRESS}?new`
        await run
        expect(store.error).toBe(refused.pipeline_error)
        expect(store.savedImdbUrl).toBe(`${ADDRESS}?new`)
      })

      it.each([['goes on', [runningStatus, refused]], ['is over', [refused]]])(
        'is explained to whoever started it, too, when the page is loaded again while it %s', async (_, answers) => {
          operator.isOperator.value = true
          const own = useOwnRunStore()
          own.$patch({ startedAt: STARTED, address: ADDRESS })
          useRecommendationsStore().savedImdbUrl = ADDRESS
          const store = await follow(answers, 'attach')
          expect(store.error).toMatch(/^This list looks like another person's\. The address is no longer saved/)
          expect(store.savedImdbUrl).toBe('')
          expect(own.$state).toEqual({ startedAt: null, address: '', untold: store.error })
        })

      it('is no news for anybody else', async () => {
        operator.isOperator.value = true
        const store = await follow([runningStatus, refused], 'attach')
        expect(store.error).toBeNull()
        expect(useOwnRunStore().untold).toBeNull()
        expect(store.unfinishedRun).toBeNull()
        expect(store.data).toEqual(makeFakeResponse())
        expect(store.lastOperation).toBe('filter')
      })
    })

    it('what nobody has read yet outlasts somebody else\'s run, but not the next one of ours', async () => {
      operator.isOperator.value = true
      const own = useOwnRunStore()
      own.untold = 'IMDB may be down.'
      await follow([runningStatus, idleStatus], 'attach')
      expect(own.untold).toBe('IMDB may be down.')
      await follow([idleStatus])
      expect(own.untold).toBeNull()
    })

    it('lists that cannot be read after a run say nothing about it', async () => {
      operator.isOperator.value = true
      const store = await follow([idleStatus], 'generate', httpError(503, {}, 'Backend unavailable'))
      expect(store.error).toBe('Backend unavailable')
      expect(store.loading).toBe(false)
      expect(useOwnRunStore().$state).toEqual({ startedAt: null, address: '', untold: null })
    })

    it('a failure keeps the address: it may work the next time', async () => {
      operator.isOperator.value = true
      const failed = { ...idleStatus, pipeline_result: null, pipeline_error: 'IMDB may be down.' }
      const store = await follow([failed], 'generate', makeFakeResponse(), 'https://www.imdb.com/user/ur0/ratings/')
      expect(store.error).toBe('IMDB may be down.')
      expect(store.savedImdbUrl).toBe('https://www.imdb.com/user/ur0/ratings/')
      expect(useOwnRunStore().address).toBe('') // so that emptying the field is enough to remove it
    })

    it('a failure of somebody else\'s run is no error of ours, but known', async () => {
      operator.isOperator.value = true
      const store = await follow([runningStatus, restartedStatus], 'attach')
      expect(store.error).toBeNull()
      expect(store.data).toEqual(makeFakeResponse())
      expect(store.unfinishedRun).toEqual(cutOffRun)
    })

    it('goes on after a poll that never reached a server', async () => {
      operator.isOperator.value = true
      const store = await follow([runningStatus, new TypeError('Failed to fetch'), runningStatus, idleStatus])
      expect(store.error).toBeNull()
      expect(store.lastOperation).toBe('generate')
    })

    it.each([
      ['was cut off', restartedStatus],
      ['failed', { ...idleStatus, pipeline_result: null, pipeline_error: 'Out of disk space.' }],
    ])('a visitor who followed a run that %s just sees the lists', async (_, end) => {
      const store = await follow([runningStatus, end], 'attach')
      expect(store.error).toBeNull()
      expect(store.data).toEqual(makeFakeResponse())
      expect(store.lastOperation).toBe('filter')
    })

    it('a visitor hears that nothing was generated yet if the first run fails', async () => {
      const store = await follow([runningStatus, restartedStatus], 'attach', httpError(409))
      expect(store.error).toBeNull()
      expect(store.notGenerated).toBe(true)
      expect(store.loading).toBe(false)
    })

    it('a run that fails takes the badge of the one before it away', async () => {
      operator.isOperator.value = true
      await follow([{ ...idleStatus, pipeline_result: 'trained' }])
      const store = await follow([runningStatus, restartedStatus])
      expect(store.error).toMatch(/was cut off/)
      expect(store.lastOperation).toBeNull()
    })

    it('a filter changed during a run does not end the following of it', async () => {
      vi.useFakeTimers()
      mockApi.filterRecommendations.mockResolvedValue(makeFakeResponse())
      mockApi.getStatus.mockReset()
      mockApi.getStatus.mockResolvedValueOnce(runningStatus).mockResolvedValueOnce(idleStatus)
      const store = useRecommendationsStore()
      const run = store.attachToRunningPipeline(STARTED)
      await vi.advanceTimersByTimeAsync(1600)
      await store.applyFilters()
      expect(store.loading).toBe(true)
      expect(store.generateProgress?.step).toBe(3)
      await vi.advanceTimersByTimeAsync(1500)
      await run
      expect(store.loading).toBe(false)
      expect(store.lastOperation).toBe('generate')
    })

    it('a failed run shows its error, with what the server has noted about it', async () => {
      operator.isOperator.value = true
      const failed = { ...cutOffRun, step: 2, error: 'Out of disk space.' }
      const store = await follow([{ ...idleStatus, pipeline_result: null, pipeline_error: failed.error, unfinished_run: failed }])
      expect(store.error).toMatch(/^The training run of .+ failed in step 2 of 4: Out of disk space\. The lists have not changed\.$/)
      expect(store.unfinishedRun).toBeNull()
      expect(useOwnRunStore().untold).toBeNull()
      expect(mockApi.filterRecommendations).not.toHaveBeenCalled()
    })

    it.each<[string, Partial<PipelineStatus>, RegExp]>([
      ['could not get the ratings', { ...idleStatus, pipeline_result: null, pipeline_error: 'IMDB may be down.' }, /^IMDB may be down\.$/],
      ['was cut off', restartedStatus, /^The last run was cut off in step 3 of 4/],
    ])('a run that %s is not described by the note about an earlier one', async (_, end, text) => {
      operator.isOperator.value = true
      const earlier = { ...cutOffRun, started_at: '2026-12-26T10:00:00+00:00', step: 2 }
      const store = await follow([runningStatus, { ...end, unfinished_run: earlier }])
      expect(store.error).toMatch(text)
      expect(useOwnRunStore().untold).toBe(store.error)
      expect(store.unfinishedRun).toEqual(earlier)
    })

    it('knows from the status that an earlier run did not finish, unless one is going on', () => {
      const store = useRecommendationsStore()
      store.noteStatus(restartedStatus as PipelineStatus)
      expect(store.unfinishedRun).toEqual(cutOffRun)
      store.noteStatus(runningStatus as PipelineStatus)
      expect(store.unfinishedRun).toBeNull()
      // A server from before this field sends none.
      store.noteStatus({ ...idleStatus, unfinished_run: undefined } as PipelineStatus)
      expect(store.unfinishedRun).toBeNull()
    })

    it('says what failed and that the lists are the same', () => {
      expect(describeUnfinishedRun({ ...cutOffRun, retrain: false, step: 2, error: 'Out of disk space.' }))
        .toMatch(/^The last run of .+ failed in step 2 of 4: Out of disk space\. The lists have not changed\.$/)
      expect(describeUnfinishedRun({ step: null }))
        .toMatch(/^The last run was cut off, because the server restarted\. The lists have not changed\. Please start it again the same way, or retrain the model\./)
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
