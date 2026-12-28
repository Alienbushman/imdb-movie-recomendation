# Second opinion from a language model (optional)

A large language model can read the whole rating history and then rate a shortlist. Mixed into
the taste model's own ratings, this seems to improve the lists a little. At the very top the gain
can be chance (see "How much it helps"). This page tells how to use it without giving the app an
API key.

The app never calls a language model. If `data/second_opinion.csv` exists, the next run mixes
its ratings into the expected rating of the titles in it (`ranking.second_opinion_weight`,
default 0.67). Without the file nothing changes. Titles that are not in the file keep the taste
model's own rating, unless the file has another entry of the same work
(`app/services/double_entries.py`).

A language model rates more strictly than the taste model. The rating on the card keeps that. For
the order, its ratings are first moved to the taste model's level. Otherwise a title would drop
only because it was judged, and new releases that are not in the file yet would take its place.
This holds for the three lists. The person page, *Best Match* under *Find similar* and the minimum
score go by the rating on the card, so there a judged title still comes a little later.

## Steps

1. Run the recommender once, so there are scored titles to choose from.
2. Write the questions:

   ```bash
   uv run python -m app.second_opinion ask
   ```

   This writes `data/second_opinion/films.txt` (700 films) and `series.txt` (350 series and
   250 anime). Each file holds the instructions, every rating and the candidates.
3. Give each file to a language model and save its answer next to it as `films_answer.txt` and
   `series_answer.txt`. In Claude Code, from the project folder:

   > Read data/second_opinion/films.txt to the end (it is long, so in parts), do what it says
   > and save the answer.

   Use a separate conversation per file.
4. Turn the answers into the file the app reads:

   ```bash
   uv run python -m app.second_opinion read
   ```

5. Start a forced run: press *Retrain Model* on the page, or call
   `POST /api/v1/recommendations?force=true`. A plain run only returns the stored lists. For a
   server, copy `data/second_opinion.csv` into its `data/` folder first.

Repeat after a few dozen new ratings, or when new releases should be judged.

## What it costs and what it sends

The question files contain the **complete rating history**. Whoever runs the model sees it.
Both files and the result are git-ignored; keep them out of the repository.

Each file is about 80,000 tokens, and the answers are short.

## How much it helps

Measured by going back to past dates, showing the model only the ratings from before, and counting
how many of the shown titles the user rated 8 or higher (loved) or 5 or lower (disliked) in the
period that followed. Only titles released by then take part, and each counts once. 160 titles are
shown in all: 20 films, 10 series and 10 anime at each of four dates.

| Order | first test: loved / disliked | repeat at other dates: loved / disliked |
|---|---|---|
| Taste model with the second opinion mixed in | 31 / 4 | 30.5 / 3.5 (mean of two runs) |
| Taste model alone (the default) | 25 / 3 | 27 / 3 |
| IMDb rating with the same pick step | 24 / 3 | 25 / 4 |
| Most votes | 22 / 9 | 23 / 5 |
| IMDb Top-250 formula | 22 / 1 | 16 / 1 |

The second opinion added 6 loved titles in the first test (95% interval -2 to +14) and 3.5 in the
repeat (-2.5 to +9.5), so among 160 titles the gain can be chance. With 360 titles shown it added
10 (+1 to +19) and 9 (0 to +18). The two tests cover much the same years, so they do not confirm
each other independently. Two separate runs of the same question file agree closely (rank
correlation 0.92 to 0.94).

The final check used one more date and the newest 215 ratings (see `eval/README.md`). There an
earlier version of the taste model found 10 loved titles among 40 shown and 12 with the second
opinion, and among 90 shown 13 and 21. Then two errors in the taste model were corrected, and on
the same ratings most of the gain was gone: 11 and 11, and 15 and 18. The move to the taste model's
level (see above) was added when this was already known. With it, the counts are 11 and 13, and 15
and 20 (+5, interval 0 to +10). Those repeats confirm nothing. The language model's ratings
themselves were no better than the plain IMDb rating there. What it adds is mostly a sense of which
titles suit this user.

What else is known:

- No gain has been shown for titles released after the date of the question file. Refresh it when
  new releases matter.
- A small model is not good enough: the smallest one tried predicted ratings worse than the plain
  IMDb rating.
- With the ratings shuffled, the large model did much worse, so it does use the history and not
  only what it knows about famous titles.
- The model has read about these titles, including how they were received, and some of that was
  written after the dates used in the test. The real gain may be a little smaller.
