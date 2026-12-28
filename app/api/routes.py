import json
import logging
import re
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Path, Query, Response, UploadFile

from app.core.auth import require_operator
from app.core.config import PROJECT_ROOT, get_settings
from app.models.schemas import (
    FEEDBACK_KIND_VALUES,
    DatasetDownloadResponse,
    DismissedListResponse,
    DismissResponse,
    FeedbackEntry,
    FeedbackListResponse,
    FeedbackPayload,
    PersonSearchResult,
    PersonTitleResult,
    PersonTitlesResponse,
    PipelineStatus,
    Recommendation,
    RecommendationFilters,
    RecommendationResponse,
    SimilarResponse,
    TasteProfileResponse,
    TitleMedia,
    TitleSearchResult,
    WatchlistListResponse,
    WatchlistResponse,
)
from app.services.dismissed import (
    dismiss_title,
    get_dismissed_ids,
    get_dismissed_with_metadata,
    restore_title,
)
from app.services.pipeline import (
    PipelineBusyError,
    PipelineCooldownError,
    ensure_datasets,
    get_pipeline_status,
    get_progress,
    get_recommendations_from_db,
    run_pipeline,
    start_pipeline_async,
)
from app.services.scored_store import (
    get_person,
    has_scored_results,
    query_titles_by_person,
    search_people,
    search_titles,
)
from app.services.scrape import WrongAddressError
from app.services.watchlist import (
    add_to_watchlist,
    get_watchlist_ids,
    get_watchlist_with_metadata,
    remove_from_watchlist,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Every route that writes state or starts heavy work depends on require_operator,
# which lets everyone through where access.open_to_everyone is true
# (see app/core/auth.py and docs/operator.md). POST /recommendations/filter is the
# one non-GET route left public: it is the visitors' read path and only queries
# the scored DB.
_OPERATOR_ONLY = [Depends(require_operator)]
_OPERATOR_RESPONSES: dict[int | str, dict] = {
    401: {"description": "Operator token missing or wrong."},
    403: {"description": "Operator actions are disabled on this deployment."},
}
_RUN_REFUSED_RESPONSES: dict[int | str, dict] = {
    409: {"description": "A pipeline run (sync or async) is already in progress."},
    429: {
        "description": (
            "A retrain, force or imdb_url run was accepted less than "
            "IMDB_RETRAIN_COOLDOWN_S seconds ago; see the Retry-After header."
        ),
    },
}
_NOT_GENERATED_DETAIL = (
    "No scored results available. Recommendations have not been generated yet; "
    "the pipeline has to run first."
)


def _run_refused(e: PipelineBusyError | PipelineCooldownError) -> HTTPException:
    """Map a refused pipeline run to 409 (busy) or 429 with Retry-After (cooldown)."""
    if isinstance(e, PipelineCooldownError):
        return HTTPException(
            status_code=429,
            detail=str(e),
            headers={"Retry-After": str(e.retry_after)},
        )
    return HTTPException(status_code=409, detail=str(e))


def _require_scored_results() -> None:
    """409 instead of starting work when nothing has been generated yet."""
    if not has_scored_results():
        raise HTTPException(status_code=409, detail=_NOT_GENERATED_DETAIL)


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


@router.post(
    "/download-datasets",
    response_model=DatasetDownloadResponse,
    summary="Download IMDB dataset files",
    tags=["Setup"],
    dependencies=_OPERATOR_ONLY,
    responses={
        200: {"description": "Datasets are already present or were downloaded successfully."},
        500: {"description": "Download failed (network error or disk issue)."},
        **_OPERATOR_RESPONSES,
    },
)
def download_datasets():
    """Download the two IMDB bulk dataset files needed to generate recommendations.

    - **title.basics.tsv.gz** (~210 MB compressed) — title metadata: type, year, runtime, genres
    - **title.ratings.tsv.gz** (~8 MB compressed) — community ratings and vote counts

    Files are saved to `data/datasets/` and only downloaded if not already present,
    so this endpoint is safe to call repeatedly. Re-call it whenever you want to refresh
    the datasets with the latest IMDB data.

    **This must be run before calling any `/recommendations` endpoint.**
    """
    logger.info("POST /download-datasets — starting dataset download")
    try:
        msg = ensure_datasets()
        logger.info("POST /download-datasets — completed: %s", msg)
        return {"status": msg}
    except Exception as e:
        logger.exception("POST /download-datasets — failed")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get(
    "/status",
    response_model=PipelineStatus,
    summary="Pipeline status",
    tags=["Setup"],
    responses={
        200: {"description": "Current pipeline state."},
    },
)
def get_status():
    """Return the current state of the recommendation pipeline.

    Useful for checking whether the model has been trained and how many
    candidates are loaded, without triggering a full pipeline run.
    `last_run` is when the most recent complete run ended, and `unfinished_run` tells of a
    later one that failed or was cut off by a restart. Both outlive a restart of the server;
    the `pipeline_*` fields start anew.
    `operator_enabled` says whether operator actions are enabled on this deployment,
    `open_to_everyone` whether they need no operator at all.
    """
    return get_pipeline_status()


@router.get(
    "/operator/check",
    status_code=204,
    response_class=Response,
    summary="Check an operator token",
    tags=["Setup"],
    dependencies=_OPERATOR_ONLY,
    responses={
        204: {"description": "The token is valid; operator actions are available."},
        **_OPERATOR_RESPONSES,
    },
)
def operator_check() -> Response:
    """Validate the operator token sent as `X-Operator-Token: <token>` or
    `Authorization: Bearer <token>`. Changes nothing.

    204 when it is valid, 401 when it is missing or wrong, 403 when operator
    actions are disabled on this deployment. Always 204 where everyone may act.
    """
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Person Browse — Search
# ---------------------------------------------------------------------------


@router.get(
    "/people/search",
    response_model=list[PersonSearchResult],
    summary="Search for a director or actor by name",
    tags=["Person Browse"],
)
def search_people_endpoint(
    q: str = Query(..., min_length=2, description="Name search query (min 2 characters)"),
    limit: int = Query(20, ge=1, le=50),
):
    """Return people (directors/actors/writers) whose name contains the query string."""
    if not has_scored_results():
        return []
    rows = search_people(q, limit)
    return [PersonSearchResult(**r) for r in rows]


@router.get(
    "/people/{name_id:path}",
    response_model=PersonTitlesResponse,
    summary="Get top-scored titles featuring a director or actor",
    tags=["Person Browse"],
    responses={
        200: {"description": "Titles featuring this person, ranked by predicted score."},
        404: {"description": "Person not found."},
        503: {"description": "Pipeline has not been run yet."},
    },
)
def titles_by_person(
    name_id: str,
    limit: int = Query(100, ge=1, le=500),
    min_year: int | None = Query(None, description="Exclude titles released before this year."),
    max_year: int | None = Query(None, description="Exclude titles released after this year."),
    min_rating: float | None = Query(None, description="Minimum IMDB rating.", ge=0.0, le=10.0),
    min_votes: int | None = Query(None, description="Minimum IMDB vote count.", ge=0),
    max_runtime: int | None = Query(None, description="Maximum runtime in minutes.", ge=0),
):
    """Return scored titles featuring the given person, ranked by predicted taste score."""
    if not has_scored_results():
        raise HTTPException(status_code=503, detail="Pipeline has not been run yet.")

    person = get_person(name_id)
    if person is None:
        raise HTTPException(status_code=404, detail=f"Person {name_id!r} not found.")

    from app.services.ingest import load_seen_ledger

    # Ledger IDs too: a scored table from before the ledger grew can still hold
    # titles rated outside IMDB's 2250-entry window.
    dismissed = get_dismissed_ids() | load_seen_ledger()
    total, rows = query_titles_by_person(
        name_id=name_id,
        limit=limit,
        min_year=min_year,
        max_year=max_year,
        min_rating=min_rating,
        min_votes=min_votes,
        max_runtime=max_runtime,
        dismissed_ids=dismissed,
    )

    results = [
        PersonTitleResult(
            imdb_id=row["imdb_id"],
            work=row["work"],
            title=row["title"],
            year=row["year"],
            title_type=row["title_type"],
            imdb_rating=row["imdb_rating"],
            num_votes=row["num_votes"],
            runtime_mins=row["runtime_mins"],
            genres=json.loads(row["genres"]),
            predicted_score=row["predicted_score"],
            language=row["language"],
            languages=json.loads(row["languages"] or "[]"),
            roles=row["roles_csv"].split(",") if row.get("roles_csv") else [],
            is_rated=bool(row["is_rated"]),
        )
        for row in rows
    ]
    return PersonTitlesResponse(
        name_id=person["name_id"],
        name=person["name"],
        primary_profession=person.get("primary_profession"),
        total=total,
        results=results,
    )


# ---------------------------------------------------------------------------
# Similar — Title Search
# ---------------------------------------------------------------------------


@router.get(
    "/search",
    response_model=list[TitleSearchResult],
    summary="Search titles by name",
    tags=["Similar"],
)
def search_titles_endpoint(
    q: str = Query(..., min_length=2, description="Search query (minimum 2 characters)"),
    limit: int = Query(20, ge=1, le=50, description="Max results to return"),
):
    """Search for titles by name substring. Returns lightweight results for autocomplete.

    Searches both the scored candidates database and the user's rated watchlist.
    Rated titles are marked with `is_rated=True` and sorted first.
    """
    from app.services.ingest import load_seen_ledger
    from app.services.pipeline import _state

    seen = load_seen_ledger()

    # 1. Search scored candidates DB
    db_hits = search_titles(q, limit)
    results_by_id: dict[str, TitleSearchResult] = {}
    for row in db_hits:
        results_by_id[row["imdb_id"]] = TitleSearchResult(
            imdb_id=row["imdb_id"],
            title=row["title"],
            year=row["year"],
            title_type=row["title_type"],
            is_rated=bool(row["is_rated"]) or row["imdb_id"] in seen,
        )

    # 2. Search rated titles (if pipeline has been run)
    rated_titles = _state.get("titles") or []
    q_lower = q.lower()
    for rt in rated_titles:
        if q_lower in rt.title.lower():
            results_by_id[rt.imdb_id] = TitleSearchResult(
                imdb_id=rt.imdb_id,
                title=rt.title,
                year=rt.year,
                title_type=rt.title_type,
                is_rated=True,
            )

    # 3. Sort: rated first, then by title length (shorter = more relevant)
    results = sorted(
        results_by_id.values(),
        key=lambda r: (not r.is_rated, len(r.title)),
    )
    return results[:limit]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_filters(
    min_year: int | None = Query(None, description="Exclude titles released before this year."),
    max_year: int | None = Query(None, description="Exclude titles released after this year."),
    genres: list[str] | None = Query(
        None,
        description="Include titles matching any of these genres.",
    ),
    exclude_genres: list[str] | None = Query(
        None,
        description="Exclude titles matching any of these genres.",
    ),
    languages: list[str] | None = Query(
        None,
        description="Only include titles in any of these languages.",
    ),
    exclude_languages: list[str] | None = Query(
        None,
        description="Exclude titles in any of these languages.",
    ),
    min_imdb_rating: float | None = Query(
        None,
        description="Minimum IMDB rating.",
        ge=0.0,
        le=10.0,
    ),
    max_runtime: int | None = Query(None, description="Maximum runtime in minutes.", ge=0),
    min_runtime: int | None = Query(None, description="Minimum runtime in minutes.", ge=0),
    keywords: list[str] | None = Query(
        None,
        description="Only include titles whose TMDB keywords match any of these tags.",
    ),
    exclude_keywords: list[str] | None = Query(
        None,
        description="Exclude titles whose TMDB keywords match any of these tags.",
    ),
    min_predicted_score: float | None = Query(
        None,
        description="Override min predicted score.",
        ge=1.0,
        le=10.0,
    ),
    top_n_movies: int | None = Query(
        None,
        description="Override number of movie recommendations.",
        ge=0,
        le=100,
    ),
    top_n_series: int | None = Query(
        None,
        description="Override number of series recommendations.",
        ge=0,
        le=100,
    ),
    top_n_anime: int | None = Query(
        None,
        description="Override number of anime recommendations.",
        ge=0,
        le=100,
    ),
    country_code: str | None = Query(
        None,
        description="Only include titles from this country (e.g. 'US', 'JP'). Case-insensitive.",
    ),
    min_vote_count: int | None = Query(
        None,
        description="Minimum IMDB vote count.",
        ge=0,
    ),
) -> RecommendationFilters | None:
    """Shared dependency: assemble RecommendationFilters from query params, or None."""
    f = RecommendationFilters(
        min_year=min_year,
        max_year=max_year,
        genres=genres,
        exclude_genres=exclude_genres,
        languages=languages,
        exclude_languages=exclude_languages,
        min_imdb_rating=min_imdb_rating,
        max_runtime=max_runtime,
        min_runtime=min_runtime,
        keywords=keywords,
        exclude_keywords=exclude_keywords,
        min_predicted_score=min_predicted_score,
        top_n_movies=top_n_movies,
        top_n_series=top_n_series,
        top_n_anime=top_n_anime,
        country_code=country_code,
        min_vote_count=min_vote_count,
    )
    if all(v is None for v in f.model_dump().values()):
        return None
    return f


FilterDeps = Annotated[RecommendationFilters | None, Depends(_parse_filters)]


# ---------------------------------------------------------------------------
# Similar — Find Similar Titles
# ---------------------------------------------------------------------------


@router.get(
    "/similar/{imdb_id}",
    response_model=SimilarResponse,
    summary="Find titles similar to a given title",
    tags=["Similar"],
    responses={
        200: {"description": "Similar titles found."},
        404: {"description": "Seed title not found."},
        409: {"description": "Pipeline has not been run yet — no scored data."},
    },
)
def get_similar_titles(
    imdb_id: str = Path(description="IMDB ID of the seed title", pattern=r"^tt\d+$"),
    filters: FilterDeps = None,
    top_n: int = Query(50, ge=1, le=200, description="Max similar titles to return"),
    seen: bool | None = Query(
        None,
        description="Filter by seen status: true=only rated, false=only unrated, null=all",
    ),
):
    """Find titles most similar to a given seed title.

    The titles that the trees of the taste model put closest to the seed come
    first. The others follow by genre overlap, shared directors/actors, language
    match, era proximity, and IMDB rating proximity. Results include a similarity
    score (0-1) and human-readable explanations.

    Use the `seen` parameter to filter by whether the user has rated the title.
    """
    from app.services.similar import find_similar

    try:
        return find_similar(imdb_id, filters, top_n, seen)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


# ---------------------------------------------------------------------------
# Recommendations
# ---------------------------------------------------------------------------


@router.post(
    "/recommendations",
    response_model=RecommendationResponse,
    summary="Generate all recommendations",
    tags=["Recommendations"],
    dependencies=_OPERATOR_ONLY,
    responses={
        200: {"description": "Recommendations generated successfully."},
        404: {
            "description": "IMDB dataset files not found. Call `/download-datasets` first.",
        },
        400: {"description": "Invalid input or configuration error."},
        **_OPERATOR_RESPONSES,
        **_RUN_REFUSED_RESPONSES,
    },
)
def generate_recommendations(
    filters: FilterDeps,
    retrain: bool = Query(
        False,
        description=(
            "Force retraining the LightGBM taste model from scratch, even if a saved "
            "model already exists on disk. Use this after re-exporting your IMDB watchlist "
            "to incorporate new ratings."
        ),
    ),
    imdb_url: str | None = Query(
        None,
        description=(
            "IMDB user ratings URL (e.g. https://www.imdb.com/user/ur38228117/ratings/). "
            "If provided, ratings are fetched from IMDB instead of reading the local CSV."
        ),
    ),
    force: bool = Query(
        False,
        description="Force a full pipeline re-run even if cached scores exist.",
    ),
):
    """Run the full recommendation pipeline and return results for all categories.

    The pipeline executes four steps:

    1. **Ingest** — acquire ratings via IMDB URL fetch, local CSV, or prior upload
    2. **Candidates** — load unseen titles from the IMDB bulk datasets, filtered by
       vote count, rating floor, and year floor (all configurable in `config.yaml`)
    3. **Model** — load or train a LightGBM model that predicts your rating for any title,
       using features like IMDb rating, genres, year, runtime, and vote count
    4. **Score & rank** — predict a score for each candidate and return the top-N
       per category

    Results are split into `movies`, `series`, and `anime`.
    The `model_accuracy` field shows the Mean Absolute Error on a held-out test set
    (only present when `retrain=true` or on first run).

    Operator only, unless the deployment is open to everyone. Answers 409 at once
    while another run (sync or async) is in progress, and 429 with `Retry-After` for
    a `retrain`, `force` or `imdb_url` run inside the `IMDB_RETRAIN_COOLDOWN_S` cooldown.
    """
    logger.info(
        "POST /recommendations — retrain=%s imdb_url=%s filters=%s",
        retrain,
        imdb_url,
        filters.model_dump(exclude_none=True) if filters else None,
    )
    try:
        result = run_pipeline(retrain=retrain, filters=filters, imdb_url=imdb_url, force=force)
        logger.info(
            "POST /recommendations — done: %d movies, %d series, %d anime",
            len(result.movies),
            len(result.series),
            len(result.anime),
        )
        return result
    except (PipelineBusyError, PipelineCooldownError) as e:
        logger.info("POST /recommendations — refused: %s", e)
        raise _run_refused(e) from e
    except FileNotFoundError as e:
        logger.error("POST /recommendations — datasets not found: %s", e)
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        logger.error("POST /recommendations — bad input: %s", e)
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        logger.error("POST /recommendations — IMDB fetch error: %s", e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    except Exception as e:
        # Catch Playwright timeout / connection errors and any other unexpected errors
        logger.error("POST /recommendations — unexpected error: %s", e)
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch ratings: {e}",
        )


@router.post(
    "/recommendations/start",
    summary="Start the recommendation pipeline asynchronously",
    tags=["Recommendations"],
    dependencies=_OPERATOR_ONLY,
    responses={
        202: {
            "description": "Pipeline was started, at `started_at`; poll GET /status for progress."
        },
        400: {"description": "`imdb_url` names no user of IMDb. Nothing was started."},
        **_OPERATOR_RESPONSES,
        **_RUN_REFUSED_RESPONSES,
    },
    status_code=202,
)
def start_recommendations(
    filters: FilterDeps,
    retrain: bool = Query(
        False,
        description="Force retraining the LightGBM taste model from scratch.",
    ),
    imdb_url: str | None = Query(
        None,
        description=(
            "IMDB user ratings URL. If provided, ratings are fetched from IMDB "
            "instead of reading the local CSV."
        ),
    ),
    force: bool = Query(
        False,
        description="Force a full pipeline re-run even if cached scores exist.",
    ),
):
    """Kick off the recommendation pipeline in a background thread.

    Returns immediately with ``202 Accepted`` so clients behind reverse proxies
    with short timeouts (e.g. 60s) don't see a 504. Poll ``GET /status`` to
    observe progress via the ``pipeline_running``, ``pipeline_step``, and
    ``pipeline_step_label`` fields. They are about this run as long as
    ``pipeline_started_at`` is its ``started_at``. Once ``pipeline_running`` is false again,
    ``pipeline_result`` says what the run did, or that it was refused because
    ``imdb_url`` leads to no ratings or to another person's. If it is null, the run failed
    or a restart of the server cut it off, unless ``last_run`` is later than its start.
    ``POST /recommendations/filter`` returns the results.

    Operator only, unless the deployment is open to everyone. 409 while another run
    (sync or async) is in progress; 429 with ``Retry-After`` for a ``retrain``,
    ``force`` or ``imdb_url`` run inside the ``IMDB_RETRAIN_COOLDOWN_S`` cooldown.
    """
    logger.info(
        "POST /recommendations/start — retrain=%s imdb_url=%s",
        retrain,
        imdb_url,
    )
    try:
        started_at = start_pipeline_async(
            retrain=retrain, filters=filters, imdb_url=imdb_url, force=force
        )
    except WrongAddressError as e:
        logger.info("POST /recommendations/start — bad input: %s", e)
        raise HTTPException(status_code=400, detail=str(e)) from e
    except (PipelineBusyError, PipelineCooldownError) as e:
        logger.info("POST /recommendations/start — refused: %s", e)
        raise _run_refused(e) from e
    return {"status": "started", "started_at": started_at}


@router.post(
    "/recommendations/filter",
    response_model=RecommendationResponse,
    summary="Re-filter cached recommendations",
    tags=["Recommendations"],
    responses={
        200: {"description": "Recommendations re-filtered from cached scores."},
        409: {"description": "Pipeline has not been run yet — no cached scores."},
    },
)
def filter_cached_recommendations(filters: FilterDeps):
    """Re-filter previously scored candidates with new filter parameters.

    Queries the SQLite scored-candidates store — no model re-run needed.
    Response time is under a second for typical result sets.

    Returns `409` if the pipeline has not been run yet. Public: this is how
    visitors read recommendations, so it needs no operator token.
    """
    logger.info(
        "POST /recommendations/filter — filters=%s",
        filters.model_dump(exclude_none=True) if filters else None,
    )
    _require_scored_results()
    return get_recommendations_from_db(filters=filters)


@router.get(
    "/recommendations/movies",
    response_model=list[Recommendation],
    summary="Get movie recommendations",
    tags=["Recommendations"],
    responses={
        200: {"description": "List of movie recommendations, best first."},
        409: {"description": "Nothing has been generated yet — no scored results."},
    },
)
def get_movie_recommendations(filters: FilterDeps):
    """Return only the movie recommendations from the pipeline.

    Includes `movie` and `tvMovie` title types. Anime films are **excluded** here
    and appear in `/recommendations/anime` instead; other animation is included.

    Reads the scored results of the last pipeline run. Never starts a run:
    answers `409` when nothing has been generated yet.
    """
    logger.info(
        "GET /recommendations/movies — filters=%s",
        filters.model_dump(exclude_none=True) if filters else None,
    )
    _require_scored_results()
    movies = get_recommendations_from_db(filters=filters).movies
    logger.info("GET /recommendations/movies — returning %d movies", len(movies))
    return movies


@router.get(
    "/recommendations/series",
    response_model=list[Recommendation],
    summary="Get series recommendations",
    tags=["Recommendations"],
    responses={
        200: {"description": "List of series recommendations, best first."},
        409: {"description": "Nothing has been generated yet — no scored results."},
    },
)
def get_series_recommendations(filters: FilterDeps):
    """Return only the series recommendations from the pipeline.

    Includes `tvSeries` and `tvMiniSeries` title types. Anime is **excluded** here
    and appears in `/recommendations/anime` instead; other animation is included.

    Never starts a pipeline run: answers `409` when nothing has been generated yet.
    """
    logger.info(
        "GET /recommendations/series — filters=%s",
        filters.model_dump(exclude_none=True) if filters else None,
    )
    _require_scored_results()
    series = get_recommendations_from_db(filters=filters).series
    logger.info("GET /recommendations/series — returning %d series", len(series))
    return series


@router.get(
    "/recommendations/anime",
    response_model=list[Recommendation],
    summary="Get anime recommendations",
    tags=["Recommendations"],
    responses={
        200: {"description": "List of anime recommendations, best first."},
        409: {"description": "Nothing has been generated yet — no scored results."},
    },
)
def get_anime_recommendations(filters: FilterDeps):
    """Return only anime recommendations from the pipeline.

    Matches titles identified as anime via the Fribb/anime-lists whitelist,
    with a fallback to JP country/Japanese language + Animation genre for titles
    not yet in the whitelist.

    Never starts a pipeline run: answers `409` when nothing has been generated yet.
    """
    logger.info(
        "GET /recommendations/anime — filters=%s",
        filters.model_dump(exclude_none=True) if filters else None,
    )
    _require_scored_results()
    anime = get_recommendations_from_db(filters=filters).anime
    logger.info("GET /recommendations/anime — returning %d titles", len(anime))
    return anime


# ---------------------------------------------------------------------------
# Watchlist upload
# ---------------------------------------------------------------------------


@router.post(
    "/upload-watchlist",
    summary="Upload IMDB ratings CSV",
    tags=["Setup"],
    dependencies=_OPERATOR_ONLY,
    responses={
        200: {"description": "Watchlist uploaded and saved successfully."},
        400: {"description": "File is not a .csv file."},
        409: {"description": "A pipeline run is in progress. Nothing was saved."},
        422: {
            "description": (
                "File does not look like an IMDB ratings export, or, where everyone may "
                "upload, holds another person's ratings."
            )
        },
        **_OPERATOR_RESPONSES,
    },
)
async def upload_watchlist(file: UploadFile = File(...)) -> dict:
    """Accept a manually exported IMDB ratings CSV and save it as the active watchlist.

    The file is saved to `data/watchlist.csv`, and every title in it is added to
    the seen-ID ledger at once, so those titles stop being recommended from the
    next read: IMDB's own CSV export is the one source that lists ratings older
    than the ratings page's 2250-entry window. No pipeline run is triggered —
    run **Retrain** (or a forced run) to train on the uploaded data.

    Use this as a fallback when the URL-based fetch is unavailable (e.g. private ratings).

    Where everyone may upload, a file is taken only if at least half of the ratings kept
    here are in it: the app keeps one person's, and another person's would replace them.

    While a run is in progress the answer is 409: it has read the ratings already, or will
    put the ones it is fetching in place of the file.
    """
    if not file.filename or not file.filename.endswith(".csv"):
        raise HTTPException(status_code=400, detail="File must be a .csv file.")

    content = await file.read()
    text = content.decode("utf-8", errors="replace")

    if "Const" not in text or "Your Rating" not in text:
        raise HTTPException(
            status_code=422,
            detail=(
                "File does not appear to be an IMDB ratings export. "
                "Expected columns: Const, Your Rating."
            ),
        )

    import csv
    import io

    from app.services.ingest import (
        ForeignRatingsError,
        check_whose_ratings,
        load_seen_ledger,
        merge_seen_ledger,
    )
    from app.services.pipeline import _previous_rated_ids

    # Only the rows that carry a rating, which is what load_watchlist
    # counts as rated: an IMDB watchlist or list export has the same columns
    # with "Your Rating" blank, and the ledger never forgets what it is given.
    # Reading just these two columns keeps a file the pipeline can partly use
    # from turning into a 422.
    ratings: dict[str, int] = {}
    for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        const = (row.get("Const") or "").strip()
        rating = (row.get("Your Rating") or "").strip()
        if re.fullmatch(r"tt\d+", const) and rating.isdigit() and 1 <= int(rating) <= 10:
            ratings[const] = int(rating)
    if not ratings:
        raise HTTPException(
            status_code=422,
            detail=(
                "This file has no ratings. Please upload the export of your ratings, "
                "not that of your watchlist or of a list."
            ),
        )

    try:
        check_whose_ratings(ratings)
    except ForeignRatingsError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    if get_progress()["running"]:
        raise HTTPException(
            status_code=409,
            detail=(
                "A run is going on, and it would not use this file. "
                "Please upload it again when the run has ended."
            ),
        )

    settings = get_settings()
    watchlist_path = PROJECT_ROOT / settings.data.watchlist_path
    watchlist_path.parent.mkdir(parents=True, exist_ok=True)
    watchlist_path.write_text(text, encoding="utf-8")

    before = load_seen_ledger()
    after = merge_seen_ledger(set(ratings), seed=_previous_rated_ids())
    logger.info(
        "POST /upload-watchlist — saved %s to %s; seen-ID ledger %d -> %d",
        file.filename,
        watchlist_path,
        len(before),
        len(after),
    )
    return {
        "message": "Watchlist uploaded successfully.",
        "filename": file.filename,
        "rated_titles": len(ratings),
        "newly_excluded": len(after - before),
    }


# ---------------------------------------------------------------------------
# Dismiss
# ---------------------------------------------------------------------------


@router.post(
    "/dismiss/{imdb_id}",
    response_model=DismissResponse,
    summary="Dismiss a recommendation",
    tags=["Dismiss"],
    dependencies=_OPERATOR_ONLY,
    responses={
        200: {"description": "Title dismissed successfully."},
        409: {"description": "Title was already dismissed."},
        **_OPERATOR_RESPONSES,
    },
)
def dismiss_recommendation(
    imdb_id: str = Path(description="IMDB title ID to dismiss.", pattern=r"^tt\d+$"),
):
    """Permanently dismiss a recommendation so it never appears again.

    The dismissed ID is persisted to `data/dismissed.json` and survives server restarts.
    Use `DELETE /dismiss/{imdb_id}` to restore a dismissed title.
    """
    logger.info("POST /dismiss/%s", imdb_id)
    from app.services.scored_store import get_title_by_id

    row = get_title_by_id(imdb_id)
    title = year = title_type = genres = None
    if row:
        title = row["title"]
        year = row["year"]
        title_type = row["title_type"]
        genres = json.loads(row["genres"])

    added = dismiss_title(imdb_id, title=title, year=year, title_type=title_type, genres=genres)
    if not added:
        raise HTTPException(status_code=409, detail=f"{imdb_id} is already dismissed.")
    return DismissResponse(imdb_id=imdb_id, action="dismissed")


@router.delete(
    "/dismiss/{imdb_id}",
    response_model=DismissResponse,
    summary="Restore a dismissed recommendation",
    tags=["Dismiss"],
    dependencies=_OPERATOR_ONLY,
    responses={
        200: {"description": "Title restored successfully."},
        404: {"description": "Title was not in the dismissed list."},
        **_OPERATOR_RESPONSES,
    },
)
def restore_recommendation(
    imdb_id: str = Path(description="IMDB title ID to restore.", pattern=r"^tt\d+$"),
):
    """Remove a title from the dismissed list so it can be recommended again."""
    logger.info("DELETE /dismiss/%s", imdb_id)
    removed = restore_title(imdb_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"{imdb_id} is not dismissed.")
    return DismissResponse(imdb_id=imdb_id, action="restored")


@router.get(
    "/dismissed",
    response_model=DismissedListResponse,
    summary="List dismissed recommendations",
    tags=["Dismiss"],
    responses={
        200: {"description": "All currently dismissed IMDB IDs."},
    },
)
def list_dismissed():
    """Return all IMDB IDs that have been dismissed, enriched with title metadata."""
    ids = sorted(get_dismissed_ids())
    titles = get_dismissed_with_metadata()
    return DismissedListResponse(dismissed_ids=ids, dismissed_titles=titles, count=len(ids))


# ---------------------------------------------------------------------------
# Watchlist (save for later)
# ---------------------------------------------------------------------------


@router.post(
    "/watchlist/{imdb_id}",
    response_model=WatchlistResponse,
    summary="Save a title to your personal watchlist",
    tags=["Watchlist"],
    dependencies=_OPERATOR_ONLY,
    responses={
        200: {"description": "Title added to watchlist."},
        409: {"description": "Title was already on the watchlist."},
        **_OPERATOR_RESPONSES,
    },
)
def watchlist_add(
    imdb_id: str = Path(description="IMDB title ID to save.", pattern=r"^tt\d+$"),
):
    """Save a title for later viewing.

    Persisted to ``data/watchlist_saved.json``. Watchlisted titles still appear
    in normal recommendations — saving is purely a personal bookmark.
    """
    logger.info("POST /watchlist/%s", imdb_id)
    from app.services.scored_store import get_title_by_id

    row = get_title_by_id(imdb_id)
    title = year = title_type = director = None
    genres: list[str] = []
    actors: list[str] = []
    imdb_rating: float | None = None
    predicted_score: float | None = None
    if row:
        title = row["title"]
        year = row["year"]
        title_type = row["title_type"]
        genres = json.loads(row["genres"])
        directors = json.loads(row["directors"])
        director = directors[0] if directors else None
        actors = json.loads(row["actors"])[:3]
        imdb_rating = row["imdb_rating"]
        predicted_score = row["predicted_score"]

    added = add_to_watchlist(
        imdb_id,
        title=title,
        year=year,
        title_type=title_type,
        genres=genres,
        director=director,
        actors=actors,
        imdb_rating=imdb_rating,
        predicted_score=predicted_score,
    )
    if not added:
        raise HTTPException(status_code=409, detail=f"{imdb_id} is already on the watchlist.")
    return WatchlistResponse(imdb_id=imdb_id, action="added")


@router.delete(
    "/watchlist/{imdb_id}",
    response_model=WatchlistResponse,
    summary="Remove a title from your watchlist",
    tags=["Watchlist"],
    dependencies=_OPERATOR_ONLY,
    responses={
        200: {"description": "Title removed from watchlist."},
        404: {"description": "Title was not on the watchlist."},
        **_OPERATOR_RESPONSES,
    },
)
def watchlist_remove(
    imdb_id: str = Path(description="IMDB title ID to remove.", pattern=r"^tt\d+$"),
):
    """Remove a title from the saved watchlist."""
    logger.info("DELETE /watchlist/%s", imdb_id)
    removed = remove_from_watchlist(imdb_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"{imdb_id} is not on the watchlist.")
    return WatchlistResponse(imdb_id=imdb_id, action="removed")


@router.get(
    "/watchlist",
    response_model=WatchlistListResponse,
    summary="List all saved watchlist titles",
    tags=["Watchlist"],
)
def watchlist_list():
    """Return every title currently on the saved watchlist with metadata."""
    ids = sorted(get_watchlist_ids())
    titles = get_watchlist_with_metadata()
    return WatchlistListResponse(watchlist_ids=ids, watchlist_titles=titles, count=len(ids))


# ---------------------------------------------------------------------------
# Title media (TMDB trailers, backdrops, cast photos)
# ---------------------------------------------------------------------------


@router.get(
    "/title/{imdb_id}/media",
    response_model=TitleMedia,
    summary="Get trailer, backdrop, and cast images for a title",
    tags=["Title Media"],
    responses={
        200: {"description": "Title media; `available=false` when TMDB key is missing."},
    },
)
def title_media(
    imdb_id: str = Path(description="IMDB title ID.", pattern=r"^tt\d+$"),
):
    """Return TMDB-derived trailer URL, poster, backdrop, and cast images.

    Falls back to an empty response (``available=false``) when ``TMDB_API_KEY``
    is not configured. The TMDB lookup result is cached on disk forever — no
    second network call for the same title.
    """
    from app.services.tmdb import fetch_title_media

    return fetch_title_media(imdb_id)


# ---------------------------------------------------------------------------
# Keyword catalogue (mood/tag filters)
# ---------------------------------------------------------------------------


@router.get(
    "/keywords/popular",
    response_model=list[str],
    summary="Curated list of popular mood/theme tags",
    tags=["Keywords"],
)
def popular_keywords(
    limit: int = Query(60, ge=10, le=200),
):
    """Return the most-frequent TMDB keywords across the user's scored candidates.

    Used by the frontend to populate a quick-pick filter chip list. When TMDB
    metadata isn't available, returns a curated default set so the UI can still
    render meaningful chips.
    """
    from app.services.tmdb import top_keywords

    return top_keywords(limit)


# ---------------------------------------------------------------------------
# T3.13: Feedback (thumbs up / down / not interested)
# ---------------------------------------------------------------------------


@router.post(
    "/feedback/{imdb_id}",
    response_model=FeedbackEntry,
    summary="Record per-title feedback for the recommender",
    tags=["Feedback"],
    dependencies=_OPERATOR_ONLY,
    responses={
        200: {"description": "Feedback recorded."},
        400: {"description": "Unknown feedback kind."},
        **_OPERATOR_RESPONSES,
    },
)
def post_feedback(
    payload: FeedbackPayload,
    imdb_id: str = Path(description="IMDB title ID.", pattern=r"^tt\d+$"),
):
    """Persist a feedback signal so the next training pass treats this title
    as a labelled example (T3.13). Overwrites any prior feedback for this ID."""
    from app.services.feedback import record_feedback

    if payload.kind not in FEEDBACK_KIND_VALUES:
        raise HTTPException(
            status_code=400,
            detail=f"kind must be one of {FEEDBACK_KIND_VALUES}",
        )
    rec = record_feedback(imdb_id, payload.kind)
    return FeedbackEntry(imdb_id=imdb_id, kind=rec["kind"], at=rec["at"])


@router.delete(
    "/feedback/{imdb_id}",
    summary="Clear feedback for a title",
    tags=["Feedback"],
    dependencies=_OPERATOR_ONLY,
    responses={
        200: {"description": "Feedback cleared."},
        404: {"description": "No feedback recorded for this title."},
        **_OPERATOR_RESPONSES,
    },
)
def delete_feedback(
    imdb_id: str = Path(description="IMDB title ID.", pattern=r"^tt\d+$"),
):
    """Remove any stored feedback for this title."""
    from app.services.feedback import clear_feedback

    if not clear_feedback(imdb_id):
        raise HTTPException(status_code=404, detail=f"No feedback recorded for {imdb_id}.")
    return {"imdb_id": imdb_id, "action": "cleared"}


@router.get(
    "/feedback",
    response_model=FeedbackListResponse,
    summary="List all feedback records",
    tags=["Feedback"],
)
def list_feedback():
    """Return every feedback record. Used by the frontend to badge cards."""
    from app.services.feedback import get_feedback_map

    data = get_feedback_map()
    entries = [
        FeedbackEntry(imdb_id=imdb_id, kind=rec["kind"], at=rec["at"])
        for imdb_id, rec in sorted(data.items())
    ]
    return FeedbackListResponse(entries=entries, count=len(entries))


# ---------------------------------------------------------------------------
# T3.14: Taste profile
# ---------------------------------------------------------------------------


@router.get(
    "/profile",
    response_model=TasteProfileResponse,
    summary="Get the user's taste profile (top genres, directors, decades, ...)",
    tags=["Profile"],
    responses={
        200: {"description": "Aggregated taste profile + model health footer."},
    },
)
def get_profile():
    """Aggregate the user's rated titles into the visualisations the /profile
    page renders: what the last run stored, or the imported ratings before the
    first one. Falls back to an empty payload if no watchlist has been ingested
    yet. The cast and crew are stored too: reading them from IMDB's files takes
    minutes, far longer than a visitor's request may last."""
    from app.services.ingest import load_watchlist
    from app.services.pipeline import _state
    from app.services.profile import build_taste_profile
    from app.services.scored_store import load_crew, load_rated_languages, load_rated_titles

    titles = _state.get("titles") or load_rated_titles()
    if not titles:
        try:
            titles = load_watchlist()
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not load watchlist for /profile: %s", e)
            titles = []

    if not titles:
        from app.services.profile import build_taste_profile as _btp

        return _btp([])

    crew = load_crew([t.imdb_id for t in titles])
    return build_taste_profile(
        titles,
        rated_actors=crew.get("actor"),
        rated_writers=crew.get("writer"),
        rated_composers=crew.get("composer"),
        rated_cinematographers=crew.get("cinematographer"),
        rated_languages=load_rated_languages(),
    )
