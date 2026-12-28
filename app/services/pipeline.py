import logging
import math
import os
import re
import threading
import time
from datetime import UTC, datetime

from app.core.auth import open_to_everyone, operator_enabled
from app.core.config import PROJECT_ROOT, get_settings
from app.models.schemas import (
    CandidateTitle,
    PipelineStatus,
    Recommendation,
    RecommendationFilters,
    RecommendationResponse,
)
from app.services import run_record
from app.services.candidates import (
    download_datasets,
    load_candidates_from_datasets,
    load_crew_for_rated_titles,
)
from app.services.dismissed import get_dismissed_ids
from app.services.ingest import (
    ForeignRatingsError,
    check_whose_ratings,
    get_seen_imdb_ids,
    load_seen_ledger,
    load_watchlist,
    merge_seen_ledger,
)
from app.services.model import (
    load_model_bundle,
    load_taste_model,
    taste_model_needs_retraining,
    train_taste_model,
)
from app.services.recommend import build_recommendations
from app.services.scrape import (
    USER_ID_PATTERN,
    WrongAddressError,
    check_address,
    fetch_imdb_ratings_csv,
    save_ratings_csv,
)

logger = logging.getLogger(__name__)

# In-memory state — lightweight only; large collections live in scored_candidates.db
_state: dict = {
    "model": None,
    "feature_names": None,
    "taste_profile": None,
    "titles": None,
    "seen_ids": None,
}

# Progress of the current or most recent pipeline run, sync or async. Guarded by
# _progress_lock so HTTP handlers can read status without waiting on a run.
# _progress["running"] is also the single-flight slot: _claim_run_slot() sets it
# atomically, so at most one run (sync or async) executes at a time. A restart
# forgets all of it; run_record keeps on disk what has to outlive one.
_progress_lock = threading.Lock()
_progress: dict = {
    "running": False,
    "step": None,
    "step_label": None,
    "error": None,
    "result": None,
    "started_at": None,
    "finished_at": None,
}

# Cooldown between heavy runs (retrain, force or imdb_url), in seconds. Read from
# the environment per request; 0 disables it, and an unusable value means the
# default. The last accepted heavy start is kept in memory only (guarded by
# _progress_lock), so a restart clears it.
RETRAIN_COOLDOWN_ENV = "IMDB_RETRAIN_COOLDOWN_S"
DEFAULT_RETRAIN_COOLDOWN_S = 900
_last_heavy_start: float | None = None  # time.monotonic() at acceptance


class PipelineBusyError(Exception):
    """A pipeline run (sync or async) is already in progress. Maps to HTTP 409."""

    def __init__(self) -> None:
        super().__init__("A pipeline run is already in progress.")


class PipelineCooldownError(Exception):
    """A heavy run was accepted too recently. Maps to HTTP 429 + Retry-After."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after
        super().__init__(
            "A retrain, forced or IMDb-fetch run was started recently; "
            f"try again in {retry_after} s."
        )


def retrain_cooldown_seconds() -> int:
    """The heavy-run cooldown from IMDB_RETRAIN_COOLDOWN_S (default 900, 0 = off)."""
    raw = os.environ.get(RETRAIN_COOLDOWN_ENV, "").strip()
    if not raw:
        return DEFAULT_RETRAIN_COOLDOWN_S
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        logger.warning(
            "%s=%r is not a whole number of seconds >= 0; using the default %d",
            RETRAIN_COOLDOWN_ENV,
            raw,
            DEFAULT_RETRAIN_COOLDOWN_S,
        )
        return DEFAULT_RETRAIN_COOLDOWN_S
    return value


def is_heavy_run(retrain: bool, imdb_url: str | None, force: bool) -> bool:
    """Whether a run bypasses the cached-results fast path and does real work."""
    return bool(retrain or force or imdb_url is not None)


def _claim_run_slot(heavy: bool) -> str:
    """Atomically claim the single pipeline slot, or raise without side effects.

    Returns the start time, by which ``get_progress()`` names the run.

    Raises PipelineBusyError while any run is in progress, and
    PipelineCooldownError for a heavy run within the cooldown of the last
    accepted heavy run. A heavy run's start is recorded here, at acceptance, so
    a run that later fails still counts.
    """
    global _last_heavy_start
    with _progress_lock:
        if _progress["running"]:
            raise PipelineBusyError()
        if heavy:
            now = time.monotonic()
            cooldown = retrain_cooldown_seconds()
            if cooldown > 0 and _last_heavy_start is not None:
                remaining = _last_heavy_start + cooldown - now
                if remaining > 0:
                    raise PipelineCooldownError(max(1, math.ceil(remaining)))
            _last_heavy_start = now
        started_at = datetime.now(UTC).isoformat()
        _progress.update(
            running=True,
            step=1,
            step_label="Starting…",
            error=None,
            result=None,
            started_at=started_at,
            finished_at=None,
        )
        return started_at


def _release_run_slot(error: str | None) -> None:
    """Record how the run ended and free the slot."""
    try:
        run_record.end(error)
    finally:
        _set_progress(
            running=False,
            step=None,
            step_label=None if error else "Complete",
            error=error,
            finished_at=datetime.now(UTC).isoformat(),
        )


def _failure_text(e: BaseException, imdb_url: str | None) -> str:
    """What /status, which everybody can read, says about a failed run: not whose ratings it was
    fetching."""
    text = str(e) or type(e).__name__
    if imdb_url:
        for address in (imdb_url, repr(imdb_url)[1:-1]):
            text = text.replace(address, "(hidden)")
        # IMDb knows a user by two numbers and may answer with the one that was not asked for.
        text = re.sub(rf"\b(?:{USER_ID_PATTERN.pattern})", "(hidden)", text, flags=re.IGNORECASE)
    return text


def _set_progress(**kwargs) -> None:
    with _progress_lock:
        _progress.update(kwargs)


def _enter_step(step: int, label: str) -> None:
    _set_progress(step=step, step_label=label)
    run_record.note_step(step, label)


def get_progress() -> dict:
    """Return a shallow copy of the current progress dict."""
    with _progress_lock:
        return dict(_progress)


def start_pipeline_async(
    retrain: bool = False,
    filters: RecommendationFilters | None = None,
    imdb_url: str | None = None,
    force: bool = False,
) -> str:
    """Kick off the pipeline in a background thread and return at once.

    Returns the start time, by which ``get_progress()`` names the run.

    Raises WrongAddressError for an address that names no user of IMDb, PipelineBusyError
    if a run (sync or async) is already in progress and PipelineCooldownError if a heavy
    run is refused by the cooldown; nothing is started in these cases.
    """
    if imdb_url:
        check_address(imdb_url)  # a typing error is no run: no cooldown, nothing in /status
    started_at = _claim_run_slot(is_heavy_run(retrain, imdb_url, force))

    def _run() -> None:
        error = None
        try:
            _execute_pipeline(retrain=retrain, filters=filters, imdb_url=imdb_url, force=force)
        except BaseException as e:  # record any failure; it only ends this thread
            logger.exception("Async pipeline failed")
            error = _failure_text(e, imdb_url)
        finally:
            _release_run_slot(error)

    try:
        threading.Thread(target=_run, daemon=True).start()
    except BaseException:
        _release_run_slot("could not start the pipeline thread")
        raise
    return started_at


def run_pipeline(
    retrain: bool = False,
    filters: RecommendationFilters | None = None,
    imdb_url: str | None = None,
    force: bool = False,
) -> RecommendationResponse:
    """Run the pipeline synchronously and return its recommendations.

    Shares the single run slot with ``start_pipeline_async`` and refuses for the
    same reasons: raises PipelineBusyError at once when a run is in progress
    instead of queueing behind it.
    """
    if imdb_url:
        check_address(imdb_url)
    _claim_run_slot(is_heavy_run(retrain, imdb_url, force))
    error = None
    try:
        return _execute_pipeline(retrain=retrain, filters=filters, imdb_url=imdb_url, force=force)
    except BaseException as e:
        error = _failure_text(e, imdb_url)
        raise
    finally:
        _release_run_slot(error)


def _previous_rated_ids() -> set[str]:
    """IDs the last successful run stored as rated: the seed for a new ledger."""
    from app.services.scored_store import load_rated_titles

    try:
        return {t.imdb_id for t in load_rated_titles()}
    except Exception:  # noqa: BLE001 - a seed is a best effort, never a reason to fail
        logger.warning("Could not read the stored rated titles to seed the seen-ID ledger")
        return set()


def _execute_pipeline(
    retrain: bool = False,
    filters: RecommendationFilters | None = None,
    imdb_url: str | None = None,
    force: bool = False,
) -> RecommendationResponse:
    """Execute the full recommendation pipeline. The caller holds the run slot.

    1. Ingest IMDB export
    2. Load candidates from IMDB datasets (reordered before model for taste profile)
    3. Train (or load) taste model
    4. Score all candidates, write to SQLite, cache lightweight state
    5. Filter and return grouped recommendations
    """
    from app.services.scored_store import has_scored_results

    if not is_heavy_run(retrain, imdb_url, force):
        if has_scored_results():
            logger.info("Scored DB already populated and no new data — returning cached results")
            response = get_recommendations_from_db(filters=filters)
            _set_progress(result="unchanged")
            return response

    run_record.begin(retrain)
    pipeline_start = time.perf_counter()
    settings = get_settings()
    logger.info("Pipeline started (retrain=%s, filters=%s)", retrain, filters is not None)

    # Step 1: Ingest
    if imdb_url:
        _enter_step(1, "Fetching your IMDB ratings…")
    else:
        _enter_step(1, "Loading your watchlist…")
    logger.info("Step 1/4: Ingesting watchlist")
    t0 = time.perf_counter()
    if imdb_url:
        logger.info("Step 1/4: Fetching ratings CSV from IMDB URL")
        try:
            csv_content = fetch_imdb_ratings_csv(imdb_url)
            titles = load_watchlist(csv_content=csv_content)
            check_whose_ratings({t.imdb_id: t.user_rating for t in titles})
        except Exception as e:
            # Nothing has changed, and on an open deployment the address may be anybody's. So this
            # is for whoever started the run, and no news for the others.
            run_record.withdraw()
            if isinstance(e, (WrongAddressError, ForeignRatingsError)):
                _set_progress(result="refused")
            raise
        watchlist_path = PROJECT_ROOT / settings.data.watchlist_path
        save_ratings_csv(csv_content, watchlist_path)
    else:
        titles = load_watchlist()
    # Exclusion uses the seen-ID ledger, not this import alone: IMDB's ratings
    # page only ever lists the newest 2250, so the oldest ratings are missing
    # from every scrape. Training below still uses `titles`, unchanged.
    seen_ids = merge_seen_ledger(get_seen_imdb_ids(titles), seed=_previous_rated_ids())

    # Merge dismissed into exclusion set so candidates are skipped before scoring
    dismissed = get_dismissed_ids()
    all_excluded = seen_ids | dismissed
    logger.info(
        "Step 1/4 completed in %.2fs — %d rated titles, %d seen + %d dismissed = %d excluded",
        time.perf_counter() - t0,
        len(titles),
        len(seen_ids),
        len(dismissed),
        len(all_excluded),
    )

    # Step 2: Load candidates (before model so we get rated person data for taste)
    _enter_step(2, "Loading candidates from IMDB datasets…")
    logger.info("Step 2/4: Loading candidates from IMDB datasets")
    t0 = time.perf_counter()
    candidates, rated_actors, rated_writers, rated_composers, rated_cinematographers = (
        load_candidates_from_datasets(all_excluded)
    )
    logger.info(
        "Step 2/4 completed in %.2fs — %d candidates loaded",
        time.perf_counter() - t0,
        len(candidates),
    )

    # On cache hits, rated_actors/composers/cinematographers are None.
    # Load them separately so actors like Paul Newman get indexed in title_people.
    if rated_actors is None:
        logger.info("Step 2/4: Cache hit — loading crew for %d rated titles", len(titles))
        rated_actors, rated_composers, rated_cinematographers = load_crew_for_rated_titles(
            [t.imdb_id for t in titles]
        )

    # Step 3: Train or load model
    _enter_step(3, "Training taste model…" if retrain else "Preparing taste model…")
    logger.info("Step 3/4: Preparing taste model (retrain=%s)", retrain)
    t0 = time.perf_counter()
    loaded = None if retrain else load_taste_model()
    if loaded is not None and taste_model_needs_retraining(load_model_bundle()):
        logger.warning(
            "Saved taste model was trained for another objective or predates the lambdarank "
            "truncation fix: retraining instead of reusing it"
        )
        loaded = None
    if loaded is not None:
        model, feature_names, taste = loaded
        mae = None
        logger.info(
            "Step 3/4 completed in %.2fs — loaded existing model (%d features)",
            time.perf_counter() - t0,
            len(feature_names),
        )
    else:
        # T2.8 + T3.13: pre-build taste profile so implicit-signal rows can
        # be constructed from dismissals / feedback. We then rebuild it
        # inside train_taste_model (cheap) so the trainer remains self-
        # contained. This avoids a circular dep between
        # implicit_signals.py and model.py without passing taste twice.
        from app.services.features import build_taste_profile
        from app.services.implicit_signals import build_implicit_training_rows

        preview_taste = build_taste_profile(
            titles,
            rated_actors,
            rated_writers,
            rated_composers,
            rated_cinematographers,
        )
        extra_rows = build_implicit_training_rows(preview_taste)
        model, mae, feature_names, taste = train_taste_model(
            titles,
            rated_actors,
            rated_writers,
            rated_composers,
            rated_cinematographers,
            extra_training_rows=extra_rows,
        )
        logger.info(
            "Step 3/4 completed in %.2fs — trained model (MAE=%.3f, %d features, %d extra rows)",
            time.perf_counter() - t0,
            mae,
            len(feature_names),
            len(extra_rows),
        )

    # Step 4: Score and recommend
    _enter_step(4, "Scoring and ranking titles…")
    logger.info("Step 4/4: Scoring and ranking %d candidates", len(candidates))
    t0 = time.perf_counter()
    response, scored, _importances = build_recommendations(
        model,
        feature_names,
        candidates,
        seen_ids,
        mae,
        filters=filters,
        rated_titles=titles,
        taste=taste,
    )
    logger.info(
        "Step 4/4 completed in %.2fs — %d movies, %d series, %d anime",
        time.perf_counter() - t0,
        len(response.movies),
        len(response.series),
        len(response.anime),
    )

    from app.services.leaf_similarity import index_is_older_than_model, invalidate_leaf_cache
    from app.services.scored_store import (
        load_crew,
        replacing_database,
        save_scored,
        write_people,
        write_rated_titles,
    )

    # Rows of the people and title_people tables, for the person browse feature
    scored_candidates = [(c, s) for c, _, s in scored]
    people_map: dict[str, dict] = {}
    title_people_rows: list[dict] = []
    for candidate, _score in scored_candidates:
        for role, names in [
            ("director", candidate.directors),
            ("actor", candidate.actors),
            ("writer", candidate.writers),
            ("composer", candidate.composers),
            ("cinematographer", candidate.cinematographers),
        ]:
            for name in names:
                name_id = name.lower()
                if name_id not in people_map:
                    people_map[name_id] = {"name_id": name_id, "name": name}
                title_people_rows.append(
                    {"imdb_id": candidate.imdb_id, "name_id": name_id, "role": role}
                )
    # Index all crew roles from rated titles so person search finds actors/writers/etc.
    # What a run does not know about a title keeps the names stored before: a catalogue from the
    # cache comes without writers, and a missing IMDB file leaves gaps. A series always keeps its
    # directors: the ratings have named nobody for one so far, and may mean its creators if they do.
    rated_crew = {
        "director": {t.imdb_id: t.directors for t in titles},
        "writer": rated_writers or {},
        "actor": rated_actors or {},
        "composer": rated_composers or {},
        "cinematographer": rated_cinematographers or {},
    }
    stored_crew = load_crew([t.imdb_id for t in titles])
    for rated in titles:
        is_series = "series" in rated.title_type.lower()
        for role, names_by_title in rated_crew.items():
            names = names_by_title.get(rated.imdb_id) or []
            if not names or (is_series and role == "director"):
                names = names + stored_crew.get(role, {}).get(rated.imdb_id, [])
            for name in names:
                name_id = name.lower()
                if name_id not in people_map:
                    people_map[name_id] = {"name_id": name_id, "name": name}
                title_people_rows.append(
                    {"imdb_id": rated.imdb_id, "name_id": name_id, "role": role}
                )

    # Persist everything to SQLite for subsequent GET requests, which read the previous results
    # until the new ones are complete
    with replacing_database() as new_db:
        save_scored(scored_candidates, new_db)
        write_rated_titles(titles, new_db)
        write_people(list(people_map.values()), title_people_rows, new_db)

    # Cache lightweight state only — large collections are in scored_candidates.db
    _state.update(
        model=model,
        feature_names=feature_names,
        taste_profile=taste,
        titles=titles,
        seen_ids=seen_ids,
    )
    # The new results are in place. What follows is tidying up, and a restart during it must not
    # make this a run that was cut off.
    run_record.end()
    if loaded is None or index_is_older_than_model():
        # T2.7: the index behind Find similar was made with another model, before this run or
        # before one that trained and then failed. Not dropped until the new titles are in place,
        # or a request in between would build it from the old ones, and last of all, because
        # this waits for a request that is building one.
        invalidate_leaf_cache()

    total = time.perf_counter() - pipeline_start
    logger.info("Pipeline finished in %.2fs", total)
    _set_progress(result="trained" if loaded is None else "scored")
    return response


def get_recommendations_from_db(
    filters: RecommendationFilters | None = None,
) -> RecommendationResponse:
    """Build recommendations by querying SQLite + computing explanations for top-N.

    This is the fast path for GET endpoints. It queries scored_candidates.db,
    then computes feature vectors and explanations only for the small result set.
    Falls back to loading the taste model from disk if _state["model"] is None
    (e.g. after a server restart that preserved the DB file).
    """
    from app.services.features import candidate_to_features
    from app.services.model import (
        explain_predictions,
        get_feature_importances,
        load_model_bundle,
    )
    from app.services.recommend import _explain_prediction, _find_similar_rated
    from app.services.scored_store import query_candidates

    settings = get_settings()
    rec_cfg = settings.recommendations
    cat_cfg = settings.categories

    model = _state["model"]
    feature_names = _state["feature_names"]
    taste = _state["taste_profile"]
    # Saved with the model, so neither a restart nor a run without training loses it
    mae = ((load_model_bundle() or {}).get("metrics") or {}).get("mae")

    rated_titles = _state["titles"]
    if not rated_titles:
        from app.services.scored_store import load_rated_titles

        rated_titles = load_rated_titles()
        # Cache them so subsequent GET requests skip the DB read, unless a run just ended.
        _state["titles"] = _state["titles"] or rated_titles

    # Read the ledger from disk instead of trusting _state alone: _state is
    # empty after a restart, so this path used to exclude nothing but dismissed
    # titles until the next run. The stored rated set covers a missing ledger.
    seen_ids = (
        load_seen_ledger() | {t.imdb_id for t in rated_titles} | (_state["seen_ids"] or set())
    )

    if model is None:
        loaded = load_taste_model()
        if loaded is None:
            raise ValueError("No scored results available. Run POST /recommendations first.")
        model, feature_names, taste = loaded
        _state.update(model=model, feature_names=feature_names, taste_profile=taste)

    dismissed = get_dismissed_ids()
    all_excluded = seen_ids | dismissed

    min_score = (
        filters.min_predicted_score
        if filters and filters.min_predicted_score is not None
        else rec_cfg.min_predicted_score
    )
    top_n_movies = (
        filters.top_n_movies
        if filters and filters.top_n_movies is not None
        else rec_cfg.top_n_movies
    )
    top_n_series = (
        filters.top_n_series
        if filters and filters.top_n_series is not None
        else rec_cfg.top_n_series
    )
    top_n_animation = (
        filters.top_n_anime if filters and filters.top_n_anime is not None else rec_cfg.top_n_anime
    )

    movie_cfg = cat_cfg.get("movie")
    series_cfg = cat_cfg.get("series")
    movie_types = movie_cfg.title_types if movie_cfg else ["movie", "tvMovie"]
    series_types = series_cfg.title_types if series_cfg else ["tvSeries", "tvMiniSeries"]

    # Movies and series leave out anime, which has its own list. They used to leave out the
    # genre Animation, so Coco or Arcane appeared in no list at all.
    movies_raw = query_candidates(
        filters=filters,
        title_types=movie_types,
        anime_only=False,
        exclude_anime=True,
        top_n=top_n_movies,
        dismissed_ids=all_excluded,
        min_score=min_score,
    )
    series_raw = query_candidates(
        filters=filters,
        title_types=series_types,
        anime_only=False,
        exclude_anime=True,
        top_n=top_n_series,
        dismissed_ids=all_excluded,
        min_score=min_score,
    )
    animation_raw = query_candidates(
        filters=filters,
        title_types=None,
        anime_only=True,
        top_n=top_n_animation,
        dismissed_ids=all_excluded,
        min_score=min_score,
    )

    importances = get_feature_importances(model, feature_names)

    # T1.5: load SHAP-capable bundle once (None when disabled / unavailable).
    shap_cfg = settings.model.shap
    bundle = load_model_bundle() if shap_cfg.enabled else None

    def _build(candidates_with_scores: list[tuple[CandidateTitle, float]]) -> list[Recommendation]:
        result = []
        if not candidates_with_scores:
            return result
        feats = [candidate_to_features(c, taste) for c, _ in candidates_with_scores]
        shap_contribs_list: list[list[tuple[str, float]]] | None = None
        if bundle is not None and bundle.get("shap_explainer") is not None:
            try:
                shap_contribs_list = explain_predictions(bundle, feats, top_k=shap_cfg.top_k)
            except Exception:  # noqa: BLE001
                shap_contribs_list = None
        for idx, (candidate, score) in enumerate(candidates_with_scores):
            fv = feats[idx]
            similar = _find_similar_rated(candidate, rated_titles)
            contribs = shap_contribs_list[idx] if shap_contribs_list else None
            result.append(
                Recommendation(
                    title=candidate.title,
                    title_type=candidate.title_type,
                    year=candidate.year,
                    genres=candidate.genres,
                    predicted_score=round(score, 2),
                    rank_score=candidate.rank_score,
                    imdb_rating=candidate.imdb_rating,
                    explanation=_explain_prediction(
                        fv,
                        importances,
                        candidate,
                        rated_titles,
                        similar,
                        shap_contribs=contribs,
                    ),
                    actors=candidate.actors[:3],
                    director=candidate.directors[0] if candidate.directors else None,
                    similar_to=similar,
                    language=candidate.language,
                    country_code=candidate.country_code,
                    imdb_id=candidate.imdb_id,
                    imdb_url=f"https://www.imdb.com/title/{candidate.imdb_id}",
                    num_votes=candidate.num_votes,
                )
            )
        return result

    return RecommendationResponse(
        movies=_build(movies_raw),
        series=_build(series_raw),
        anime=_build(animation_raw),
        model_accuracy=round(mae, 3) if mae else None,
    )


def ensure_datasets() -> str:
    """Download IMDB datasets if not present. Returns status message."""
    logger.info("Ensuring IMDB datasets are present")
    t0 = time.perf_counter()
    download_datasets()
    logger.info("Dataset check completed in %.2fs", time.perf_counter() - t0)
    return "Datasets ready."


def get_pipeline_status() -> PipelineStatus:
    """Return current pipeline state."""
    from app.services.candidates import datasets_ready as _datasets_ready
    from app.services.candidates import is_datasets_downloading
    from app.services.scored_store import get_scored_count, has_scored_results

    settings = get_settings()
    watchlist_path = PROJECT_ROOT / settings.data.watchlist_path
    progress = get_progress()

    return PipelineStatus(
        rated_titles_count=len(_state["titles"]) if _state["titles"] else 0,
        candidates_count=get_scored_count(),
        model_trained=_state["model"] is not None,
        last_run=run_record.last_success(),
        datasets_ready=_datasets_ready(),
        datasets_downloading=is_datasets_downloading(),
        watchlist_ready=watchlist_path.exists() and watchlist_path.stat().st_size > 0,
        scored_db_ready=has_scored_results(),
        pipeline_running=progress["running"],
        pipeline_step=progress["step"],
        pipeline_step_label=progress["step_label"],
        pipeline_error=progress["error"],
        pipeline_started_at=progress["started_at"],
        pipeline_result=progress["result"],
        unfinished_run=run_record.unfinished(),
        operator_enabled=operator_enabled(),
        open_to_everyone=open_to_everyone(),
    )
