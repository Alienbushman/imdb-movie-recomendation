import { ref } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PersonTitleResult } from '../types'

// Stub the Nuxt auto-imports the store uses, then load the store dynamically so the
// stubs are in place first (a static import would be hoisted above them).
vi.stubGlobal('ref', ref)
vi.stubGlobal('useApi', () => ({}))

type StoreModule = typeof import('./person')
let usePersonStore: StoreModule['usePersonStore']

beforeAll(async () => {
  ({ usePersonStore } = await import('./person'))
})

function title(imdb_id: string, work?: string) {
  return { imdb_id, work, roles: ['writer'] } as PersonTitleResult
}

describe('usePersonStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it.each([
    { titles: [title('tt2', 'tt1'), title('tt1', 'tt1'), title('tt3', 'tt3')], left: ['tt3'] },
    { titles: [title('tt2'), title('tt1')], left: ['tt1'] }, // from a server without works
  ])('a dismissed title leaves with the other entry of its work', ({ titles, left }) => {
    const store = usePersonStore()
    store.personResults = {
      name_id: 'nm1', name: 'Somebody', primary_profession: null, total: titles.length, results: titles,
    }
    store.handleDismissed('tt2')
    expect(store.personResults.results.map(t => t.imdb_id)).toEqual(left)
  })
})
