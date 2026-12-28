"""Offline evaluation: does the model beat the IMDb rating, and would its lists have worked?

Usage:
    uv run python -m eval.run_eval                  # everything, about two minutes
    uv run python -m eval.run_eval --reserve 200    # ignore the newest 200 ratings
    uv run python -m eval.run_eval --json out.json  # explicit output file

1. **Ratings.** The model is refitted on part of the ratings and predicts the rest: five
   random folds, and five steps forward in time over the second half of the history. The
   plain IMDb rating is always shown next to it, with an interval on the difference. A
   change that does not beat the IMDb rating has learned nothing about this user.
2. **Lists.** The model and the order of the lists are replayed at five past dates. Of the
   titles shown, how many did the user go on to rate 8 or higher, or 5 or lower? Compared with
   orders that need no taste model at all, such as the titles with the most votes. Left out:
   titles under 1,000 votes, the lowest score shown, the diversity step, the second opinion,
   and that a work which IMDb lists twice takes one place only.
3. **The current list.** Coverage, diversity and novelty of what is in the scored database.

The saved model is never evaluated: it was fitted on every rating, so its answers for rated
titles are partly memory. An earlier version of this script used the saved model, whose averages
per director held the tested ratings as well, and read 0.58 where about 0.4 was true.

Keep some ratings out of sight while trying ideas (``--reserve``) and look at them once, at
the end. Whatever is measured often enough on the same ratings starts to look good on them.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

# Allow running as `python eval/run_eval.py` from project root, too.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.config import PROJECT_ROOT, get_settings  # noqa: E402
from app.models.schemas import FeatureVector, RatedTitle  # noqa: E402
from app.services.candidates import load_candidates_from_datasets  # noqa: E402
from app.services.eval_metrics import (  # noqa: E402
    catalog_coverage,
    diversity,
    novelty,
    spearman_corr,
)
from app.services.features import candidate_to_features, held_out_to_features  # noqa: E402
from app.services.ingest import load_watchlist  # noqa: E402
from app.services.model import fit_titles, gives_ratings, predict_scores  # noqa: E402
from app.services.plausibility import VOTES_HALFWAY, rank_scores  # noqa: E402
from app.services.rating_model import ImdbLine  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("eval")

STEPS = 5
LOVED, DISLIKED = 8, 5
Split = tuple[list[int], list[int]]


def forward_splits(n: int, steps: int = STEPS) -> list[Split]:
    """Train on everything before a date, test on what came next. Titles sorted by date."""
    edges = np.linspace(n // 2, n, steps + 1).astype(int)
    return [(list(range(a)), list(range(a, b))) for a, b in zip(edges[:-1], edges[1:])]


def random_splits(n: int, folds: int = STEPS, seed: int = 0) -> list[Split]:
    part = np.random.default_rng(seed).permutation(n) % folds
    return [
        (np.where(part != f)[0].tolist(), np.where(part == f)[0].tolist()) for f in range(folds)
    ]


def rating_check(titles: list[RatedTitle], splits: list[Split]) -> dict[str, float]:
    """Mean Spearman per split for the model and the IMDb rating, and their difference."""
    parts = []
    for train, test in splits:
        model, names, taste = fit_titles([titles[i] for i in train])
        held_out = [titles[i] for i in test]
        features = [held_out_to_features(t, taste) for t in held_out]
        parts.append(
            (
                np.array([t.user_rating for t in held_out], dtype=float),
                np.array(predict_scores(model, names, features)),
                np.array([t.imdb_rating for t in held_out], dtype=float),
            )
        )
    parts = [(y, p, np.where(np.isfinite(b), b, np.nanmean(b))) for y, p, b in parts]

    def gains(draw) -> tuple[float, float]:
        rows = [(spearman_corr(y[i], p[i]), spearman_corr(y[i], b[i])) for (y, p, b), i in draw]
        model_mean, imdb_mean = np.mean(rows, axis=0)
        return float(model_mean), float(imdb_mean)

    model_mean, imdb_mean = gains([(part, slice(None)) for part in parts])
    rng = np.random.default_rng(0)
    boot = []
    for _ in range(400):
        m, b = gains([(part, rng.integers(0, len(part[0]), len(part[0]))) for part in parts])
        boot.append(m - b)
    low, high = np.percentile(boot, [2.5, 97.5])
    errors = np.concatenate([y - p for y, p, _ in parts])
    return {
        "spearman": model_mean,
        "imdb_spearman": imdb_mean,
        "gain": model_mean - imdb_mean,
        "gain_low": float(low),
        "gain_high": float(high),
        "rmse": float(np.sqrt(np.mean(errors**2))),
    }


def _tabs(pool: list[FeatureVector], scores: np.ndarray, sizes: tuple[int, int, int]) -> list[int]:
    """Row numbers of what the three lists would show for these scores."""
    shown: list[int] = []
    # Equal scores go in random order. The titles that can count come first in the pool, so
    # they would win every tie, and the best scores are often cut off at the same 10.
    order = np.lexsort((np.random.default_rng(0).permutation(len(pool)), -scores))
    anime = np.array([fv.is_anime for fv in pool])
    series = np.array(
        [bool(fv.type_flags["type_tvseries"] or fv.type_flags["type_tvminiseries"]) for fv in pool]
    )
    for size, wanted in zip(sizes, (~anime & ~series, ~anime & series, anime)):
        shown.extend(order[wanted[order]][:size].tolist())
    return shown


def replay(
    titles: list[RatedTitle], reserved: Sequence[RatedTitle] = (), min_votes: int = 1000
) -> dict[str, dict[str, int]]:
    """What the lists would have contained at past dates, judged by the later ratings.

    A title counts if it was rated in the step right after the date. Titles rated later than
    that, and the reserved ones, compete like the rest of the catalogue and never count:
    leaving them out would clear the way for the others. Few titles can count at all, so
    compare the rows. Votes and IMDb ratings are today's, for every row alike.
    """
    rec, limits = get_settings().recommendations, get_settings().imdb_datasets
    sizes = (rec.top_n_movies, rec.top_n_series, rec.top_n_anime)
    rated = [*titles, *reserved]
    candidates, *_ = load_candidates_from_datasets({t.imdb_id for t in rated})
    candidates = [c for c in candidates if c.num_votes >= min_votes]
    types = {t.lower() for t in limits.include_title_types}
    totals: dict[str, dict[str, int]] = {}
    for train, test in forward_splits(len(titles)):
        past = [titles[i] for i in train]
        year = int(str(titles[test[0]].date_rated)[:4])
        later = [
            i
            for i in range(test[0], len(rated))
            if rated[i].title_type.lower().replace(" ", "") in types
            and rated[i].num_votes >= min_votes
            and rated[i].imdb_rating >= limits.min_rating
            and limits.min_year <= rated[i].year <= year
        ]
        model, names, taste = fit_titles(past)
        pool = [held_out_to_features(rated[i], taste) for i in later]
        pool += [candidate_to_features(c, taste) for c in candidates if (c.year or 0) <= year]
        expected = predict_scores(model, names, pool)
        votes = np.array([fv.num_votes for fv in pool], dtype=float)
        imdb = np.array([fv.imdb_rating for fv in pool])
        line = ImdbLine(
            np.array([t.imdb_rating for t in past], dtype=float),
            np.array([t.user_rating for t in past], dtype=float),
            np.ones(len(past)),
        )
        ranks = rank_scores(past, pool, expected) if gives_ratings(model) else expected
        orders = {
            "recommended": np.array(ranks),
            "IMDb rating, same order": np.array(rank_scores(past, pool, line.predict(imdb))),
            "predicted score alone": np.array(expected),
            "IMDb Top-250 formula": (votes * imdb + VOTES_HALFWAY * 7) / (votes + VOTES_HALFWAY),
            "most votes": votes,
        }
        for name, scores in orders.items():
            shown = [later[i] for i in _tabs(pool, scores, sizes) if i < len(later)]
            hits = [rated[i].user_rating for i in shown if i <= test[-1]]
            row = totals.setdefault(name, {"shown": 0, "watched": 0, "loved": 0, "disliked": 0})
            row["shown"] += sum(sizes)
            row["watched"] += len(hits)
            row["loved"] += sum(r >= LOVED for r in hits)
            row["disliked"] += sum(r <= DISLIKED for r in hits)
    return totals


def _current_list(top_n: int) -> dict[str, float]:
    """Beyond-accuracy metrics on the top of the scored database, empty if there is none."""
    path = PROJECT_ROOT / get_settings().data.cache_dir / "scored_candidates.db"
    if not path.exists():
        return {}
    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute(
            "SELECT imdb_id, num_votes FROM scored_candidates WHERE num_votes > 0 "
            "ORDER BY COALESCE(rank_score, predicted_score) DESC"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()
    if not rows:
        return {}
    max_log = max(math.log10(votes) for _, votes in rows) or 1.0
    popularity = {imdb_id: math.log10(votes) / max_log for imdb_id, votes in rows}
    top = [imdb_id for imdb_id, _ in rows[:top_n]]
    try:
        from app.services.similar import compute_similarity_by_id

        spread = diversity(top[:50], compute_similarity_by_id)
    except Exception:  # noqa: BLE001 - a fresh checkout has no model to compare titles with
        spread = float("nan")
    return {
        "novelty": novelty(top, popularity),
        "catalog_coverage": catalog_coverage([top], total_catalog_size=len(popularity)),
        "diversity": spread,
    }


def run(reserve: int = 0, top_n: int = 100, out_path: Path | None = None) -> dict:
    titles = sorted(load_watchlist(), key=lambda t: (t.date_rated or "", t.imdb_id))
    titles, reserved = titles[: len(titles) - reserve], titles[len(titles) - reserve :]
    if len(titles) < 100:
        raise SystemExit("Fewer than 100 ratings to evaluate on.")
    metrics = {
        "objective": get_settings().model.objective,
        "ratings": len(titles),
        "reserved": reserve,
        "random_folds": rating_check(titles, random_splits(len(titles))),
        "forward_in_time": rating_check(titles, forward_splits(len(titles))),
        "lists": replay(titles, reserved),
        "current_list": _current_list(top_n),
        "generated_at": datetime.now(UTC).isoformat(),
    }
    _print(metrics)
    if out_path is None:
        out_dir = PROJECT_ROOT / "data" / "eval_results"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    out_path.write_text(json.dumps(metrics, indent=2))
    print(f"\nWritten to {out_path}")
    return metrics


def _print(metrics: dict) -> None:
    print(f"\n{metrics['ratings']} ratings, objective {metrics['objective']}")
    print("\nPredicting held-out ratings (rank correlation, higher is better)")
    print(f"  {'':18s}{'model':>7s}{'IMDb':>7s}   difference (95% interval)")
    for name in ("random_folds", "forward_in_time"):
        r = metrics[name]
        print(
            f"  {name.replace('_', ' '):18s}{r['spearman']:7.3f}{r['imdb_spearman']:7.3f}"
            f"   {r['gain']:+.3f} ({r['gain_low']:+.3f} to {r['gain_high']:+.3f})"
        )
    print("\nLists replayed at five past dates: what became of the titles shown")
    print(f"  {'':24s}{'shown':>7s}{'watched':>9s}{'loved':>7s}{'disliked':>10s}")
    for name, r in metrics["lists"].items():
        row = f"{r['shown']:7d}{r['watched']:9d}{r['loved']:7d}{r['disliked']:10d}"
        print(f"  {name:24s}{row}")
    for name, value in metrics["current_list"].items():
        print(f"  current list, {name}: {value:.4f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Offline eval for the IMDB recommender.")
    parser.add_argument(
        "--reserve", type=int, default=0, help="Leave the newest N ratings out completely."
    )
    parser.add_argument("--top-n", type=int, default=100, help="Top-N for beyond-accuracy metrics.")
    parser.add_argument("--json", type=Path, default=None, help="Optional output JSON path.")
    args = parser.parse_args()
    run(reserve=args.reserve, top_n=args.top_n, out_path=args.json)
