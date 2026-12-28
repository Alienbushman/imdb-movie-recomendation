import { describe, it, expect } from 'vitest'
import { onePerWork, toPersonCardItem } from './index'
import type { PersonTitleResult } from './index'

const film: PersonTitleResult = {
  imdb_id: 'tt2338151',
  title: 'PK',
  year: 2014,
  title_type: 'movie',
  imdb_rating: 8.1,
  num_votes: 200000,
  runtime_mins: 153,
  genres: ['Comedy'],
  predicted_score: 7.5,
  language: 'Hindi',
  languages: ['Bulgarian', 'English', 'Hindi'],
  roles: ['director'],
  is_rated: false,
}

describe('toPersonCardItem', () => {
  it('shows the original language, not the first language it was released in', () => {
    expect(toPersonCardItem(film).language).toBe('Hindi')
  })

  it('shows no language if none is known', () => {
    expect(toPersonCardItem({ ...film, language: null }).language).toBeNull()
  })
})

describe('onePerWork', () => {
  const entry = (imdb_id: string, work?: string): PersonTitleResult => ({ ...film, imdb_id, work })
  const left = (...titles: PersonTitleResult[]) => onePerWork(titles).map(t => t.imdb_id)

  it('keeps the entry that gives the work its ID, wherever it stands', () => {
    expect(left(entry('tt2', 'tt1'), entry('tt9', 'tt9'), entry('tt1', 'tt1'))).toEqual(['tt9', 'tt1'])
  })

  it('keeps the first of the others if the filters took that one out', () => {
    expect(left(entry('tt3', 'tt1'), entry('tt2', 'tt1'), entry('tt9', 'tt9'))).toEqual(['tt3', 'tt9'])
  })

  it('keeps every title of a server that does not tell the works', () => {
    expect(left(entry('tt1'), entry('tt2'))).toEqual(['tt1', 'tt2'])
  })
})
