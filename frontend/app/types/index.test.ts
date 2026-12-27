import { describe, it, expect } from 'vitest'
import { toPersonCardItem } from './index'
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
