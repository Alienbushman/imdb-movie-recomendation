# Offline evaluation

Run this before and after every change to the model or the ordering.

```bash
uv run python -m eval.run_eval                  # everything, a few minutes
uv run python -m eval.run_eval --reserve 200    # leave the newest 200 ratings out
uv run python -m eval.run_eval --json out.json  # explicit output file
```

Results are also written to `data/eval_results/{timestamp}.json`.

## What it answers

**1. Does the model beat the plain IMDb rating?** The model is refitted on part of the ratings
and predicts the rest: five random folds, then five steps forward in time. The number is
Spearman's rank correlation, shown for the model, for the IMDb rating, and as a difference with a
95% interval. If the interval includes zero, the change has not been shown to help.

**2. Would the lists have worked?** The model and the order of the lists are replayed at five past
dates. Of the titles shown, how many did the user go on to rate 8 or higher, or 5 or lower? The
other rows need no taste model: the IMDb rating put through the same pick step, IMDb's Top-250
formula, and simply the titles with the most votes. A list that does not beat them owes its hits to
popularity. The replay skips the second opinion, which knows every rating, and small things such as
the lowest score shown.

**3. What is in the current list?** Coverage, diversity and novelty of the scored database.

## Where things stand (December 2026)

With the newest 215 ratings left out (`--reserve 215`):

| Predicting held-out ratings | model | IMDb rating | difference (95% interval) |
|---|---|---|---|
| random folds | 0.471 | 0.346 | +0.125 (+0.091 to +0.154) |
| forward in time | 0.468 | 0.418 | +0.050 (+0.006 to +0.099) |

| 200 titles shown at five past dates | loved | disliked |
|---|---|---|
| recommended | 35 | 3 |
| IMDb rating, same order | 34 | 4 |
| most votes | 34 | 4 |
| IMDb Top-250 formula | 24 | 2 |
| predicted score alone | 6 | 1 |

So the model predicts ratings a little better than IMDb does, and least so for recent years. The
lists owe their hits to the pick step. The taste model has not been shown to add loved titles.

**Final check.** The newest 215 ratings (March 2024 to April 2026) were part of a first round of
rough tests, then set aside. No setting was chosen on them. The finished model met them once:

| Newest 215 ratings | rank correlation |
|---|---|
| IMDb rating | 0.554 |
| the model without its trees (the adjusted IMDb rating alone) | 0.552 |
| the model | 0.513 |
| the lambdarank model it replaces | 0.431 |

There the model did **not** beat the IMDb rating (-0.041, interval -0.115 to +0.027). The IMDb
rating alone has become a better guide over the years, from 0.30 for the ratings of 2013 to 0.55
now, which leaves a taste model less and less to add. The lists did hold up: 10 loved titles among
40 shown, against 2 with the model it replaces.

A code review after that found two calculation errors: predictions sat about 0.2 below the user's
average, and one rated title without votes shifted what was expected of little-known titles. Both
are corrected. On the same 215 ratings the corrected model gets 0.510 and 11 loved titles. That
repeats the check, it is not a second one.

Those ratings have been looked at now. The next clean test needs newer ones.

## Rules learned the hard way

- **Never evaluate the saved model.** It was fitted on every rating. An earlier version of this
  script did, with a model whose averages per director held the tested ratings as well. It
  reported 0.58 where the honest figure was about 0.4, below the IMDb rating's 0.50.
- **Rebuild everything computed from ratings inside each split.** A held-out film used to sit in
  its own director's average. `tests/test_rating_model.py` turns the held-out ratings upside down
  and checks that the predictions do not move.
- **Always look at the IMDb rating next to the model.** Without it, 0.4 looks like a result.
- **Trust the forward steps more than the random folds.** People rate related titles in one
  sitting, so a random fold can look up part of the answer. New ratings have no such help.
- **Do not decide by NDCG@10, MAP or MRR.** On about 400 held-out titles NDCG@10 hangs on a
  handful of tens (interval 0.24 to 0.63 for one and the same ranking). MAP and MRR read close to
  1.0 for almost anything, because two thirds of the ratings count as relevant.
- **Read the lists, too.** Held-out ratings say little about the obscure part of the catalogue:
  the median rated title has over 100,000 votes, the median candidate a few hundred.
- **Use `--reserve` while trying ideas**, and look at the reserved ratings once, at the end.

## Tests

`tests/test_run_eval.py` covers the splits and the replay, `tests/test_eval_metrics.py` the metrics.
