from typing import Literal

from pydantic import BaseModel, Field


class RatedTitle(BaseModel):
    """A title from the user's IMDB export with their personal rating."""

    imdb_id: str
    title: str
    original_title: str
    title_type: str
    user_rating: int
    date_rated: str
    imdb_rating: float
    runtime_mins: int | None
    year: int
    genres: list[str]
    num_votes: int
    release_date: str
    directors: list[str]
    url: str
    language: str | None = None
    writers: list[str] = []


class CandidateTitle(BaseModel):
    """A title from IMDB datasets that the user hasn't rated."""

    imdb_id: str
    title: str
    original_title: str
    title_type: str
    imdb_rating: float
    runtime_mins: int | None = None
    year: int | None = None
    genres: list[str]
    num_votes: int = 0
    directors: list[str] = []
    actors: list[str] = []
    language: str | None = None
    languages: list[str] = []
    country_code: str | None = None
    writers: list[str] = []
    composers: list[str] = []
    cinematographers: list[str] = []
    is_anime: bool = False
    keywords: list[str] = Field(
        default=[],
        description="TMDB keyword tags, e.g. 'time travel'. Empty if TMDB unavailable.",
    )
    # What the lists are ordered by, set when the catalogue is scored. Not a dataset
    # fact, so it stays out of the candidate cache.
    rank_score: float | None = Field(default=None, exclude=True)
    # The language model's rating that went into the score, if any (docs/second_opinion.md).
    second_opinion: float | None = Field(default=None, exclude=True)


class TasteProfile(BaseModel):
    """Aggregated taste signals derived from the user's rated titles."""

    director_avg: dict[str, float] = Field(
        default={},
        description="Director name → average user rating across their titles.",
    )
    actor_avg: dict[str, float] = Field(
        default={},
        description="Actor name → average user rating across their titles.",
    )
    genre_avg: dict[str, float] = Field(
        default={},
        description="Genre name → average user rating across titles in that genre.",
    )
    writer_avg: dict[str, float] = Field(
        default={},
        description="Writer name → average user rating across their titles.",
    )
    composer_avg: dict[str, float] = Field(
        default={},
        description="Composer name → average user rating across their titles.",
    )
    cinematographer_avg: dict[str, float] = Field(
        default={},
        description="Cinematographer name → average user rating across their titles.",
    )
    genre_pairs: list[str] = Field(
        default=[],
        description="Top genre interaction pairs derived from user's watchlist.",
    )


class FeatureVector(BaseModel):
    """Engineered features ready for model input."""

    imdb_id: str | None = None
    title: str
    title_type: str
    imdb_rating: float
    runtime_mins: float
    year: int
    num_votes: int
    genre_flags: dict[str, int]
    director_encoded: int | None = None
    decade: int = 2000
    rating_vote_ratio: float = 0.0
    is_anime: bool = False
    director_taste_score: float = 0.0
    has_known_director: bool = False
    actor_taste_score: float = 0.0
    has_known_actor: bool = False
    # Subtask 1: Genre affinity scores
    genre_affinity: dict[str, float] = {}
    # Subtask 2: Director/actor count + mean
    director_taste_count: int = 0
    director_taste_mean: float = 0.0
    actor_taste_count: int = 0
    actor_taste_mean: float = 0.0
    # Subtask 3: Language features
    language_flags: dict[str, int] = {}
    # Subtask 4: Writer taste features
    writer_taste_score: float = 0.0
    has_known_writer: bool = False
    writer_taste_count: int = 0
    writer_taste_mean: float = 0.0
    # Subtask 5: Title type features
    type_flags: dict[str, int] = {}
    # Subtask 6: Genre interaction pairs
    genre_pair_flags: dict[str, int] = {}
    # Subtask 7: Popularity tier, title age, log votes
    popularity_tier: int = 0
    title_age: int = 0
    log_votes: float = 0.0
    # Subtask 8: Composer/cinematographer taste features
    composer_taste_score: float = 0.0
    has_known_composer: bool = False
    cinematographer_taste_score: float = 0.0
    has_known_cinematographer: bool = False
    # Subtask 9: TMDB keyword features.
    # T2.10: keyword_affinity_score defaults to NaN so LGB learns "missing" as
    # a separate signal instead of treating it as "no keywords found = bad".
    keyword_affinity_score: float = float("nan")
    has_known_keywords: bool = False  # stays binary 0/1
    keyword_overlap_count: int = 0  # stays integer count (0 is meaningful)
    # Subtask 10: OMDb critic score features.
    # T2.10: zero-fill replaced with NaN — "no critic score" should not look
    # like "score of 0" to the tree splits.
    rt_score: float = float("nan")
    metacritic_score: float = float("nan")
    imdb_rt_gap: float = float("nan")
    imdb_metacritic_gap: float = float("nan")


class TitleSearchResult(BaseModel):
    """Lightweight title info for search autocomplete."""

    imdb_id: str
    title: str
    year: int | None = None
    title_type: str
    is_rated: bool = Field(
        default=False,
        description="True if this title is in the user's rated watchlist.",
    )


class SimilarToRef(BaseModel):
    """Reference to a rated title cited in a recommendation's `similar_to` list.

    Carries enough metadata for the frontend to navigate directly to the
    `/similar` page for that title (imdb_id is required by `/similar/{imdb_id}`).
    """

    imdb_id: str
    title: str
    title_type: str
    year: int | None = None
    user_rating: int | None = Field(
        default=None,
        description="User's personal rating (1-10) for this rated title.",
    )
    reasons: list[str] = Field(
        default=[],
        description=(
            "Why this rated title is cited as similar — e.g. "
            "['Same director: Christopher Nolan', '3 shared genres']."
        ),
    )


class PersonSearchResult(BaseModel):
    """Lightweight person info for search autocomplete."""

    name_id: str
    name: str
    primary_profession: str | None = None
    title_count: int = Field(description="Number of scored titles featuring this person.")


class PersonTitleResult(BaseModel):
    """A scored title from the Browse by Person results."""

    imdb_id: str
    work: str = Field(
        description="Titles with the same value are entries that IMDB has of one work. Show one "
        "of them, if possible the one whose ID this is."
    )
    title: str
    year: int | None = None
    title_type: str
    imdb_rating: float | None = None
    num_votes: int | None = None
    runtime_mins: int | None = None
    genres: list[str] = []
    predicted_score: float
    explanation: list[str] = []
    similar_to: list[SimilarToRef] = []
    language: str | None = Field(
        default=None,
        description="The language the title was made in, where known.",
    )
    languages: list[str] = Field(
        default=[],
        description="Languages the title was released in, by name, as far as known.",
    )
    roles: list[str] = Field(
        description="The roles this person played on the title (e.g. ['director', 'writer'])."
    )
    is_rated: bool = Field(
        default=False,
        description="True if the user rated this title or another entry that IMDB has of it.",
    )


class PersonTitlesResponse(BaseModel):
    """Response from the titles-by-person endpoint."""

    name_id: str
    name: str
    primary_profession: str | None = None
    total: int = Field(
        description="Total matching titles before limit is applied. A work counts once."
    )
    results: list[PersonTitleResult]


class SimilarTitle(BaseModel):
    """A title similar to the seed, with similarity details."""

    title: str
    title_type: str
    year: int | None = None
    genres: list[str] = []
    imdb_rating: float | None = None
    predicted_score: float | None = None
    similarity_score: float = Field(
        description="Content-based similarity score in [0.0, 1.0].",
    )
    similarity_explanation: list[str] = Field(
        default=[],
        description="Human-readable reasons why this title is similar to the seed.",
    )
    actors: list[str] = []
    director: str | None = None
    language: str | None = None
    imdb_id: str | None = None
    imdb_url: str | None = None
    num_votes: int = 0
    country_code: str | None = None
    is_rated: bool = False


class SimilarResponse(BaseModel):
    """Response from the find-similar endpoint."""

    seed_title: str
    seed_imdb_id: str
    results: list[SimilarTitle]
    total_candidates: int = Field(
        description="How many candidates were considered before top-N.",
    )


class Recommendation(BaseModel):
    """A single title recommendation with score and explanation."""

    title: str = Field(
        description="Primary English title of the recommended title.",
        examples=["Inception"],
    )
    title_type: str = Field(
        description="IMDB title type: `movie`, `tvSeries`, `tvMiniSeries`, or `tvMovie`.",
        examples=["movie"],
    )
    year: int | None = Field(
        description="Release year (or first air year for series).",
        examples=[2010],
    )
    genres: list[str] = Field(
        description="List of IMDB genre tags for this title.",
        examples=[["Action", "Sci-Fi", "Thriller"]],
    )
    predicted_score: float = Field(
        description=(
            "Predicted rating on a 1–10 scale, based on the LightGBM taste model "
            "trained on your personal IMDB ratings. Higher is better."
        ),
        examples=[8.7],
        ge=1.0,
        le=10.0,
    )
    rank_score: float | None = Field(
        default=None,
        description=(
            "What the lists are ordered by: the expected rating (a second opinion counted "
            "on the taste model's level), weighed by how likely you are to pick the title."
        ),
        examples=[8.4],
    )
    imdb_rating: float | None = Field(
        description="Community average rating on IMDB (1–10).",
        examples=[8.8],
    )
    explanation: list[str] = Field(
        description=(
            "Human-readable reasons why this title was recommended. "
            "Derived from the model's top feature importances."
        ),
        examples=[["Strong match on Sci-Fi genre preference", "High IMDb rating (8.8)"]],
    )
    actors: list[str] = Field(
        default=[],
        description="Top 3 billed actors for this title.",
        examples=[["Leonardo DiCaprio", "Joseph Gordon-Levitt", "Elliot Page"]],
    )
    director: str | None = Field(
        default=None,
        description="Director of this title.",
        examples=["Christopher Nolan"],
    )
    similar_to: list[SimilarToRef] = Field(
        default=[],
        description=(
            "Up to 3 titles from your ratings that are similar to this recommendation. "
            "Each ref carries `imdb_id` so the frontend can deep-link to `/similar/{imdb_id}`."
        ),
        examples=[
            [
                {
                    "imdb_id": "tt0816692",
                    "title": "Interstellar",
                    "title_type": "movie",
                    "year": 2014,
                },
            ]
        ],
    )
    imdb_id: str | None = Field(
        default=None,
        description="IMDB title identifier (tconst), e.g. `tt1375666`.",
        examples=["tt1375666"],
    )
    language: str | None = Field(
        default=None,
        description="Original language of the title (e.g. 'English', 'Japanese').",
        examples=["English"],
    )
    imdb_url: str | None = Field(
        default=None,
        description="Direct link to the title's IMDB page.",
        examples=["https://www.imdb.com/title/tt1375666"],
    )
    num_votes: int = Field(
        default=0,
        description="Number of IMDB user votes for this title.",
        examples=[2000000],
    )
    country_code: str | None = Field(
        default=None,
        description="Country of origin code (e.g. 'US', 'JP').",
        examples=["US"],
    )


class RecommendationResponse(BaseModel):
    """Full recommendation response grouped by category."""

    movies: list[Recommendation] = Field(
        default=[],
        description="Movie recommendations, best first (see `rank_score`).",
    )
    series: list[Recommendation] = Field(
        default=[],
        description="Ranked TV series / mini-series recommendations.",
    )
    anime: list[Recommendation] = Field(
        default=[],
        description="Anime recommendations (Japanese animation), best first.",
    )
    model_accuracy: float | None = Field(
        default=None,
        description=(
            "Mean Absolute Error of the taste model on the held-out test split of your "
            "rated titles. A lower value means predictions are closer to your actual ratings. "
            "`null` when a previously saved model was loaded without retraining."
        ),
        examples=[1.557],
    )


class UnfinishedRun(BaseModel):
    """The most recent pipeline run, when it did not get as far as new results."""

    started_at: str = Field(description="ISO 8601 UTC timestamp of the start.")
    retrain: bool = Field(description="Whether the run was started to train the model.")
    step: int | None = Field(description="The step (1-4) it had reached.")
    step_label: str | None = Field(description="Human-readable label of that step.")
    error: str | None = Field(
        description="Why it failed; null when it was cut off because the server restarted."
    )


class PipelineStatus(BaseModel):
    """Snapshot of the current pipeline state."""

    rated_titles_count: int = Field(
        description="Number of titles loaded from your IMDB export.",
        examples=[2141],
    )
    candidates_count: int = Field(
        description="Number of unseen candidate titles loaded from the IMDB datasets.",
        examples=[11677],
    )
    model_trained: bool = Field(
        description="Whether a taste model is currently loaded in memory.",
        examples=[True],
    )
    last_run: str | None = Field(
        default=None,
        description=(
            "ISO 8601 UTC timestamp of the end of the most recent complete pipeline run, "
            "also if the server has restarted since."
        ),
        examples=["2026-04-05T14:23:00+00:00"],
    )
    datasets_ready: bool = Field(
        default=False,
        description="Whether all required IMDB dataset files are present on disk.",
    )
    datasets_downloading: bool = Field(
        default=False,
        description="Whether dataset files are currently being downloaded in the background.",
    )
    watchlist_ready: bool = Field(
        default=False,
        description="Whether data/watchlist.csv exists and is non-empty.",
    )
    scored_db_ready: bool = Field(
        default=False,
        description="Whether the scored candidates database has rows (fast-path available).",
    )
    pipeline_running: bool = Field(
        default=False,
        description="Whether a pipeline run is currently executing in the background.",
    )
    pipeline_step: int | None = Field(
        default=None,
        description="Current pipeline step number (1-4) when running; null otherwise.",
        examples=[2],
    )
    pipeline_step_label: str | None = Field(
        default=None,
        description="Human-readable label for the current pipeline step.",
        examples=["Loading IMDB dataset candidates…"],
    )
    pipeline_error: str | None = Field(
        default=None,
        description="Error message from the most recent pipeline run, if it failed.",
    )
    pipeline_started_at: str | None = Field(
        default=None,
        description=(
            "ISO 8601 timestamp when the current/most-recent pipeline run began. "
            "Null after a restart, also if one was going on when the server stopped."
        ),
    )
    pipeline_result: Literal["trained", "scored", "unchanged", "refused"] | None = Field(
        default=None,
        description=(
            "What the most recent run since the server started has done: trained the model "
            "and scored every title, scored them with the model there was, or nothing, "
            "because results existed and none of retrain, force and imdb_url was asked for "
            "(unchanged), or because imdb_url leads to no ratings or to another person's "
            "(refused). Null while the run is going on, when it failed and after a restart."
        ),
    )
    unfinished_run: UnfinishedRun | None = Field(
        default=None,
        description=(
            "The most recent run if it failed or was cut off, kept across restarts until "
            "another run completes. The results are then still those of the run before it. "
            "A run that ended as unchanged or refused does not count, and nor does one that "
            "could not get the ratings from imdb_url."
        ),
    )
    operator_enabled: bool = Field(
        default=False,
        description=(
            "Whether operator actions are enabled on this deployment (an operator token "
            "is configured). Says nothing about the token itself."
        ),
    )
    open_to_everyone: bool = Field(
        default=False,
        description=(
            "Whether everyone may start runs, upload ratings and change the lists here, "
            "without an operator token."
        ),
    )


class DatasetDownloadResponse(BaseModel):
    """Response from the dataset download endpoint."""

    status: str = Field(
        description="Human-readable result of the download operation.",
        examples=["Datasets ready."],
    )


# --- Feature 1: Runtime Filtering ---


class RecommendationFilters(BaseModel):
    """Optional runtime filters applied on top of config-based defaults."""

    min_year: int | None = Field(
        default=None,
        description="Exclude titles released before this year.",
        examples=[2000],
    )
    max_year: int | None = Field(
        default=None,
        description="Exclude titles released after this year.",
        examples=[2024],
    )
    genres: list[str] | None = Field(
        default=None,
        description="Only include titles matching at least one of these genres.",
        examples=[["Action", "Sci-Fi"]],
    )
    exclude_genres: list[str] | None = Field(
        default=None,
        description="Exclude titles matching any of these genres.",
        examples=[["Horror", "Romance"]],
    )
    languages: list[str] | None = Field(
        default=None,
        description="Only include titles in one of these languages.",
        examples=[["English", "French"]],
    )
    exclude_languages: list[str] | None = Field(
        default=None,
        description="Exclude titles in any of these languages.",
        examples=[["Hindi", "Korean"]],
    )
    min_imdb_rating: float | None = Field(
        default=None,
        description="Minimum community IMDB rating.",
        ge=0.0,
        le=10.0,
        examples=[7.0],
    )
    max_runtime: int | None = Field(
        default=None,
        description="Maximum runtime in minutes.",
        ge=0,
        examples=[180],
    )
    min_runtime: int | None = Field(
        default=None,
        description="Minimum runtime in minutes.",
        ge=0,
        examples=[60],
    )
    keywords: list[str] | None = Field(
        default=None,
        description=(
            "Only include titles whose TMDB keywords contain ANY of these tags. "
            "Case-insensitive substring match."
        ),
        examples=[["dystopia", "time travel"]],
    )
    exclude_keywords: list[str] | None = Field(
        default=None,
        description="Exclude titles whose TMDB keywords match any of these tags.",
        examples=[["sequel", "remake"]],
    )
    min_predicted_score: float | None = Field(
        default=None,
        description="Override the config min_predicted_score threshold.",
        ge=1.0,
        le=10.0,
        examples=[7.5],
    )
    top_n_movies: int | None = Field(
        default=None,
        description="Override number of movie recommendations to return (default: config value).",
        ge=0,
        le=100,
    )
    top_n_series: int | None = Field(
        default=None,
        description="Override number of series recommendations to return (default: config value).",
        ge=0,
        le=100,
    )
    top_n_anime: int | None = Field(
        default=None,
        description="Override number of anime recommendations to return (default: config value).",
        ge=0,
        le=100,
    )
    min_vote_count: int | None = Field(
        default=None,
        description="Override the minimum IMDB vote count for candidates (default: config value).",
        ge=0,
        examples=[10000],
    )
    country_code: str | None = Field(
        default=None,
        description="Only include titles from this country (e.g. 'US', 'JP'). Case-insensitive.",
        examples=["US"],
    )


# --- Feature 2: Dismiss Recommendations ---


class DismissResponse(BaseModel):
    """Response from dismiss/restore operations."""

    imdb_id: str = Field(
        description="The IMDB title identifier.",
        examples=["tt1375666"],
    )
    action: str = Field(
        description="Action performed: 'dismissed' or 'restored'.",
        examples=["dismissed"],
    )


class DismissedTitle(BaseModel):
    """Metadata for a dismissed title."""

    imdb_id: str
    title: str | None = None
    year: int | None = None
    title_type: str | None = None
    genres: list[str] = []
    imdb_url: str | None = None


class DismissedListResponse(BaseModel):
    """List of all dismissed IMDB IDs."""

    dismissed_ids: list[str] = Field(
        default=[],
        description="IMDB IDs that have been dismissed.",
    )
    dismissed_titles: list[DismissedTitle] = Field(
        default=[],
        description="Dismissed titles with metadata (when available).",
    )
    count: int = Field(
        description="Total number of dismissed titles.",
        examples=[5],
    )


# --- Feature 3: Personal Watchlist (save for later) ---


class WatchlistResponse(BaseModel):
    """Response from watchlist add/remove operations."""

    imdb_id: str
    action: str = Field(
        description="Action performed: 'added' or 'removed'.",
        examples=["added"],
    )


class WatchlistedTitle(BaseModel):
    """A title saved to the personal watchlist."""

    imdb_id: str
    title: str | None = None
    year: int | None = None
    title_type: str | None = None
    genres: list[str] = []
    director: str | None = None
    actors: list[str] = []
    imdb_rating: float | None = None
    predicted_score: float | None = None
    imdb_url: str | None = None


class WatchlistListResponse(BaseModel):
    """All titles in the personal watchlist."""

    watchlist_ids: list[str] = []
    watchlist_titles: list[WatchlistedTitle] = []
    count: int


# --- Feature 4 / 8: Title media (trailers + cast images) ---


class CastMember(BaseModel):
    """Single cast or crew entry with optional TMDB profile image."""

    name: str
    character: str | None = None
    profile_url: str | None = None


class TitleMedia(BaseModel):
    """Trailer URL, backdrop, poster, and cast images for a title."""

    imdb_id: str
    trailer_url: str | None = None
    poster_url: str | None = None
    backdrop_url: str | None = None
    overview: str | None = None
    cast: list[CastMember] = []
    available: bool = Field(
        default=False,
        description="True if TMDB metadata was successfully fetched.",
    )


# --- T3.13: Feedback (thumbs up/down/not interested) -----------------------


FEEDBACK_KIND_VALUES = ("up", "down", "not_interested")


class FeedbackPayload(BaseModel):
    """POST body for /feedback/{imdb_id}."""

    kind: str = Field(
        description="One of 'up' | 'down' | 'not_interested'.",
        examples=["up"],
    )


class FeedbackEntry(BaseModel):
    """Persisted feedback record returned to the UI."""

    imdb_id: str
    kind: str
    at: str = Field(description="ISO 8601 timestamp the feedback was recorded.")


class FeedbackListResponse(BaseModel):
    """All feedback records keyed by imdb_id."""

    entries: list[FeedbackEntry] = []
    count: int = 0


# --- T3.14: Taste profile ---------------------------------------------------


class TasteGenreStat(BaseModel):
    name: str
    mean_rating: float
    count: int


class TastePersonStat(BaseModel):
    name: str
    mean_rating: float
    count: int


class TasteDecadeStat(BaseModel):
    decade: int
    mean_rating: float
    count: int


class TasteLanguageStat(BaseModel):
    language: str
    count: int


class TasteRuntimeBucket(BaseModel):
    label: str
    count: int


class TasteHealth(BaseModel):
    """Model freshness/health snapshot shown as a footer on the profile page."""

    trained_at: str | None = None
    objective: str | None = None
    ndcg_at_k: float | None = None
    map_at_k: float | None = None
    spearman: float | None = None
    imdb_spearman: float | None = Field(
        default=None, description="The same for the plain IMDb rating: the number to beat."
    )
    feature_count: int | None = None
    best_params: dict = Field(default_factory=dict)


class TasteProfileResponse(BaseModel):
    """Full payload for GET /profile."""

    rated_count: int = 0
    rating_distribution: dict[int, int] = Field(default_factory=dict)
    top_genres: list[TasteGenreStat] = []
    top_directors: list[TastePersonStat] = []
    top_actors: list[TastePersonStat] = []
    top_writers: list[TastePersonStat] = []
    top_composers: list[TastePersonStat] = []
    top_cinematographers: list[TastePersonStat] = []
    decade_distribution: list[TasteDecadeStat] = []
    language_distribution: list[TasteLanguageStat] = []
    runtime_histogram: list[TasteRuntimeBucket] = []
    health: TasteHealth = Field(default_factory=TasteHealth)
