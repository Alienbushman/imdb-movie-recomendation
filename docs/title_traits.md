# Title descriptions

The taste model reads 31 traits (0-9) and 130 topic tags per title, on top of IMDb's
metadata. On ratings held out at random they are the largest improvement measured. On ratings
made later than the training data their part is small and not certain (see "How much they help").
`app/services/title_traits.py` loads them, `app/services/features.py` turns them into columns.

## The two files

| File | Holds | In git |
|------|-------|--------|
| `app/data/title_traits.csv.gz` | 8,178 titles above a public popularity bar: films from 30,000 votes, series from 20,000, anime from 2,000, all from 1970 on with an IMDb rating of 5.0 or more. Votes and anime list as of April 2026 | yes |
| `data/title_traits_extra.csv.gz` | Anything else worth describing, in practice titles the user rated that fall below that bar | **no**, git-ignored: its contents show what was rated |

Format: a header `imdb_id,traits,topics`, then one row per title: the ID, 31 digits in the order
below, and the tags separated by spaces. The extra file is optional. A title in neither file is
"unknown" to the model, never "zero on everything". When a deployment has its own `data/` folder,
copy the extra file there by hand.

Most of the catalogue has no description: about 1 title in 20, and 1 in 8 of those with 1,000
votes or more, has one. The rest gets its expected rating from public facts alone.

## Where the rows come from

Claude Opus 5.6 wrote them once, in December 2026, from general knowledge of each title. It saw
the title, year, type, genres and makers. It saw no rating, vote count or anything about a user.
Checks that were done:

- A second table, made by the same model with the same definitions in a fresh run, agrees with
  the first (median rank correlation 0.93 per trait) and gives the same gain. It shows that the
  rows are repeatable. It is not an independent opinion.
- The lines the writer was given do not show which titles were rated (AUC 0.51, where 0.50 is
  chance). The finished rows do differ, because the user picks certain kinds of titles. That is
  why the pick model in `plausibility.py` must not read them.
- A smaller model knows less: Haiku's own guesses did not beat the IMDb rating.

## How much they help

Rank correlation with held-out ratings:

| | held out at random | made later than the training data |
|---|---|---|
| the model | 0.47 | 0.48 |
| the same model, descriptions left blank | 0.39 | 0.46 |
| trained without descriptions | 0.41 | 0.44 |
| without its trees, so without descriptions | 0.39 | 0.48 |
| the IMDb rating | 0.35 | 0.43 |

The later ratings are predicted in five steps, from 2014 on. `eval.run_eval` starts a little
earlier and gets 0.47 for the model and 0.42 for the IMDb rating.

For ratings held out at random they help clearly: +0.08 over the model without its trees (95%
interval 0.06 to 0.11). For later ratings that gain is gone (+0.005, interval -0.025 to +0.035):
there the descriptions do no more than keep the trees from doing harm. On the newest 215 ratings,
the final check, the model did no better with its trees than without them either (0.51 against
0.55, within the noise).

The later ratings are the honest test. Random folds flatter anything that links titles rated in
one sitting. No gain has been shown for films alone, series, anime, or titles that were less than
two years old when they were rated.

Two limits. The writer knows how a title's reputation turned out, so a replay of the past is
slightly flattering. And it knows little about titles released after its training data ends, so
new releases gain least.

## Describing more titles

Needed now and then, for new releases. Give the model batches of about 340 lines
`id | title (year) type; genres; makers` with these instructions, and append the rows:

> For every line, 31 whole numbers from 0 (none at all) to 9 (as much as any title in
> existence), in exactly this order:
>
> 1. dark: how bleak or dark the tone is
> 2. comedy: how much it sets out to be funny
> 3. crude: crude, gross-out, stoner or raunchy humour
> 4. absurd: satire, parody or absurdism
> 5. talk: driven by sharp dialogue and wit rather than events
> 6. cerebral: ideas, puzzles, mind-bending or philosophical content
> 7. twist: mystery and plot twists
> 8. tension: suspense and thriller tension
> 9. scare: horror and scares
> 10. gore: graphic violence
> 11. action: action and spectacle
> 12. pace: 0 is a slow burn, 9 is very fast
> 13. sentiment: tear-jerking, heart-warming or sentimental
> 14. romance: weight of the love story
> 15. psych: psychological depth and character study
> 16. antihero: criminal, villainous or morally grey lead
> 17. scifi: strength of the science-fiction concept
> 18. fantasy: magic, myth, fairy tale or the supernatural
> 19. real: grounded, realistic or based on true events
> 20. prestige: awards, critical canon, serious reputation
> 21. cult: cult or niche fan following
> 22. blockbuster: mass-market mainstream appeal
> 23. family: suitable for and aimed at children or families
> 24. art: arthouse, experimental or formally unusual
> 25. message: social or political message in the foreground
> 26. sequel: 0 is a stand-alone original, 5 is a first sequel or adaptation of a known brand, 9 is a late sequel, reboot or spin-off
> 27. polarising: how strongly audiences split on it
> 28. teen: teenage or high-school focus and audience
> 29. fun: easy, entertaining watch versus demanding watch (9 is pure fun)
> 30. craft: your own judgement of overall quality, whatever its popularity
> 31. known: how well you know this exact title (0 not at all, 9 very well)
>
> Then the topic tags that clearly apply, usually 4 to 9, most important first, only from this list:
>
> time_travel dystopia post_apocalypse space_opera aliens ai_robots virtual_reality
> parallel_worlds memory_identity superhero superpowers chosen_one power_fantasy magic_school
> sword_sorcery fairy_tale mythology vampires zombies ghosts demons_possession creature
> slasher serial_killer body_horror torture found_footage psychological_breakdown
> unreliable_narrator twist_ending conspiracy heist con_artist gangster drugs prison courtroom
> detective spy assassin revenge vigilante western martial_arts war ww2 politics journalism
> business_finance biography sports music_scene musical dance food road_trip coming_of_age
> high_school college stoner sex_comedy romcom love_story erotic lgbtq family_drama parenthood
> marriage grief mental_illness addiction religion social_justice female_lead buddy_duo
> ensemble misfit_outsider genius_lead villain_lead workplace hospital police military
> small_town survival disaster animals kids_adventure christmas parody mockumentary sketch
> sitcom adult_animation stop_motion anthology isekai shonen_battle slice_of_life harem_ecchi
> mecha death_game game_adaptation comic_adaptation novel_adaptation remake late_sequel
> prequel spin_off documentary_argument true_crime period_piece british_humour deadpan
> dark_comedy gross_out whimsical nihilistic uplifting nostalgic one_location nonlinear
> mind_bending slow_burn low_budget visually_striking cult_classic critics_hated critics_loved
> fans_disappointed
>
> - Describe the actual title from what you know about it, not from its genre label. For a series,
>   describe the series as a whole.
> - Use the whole number range and make real distinctions between similar titles.
> - Only tags a fan of the title would agree are a real part of it.
> - Leave out a title you do not know. Do not guess from its genre, makers or name.

The shipped rows were written with a softer last rule (guess, and say so through a low "known"
score). In a test with descriptions swapped for those of similar titles, a wrong description was
worse than none, so new rows should be left out instead. Only 31 of the 8,178 rows have a "known"
score of 3 or less.

Never show the writer a rating, and never describe only the titles that were rated. If having a
description means "was rated", the model learns that instead of taste.
`tests/test_title_traits.py` checks the shipped file. Retrain afterwards (`retrain=true`).
