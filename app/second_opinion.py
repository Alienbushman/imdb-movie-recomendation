"""Ask a language model for a second opinion on the best candidates.

    uv run python -m app.second_opinion ask    # writes the questions
    ...give each question file to a language model, save its answer next to it...
    uv run python -m app.second_opinion read   # answers -> data/second_opinion.csv

See docs/second_opinion.md. Everything it writes is personal and git-ignored.
"""

from __future__ import annotations

import csv
import random
import re
import sys

from app.core.config import PROJECT_ROOT
from app.models.schemas import CandidateTitle, RatedTitle
from app.services.dismissed import get_dismissed_ids
from app.services.ingest import load_seen_ledger, load_watchlist
from app.services.scored_store import has_scored_results, query_candidates
from app.services.second_opinion import PATH

FOLDER = PROJECT_ROOT / "data" / "second_opinion"
FILMS, SERIES = ["movie", "tvMovie"], ["tvSeries", "tvMiniSeries"]
# Films apart from the rest: they never share a list. (types, anime only, how many)
QUESTIONS = {
    "films": [(FILMS, False, 700)],
    "series": [(SERIES, False, 350), (None, True, 250)],
}
KINDS = {"movie": "film", "tvmovie": "TV film", "tvseries": "series", "tvminiseries": "mini-series"}

INSTRUCTIONS = """\
Predict how one person would rate titles they have not seen.

Below are {rated} films and series this person has rated from 1 to 10 (rating | year they rated \
it | title, year, type; genres; IMDb rating/votes; makers). After the line "CANDIDATE TITLES" \
come {asked} titles they have not rated. A recommender wants to know which of them to put at the \
top of a list for this person.

For each candidate give two numbers:
- The EXPECTED rating this person would give after watching it, with one decimal.
- How likely this person is to pick it to watch at all, as a whole number from 0 (never) to 9 \
(almost certainly), judged from the kinds of titles they have rated.

Work like this:
1. Study the rated list. Find where this person departs from the IMDb average: which franchises, \
directors, writers, actors, tones, themes, eras, countries and formats they rate higher or lower \
than the crowd, and how generous they are overall.
2. For each candidate, combine that with what you generally know about the title (tone, themes, \
pacing, style, reputation, who tends to love or hate it, sequels and remakes of things in the \
rated list).
3. Pull uncertain ratings toward what this person usually gives titles of that kind; go far from \
it only when the evidence is strong. Avoid ties where you can. A plain sort by IMDb rating is \
hard to beat, so do not ignore the IMDb rating and do not simply copy it.

Answer with every id exactly once, separated by spaces, as id:rating/pick, for example c000:7.4/6. \
Save the answer as {answer}.
"""


def _line(title: RatedTitle | CandidateTitle) -> str:
    kind = title.title_type.lower().replace(" ", "")
    parts = [
        f"{title.title} ({title.year or '?'}) {KINDS.get(kind, title.title_type)}",
        ",".join(title.genres),
        f"IMDb {title.imdb_rating}/{title.num_votes / 1000:.0f}k",
        " & ".join(title.directors[:2]),
    ]
    return "; ".join(parts)


def ask() -> None:
    if not has_scored_results():
        raise SystemExit("No scored titles. Run the recommender once first.")
    rated = sorted(load_watchlist(), key=lambda t: t.date_rated or "")
    history = [f"{t.user_rating} | {(t.date_rated or '?')[:4]} | {_line(t)}" for t in rated]
    skip = {t.imdb_id for t in rated} | load_seen_ledger() | get_dismissed_ids()
    FOLDER.mkdir(parents=True, exist_ok=True)
    for name, parts in QUESTIONS.items():
        titles = [
            candidate
            for types, anime, count in parts
            for candidate, _ in query_candidates(
                filters=None,
                title_types=types,
                anime_only=anime,
                exclude_anime=not anime,
                top_n=count,
                dismissed_ids=skip,
                min_score=1.0,
            )
        ]
        random.Random(0).shuffle(titles)  # best first would give away the taste model's opinion
        answer = FOLDER / f"{name}_answer.txt"
        answer.unlink(missing_ok=True)  # an old answer belongs to an old question
        text = INSTRUCTIONS.format(rated=len(rated), asked=len(titles), answer=answer.name)
        candidates = [f"c{i:03d} | {_line(t)}" for i, t in enumerate(titles)]
        text += "\nRATED TITLES, oldest first\n" + "\n".join(history)
        text += "\n\nCANDIDATE TITLES. id | title\n" + "\n".join(candidates) + "\n"
        (FOLDER / f"{name}.txt").write_text(text, encoding="utf-8")
        ids = "\n".join(t.imdb_id for t in titles)
        (FOLDER / f"{name}_ids.txt").write_text(ids, encoding="utf-8")
        print(f"{FOLDER / name}.txt: {len(titles)} titles to rate, answer goes to {answer.name}")


def read() -> None:
    rows: list[tuple[str, str, str]] = []
    for name in QUESTIONS:
        answer = FOLDER / f"{name}_answer.txt"
        if not answer.exists():
            raise SystemExit(f"{answer} is missing.")
        ids = (FOLDER / f"{name}_ids.txt").read_text(encoding="utf-8").split()
        found = re.findall(r"\bc(\d+):(\d+(?:\.\d+)?)/(\d)\b", answer.read_text(encoding="utf-8"))
        given = {int(i): (rating, pick) for i, rating, pick in found if int(i) < len(ids)}
        print(f"{answer.name}: {len(given)} of {len(ids)} titles answered")
        if len(given) < 0.9 * len(ids):
            raise SystemExit("More than a tenth is missing. Nothing written.")
        rows += [(ids[i], *values) for i, values in sorted(given.items())]
    with open(PATH, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["imdb_id", "rating", "pick"])
        writer.writerows(rows)
    print(f"{PATH}: {len(rows)} titles. Start a forced run (?force=true) to use them.")


if __name__ == "__main__":
    commands = {"ask": ask, "read": read}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        raise SystemExit(__doc__)
    commands[sys.argv[1]]()
