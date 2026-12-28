export type ContentTab = 'movies' | 'series' | 'anime'

export type SortOption = 'score' | 'imdb_rating' | 'year_desc' | 'year_asc' | 'votes' | 'title'

export const CONTENT_TABS: ContentTab[] = ['movies', 'series', 'anime']

export interface ApiError {
  status?: number
  statusCode?: number
  /** For a value the server does not take (422) a list of what is wrong, otherwise a text */
  data?: { detail?: string | { loc?: (string | number)[], msg: string }[] }
  message?: string
  response?: { status?: number, headers?: { get?: (name: string) => string | null } }
  /** Set by useApi on a failed operator-gated call (401/403/409/429) or a locked-mode refusal */
  operatorMessage?: string
}

export interface SimilarToRef {
  imdb_id: string
  title: string
  title_type: string
  year: number | null
  user_rating?: number | null
  reasons?: string[]
}

export interface Recommendation {
  title: string
  title_type: string
  year: number | null
  genres: string[]
  predicted_score: number
  /** What "Best Match" sorts by: the expected rating, weighed by how likely a pick is */
  rank_score?: number | null
  imdb_rating: number | null
  explanation: string[]
  actors: string[]
  director: string | null
  similar_to: SimilarToRef[]
  language: string | null
  imdb_id: string | null
  imdb_url: string | null
  num_votes: number
}

export interface RecommendationResponse {
  movies: Recommendation[]
  series: Recommendation[]
  anime: Recommendation[]
  model_accuracy: number | null
}

export interface RecommendationFilters {
  min_year?: number | null
  max_year?: number | null
  genres?: string[] | null
  exclude_genres?: string[] | null
  languages?: string[] | null
  exclude_languages?: string[] | null
  min_imdb_rating?: number | null
  min_runtime?: number | null
  max_runtime?: number | null
  min_predicted_score?: number | null
  top_n_movies?: number | null
  top_n_series?: number | null
  top_n_anime?: number | null
  min_vote_count?: number | null
}

export interface DismissResponse {
  imdb_id: string
  action: string
}

export interface DismissedTitle {
  imdb_id: string
  title: string | null
  year: number | null
  title_type: string | null
  genres: string[]
  imdb_url: string | null
}

export interface DismissedListResponse {
  dismissed_ids: string[]
  dismissed_titles: DismissedTitle[]
  count: number
}

export interface WatchlistResponse {
  imdb_id: string
  action: string
}

export interface WatchlistedTitle {
  imdb_id: string
  title: string | null
  year: number | null
  title_type: string | null
  genres: string[]
  director: string | null
  actors: string[]
  imdb_rating: number | null
  predicted_score: number | null
  imdb_url: string | null
}

export interface WatchlistListResponse {
  watchlist_ids: string[]
  watchlist_titles: WatchlistedTitle[]
  count: number
}

export interface CastMember {
  name: string
  character: string | null
  profile_url: string | null
}

export interface TitleMedia {
  imdb_id: string
  trailer_url: string | null
  poster_url: string | null
  backdrop_url: string | null
  overview: string | null
  cast: CastMember[]
  available: boolean
}

export interface TitleSearchResult {
  imdb_id: string
  title: string
  year: number | null
  title_type: string
  is_rated: boolean
}

export interface SimilarTitle {
  title: string
  title_type: string
  year: number | null
  genres: string[]
  imdb_rating: number | null
  predicted_score: number | null
  similarity_score: number
  similarity_explanation: string[]
  actors: string[]
  director: string | null
  language: string | null
  imdb_id: string | null
  imdb_url: string | null
  num_votes: number
  country_code: string | null
  is_rated: boolean
}

export interface SimilarResponse {
  seed_title: string
  seed_imdb_id: string
  results: SimilarTitle[]
  total_candidates: number
}

export interface PersonSearchResult {
  name_id: string
  name: string
  primary_profession: string | null
  title_count: number
}

export interface PersonTitleResult {
  imdb_id: string
  work?: string // the same for the entries that IMDb has of one work, see onePerWork
  title: string
  year: number | null
  title_type: string
  imdb_rating: number | null
  num_votes: number | null
  runtime_mins: number | null
  genres: string[]
  predicted_score: number
  language: string | null
  languages: string[]
  roles: string[]
  is_rated: boolean
}

export interface PersonTitlesResponse {
  name_id: string
  name: string
  primary_profession: string | null
  total: number
  results: PersonTitleResult[]
}

// T3.13: Feedback (thumbs up/down/not interested)
export type FeedbackKind = 'up' | 'down' | 'not_interested'

export interface FeedbackEntry {
  imdb_id: string
  kind: FeedbackKind
  at: string
}

export interface FeedbackListResponse {
  entries: FeedbackEntry[]
  count: number
}

// T3.14: Taste profile

export interface TasteGenreStat {
  name: string
  mean_rating: number
  count: number
}

export interface TastePersonStat {
  name: string
  mean_rating: number
  count: number
}

export interface TasteDecadeStat {
  decade: number
  mean_rating: number
  count: number
}

export interface TasteLanguageStat {
  language: string
  count: number
}

export interface TasteRuntimeBucket {
  label: string
  count: number
}

export interface TasteHealth {
  trained_at: string | null
  objective: string | null
  ndcg_at_k: number | null
  map_at_k: number | null
  spearman: number | null
  /** The same for the plain IMDb rating: the number to beat */
  imdb_spearman?: number | null
  feature_count: number | null
  best_params: Record<string, unknown>
}

export interface TasteProfileResponse {
  rated_count: number
  rating_distribution: Record<string, number>
  top_genres: TasteGenreStat[]
  top_directors: TastePersonStat[]
  top_actors: TastePersonStat[]
  top_writers: TastePersonStat[]
  top_composers: TastePersonStat[]
  top_cinematographers: TastePersonStat[]
  decade_distribution: TasteDecadeStat[]
  language_distribution: TasteLanguageStat[]
  runtime_histogram: TasteRuntimeBucket[]
  health: TasteHealth
}

/** What POST /upload-watchlist saved: ratings in the file, and titles that were not known as seen */
export interface WatchlistUploadResult {
  message: string
  rated_titles: number
  newly_excluded: number
}

/** The most recent run when it did not get as far as new results (error null: the server restarted) */
export interface UnfinishedRun {
  started_at: string
  retrain: boolean
  step: number | null
  step_label: string | null
  error: string | null
}

export interface PipelineStatus {
  rated_titles_count: number
  candidates_count: number
  model_trained: boolean
  last_run: string | null
  datasets_ready: boolean
  datasets_downloading: boolean
  watchlist_ready: boolean
  scored_db_ready: boolean
  pipeline_running: boolean
  pipeline_step: number | null
  pipeline_step_label: string | null
  pipeline_error: string | null
  /** Null after a server restart, also when a run was going on */
  pipeline_started_at: string | null
  /** What the finished run did; 'unchanged' means the results that were there, 'refused' that the address was no good */
  pipeline_result?: 'trained' | 'scored' | 'unchanged' | 'refused' | null
  unfinished_run?: UnfinishedRun | null
  /** Whether operator actions are enabled on this deployment; absent on backends that predate the gate */
  operator_enabled?: boolean
  /** Whether everyone may start runs and change things here, without an operator token */
  open_to_everyone?: boolean
}

/** Shared interface for items displayed in RecommendationCard */
export interface CardDisplayItem {
  title: string
  title_type: string
  year: number | null
  genres: string[]
  imdb_rating: number | null
  actors: string[]
  director: string | null
  language: string | null
  imdb_id: string | null
  imdb_url: string | null
  num_votes: number
  // Display fields — different per source
  display_score: number        // predicted_score or similarity_score
  display_explanations: string[] // explanation or similarity_explanation
  similar_to?: SimilarToRef[]  // only for Recommendation
  score_label?: string         // e.g. "★ 8.2" or "87% match"
  score_color?: string         // e.g. "success" or "info"
  extra_badges?: Array<{ label: string; color: string }>  // e.g. "Seen" chip
  roles?: string[]             // only for PersonTitleResult
}

export function toCardItem(rec: Recommendation): CardDisplayItem {
  return {
    ...rec,
    display_score: rec.predicted_score,
    display_explanations: rec.explanation,
    similar_to: rec.similar_to,
    score_label: `★ ${rec.predicted_score.toFixed(1)}`,
    score_color: rec.predicted_score >= 8 ? 'success' : rec.predicted_score >= 7 ? 'warning' : 'error',
    extra_badges: [],
  }
}

/**
 * IMDb lists some works twice. One title of each stays: the one whose ID the work has, if it is
 * there, otherwise the first.
 */
export function onePerWork(titles: PersonTitleResult[]): PersonTitleResult[] {
  const ids = new Set(titles.map(t => t.imdb_id))
  const works = new Set<string>()
  return titles.filter(({ imdb_id, work = imdb_id }) => {
    const stays = !works.has(work) && (work === imdb_id || !ids.has(work))
    if (stays) works.add(work)
    return stays
  })
}

export function toPersonCardItem(person: PersonTitleResult): CardDisplayItem {
  return {
    title: person.title,
    title_type: person.title_type,
    year: person.year,
    genres: person.genres,
    imdb_rating: person.imdb_rating,
    actors: [],
    director: null,
    // Not from `languages`: those are all the languages it was released in
    language: person.language ?? null,
    imdb_id: person.imdb_id,
    imdb_url: `https://www.imdb.com/title/${person.imdb_id}`,
    num_votes: person.num_votes ?? 0,
    display_score: person.predicted_score,
    display_explanations: [],
    score_label: `★ ${person.predicted_score.toFixed(1)}`,
    score_color: person.predicted_score >= 8 ? 'success' : person.predicted_score >= 7 ? 'warning' : 'error',
    extra_badges: person.is_rated ? [{ label: 'Seen', color: 'success' }] : [],
    roles: person.roles,
  }
}

export function toSimilarCardItem(sim: SimilarTitle): CardDisplayItem {
  const score = sim.predicted_score ?? sim.imdb_rating ?? 0
  const pct = Math.round(sim.similarity_score * 100)
  return {
    ...sim,
    display_score: score,
    display_explanations: sim.similarity_explanation,
    score_label: `${pct}% match`,
    score_color: pct >= 50 ? 'success' : pct >= 30 ? 'warning' : 'default',
    extra_badges: sim.is_rated ? [{ label: 'Seen', color: 'success' }] : [],
  }
}
