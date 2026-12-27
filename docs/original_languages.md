# Original languages

The language on a card and the language filter mean the language a title was made in. IMDb's files
do not have it. They list the titles it was released under, country by country, and many countries
keep the original title of a foreign film. Up to version 4 of the catalogue, rules on that list
decided. They called most Indian films English and *The Intouchables* Japanese.

Now a table decides, and a small rule guesses what the table does not have. Both are in
`app/services/original_languages.py`.

## The table

`app/data/original_languages.csv.gz`: a header `imdb_id,language`, then one row per title, sorted,
with an ISO 639 code. It holds all 201,157 films, series, mini-series and TV films that had 100
votes or more in April 2026, except adult titles.

**Never add a title because it was rated.** This repository is public. The table shows nothing about
anyone's ratings as long as public facts alone decide what is in it.

Some codes stand for more than one language, because the makers of the table could not tell them
apart reliably, and because the filter should find all of them under one name:

- `zh`: Mandarin, Cantonese, Hokkien.
- `sh`: Bosnian, Croatian, Montenegrin, Serbian.
- `no`: both kinds of Norwegian.
- `zxx`: nobody speaks, or only in an invented language. The app shows no language for such a title.

### Where the rows come from

Made in December 2026:

1. Claude Opus 5.6 named the language of 8,911 titles from what it knows about them. It saw title,
   original title, year, type, genres, makers and the first cast members, and no votes or ratings.
   These were a random selection and every title with 1,000 votes or more that a first version of
   step 2 was not sure about. Titles that stayed doubtful got a second opinion that did not know the
   first.
2. A model learned from these labels and named the language of the others. It reads which countries
   list a title under its original title, in which languages its makers and cast have worked
   otherwise, and how the title is spelled.
3. Claude went through the 56,407 titles with 1,000 votes or more that had their language from the
   model, listed by language, and looked for wrong ones. It objected to 576, and 564 of these were
   corrected, the unclear ones (215) after a web search. To see how much this check misses, 284
   known mistakes were hidden in the lists: it found 282 of them and always named the right
   language.
4. The model learned again, now from the checked titles too, and decided on the titles with fewer
   votes.

### How often it is right

Measured on 1,670 titles picked at random. They went through the steps above like all others, but
the model did not learn from them. Two groups of agents had named their languages independently.
Where they disagreed, others decided, with a web search if needed. 30 titles nobody could settle are
left out.

| Votes | Old rules | Table | Foreign titles, old rules | Foreign titles, table |
|-------|-----------|-------|---------------------------|-----------------------|
| 10,000 and more | 79.8% | 100% | 21.5% | 100% |
| 1,000 to 9,999 | 62.2% | 99.8% | 34.0% | 100% |
| 100 to 999 | 62.3% | 95.9% | 43.3% | 94.5% |

The same kind of language model judged the test titles and the others. Mistakes both would make do
not show here. The shipped table has the settled answers for the test titles, so it cannot be
measured on them again.

What is still wrong is mostly among titles with fewer than 1,000 votes: two languages of one country
(Hindi or Punjabi, Spanish or Basque), documentaries and films in several languages.

## Titles the table does not have

Mostly titles that came out or got their hundredth vote later. `guess` gives points and takes the
language with the most:

| Sign | Points |
|------|--------|
| In which languages the makers and the cast have worked, on average | 8, times the share |
| A country that makes films in the language lists the title under its original title | 4 |
| Such a country lists it only under another title | 2 |
| English | 1 |

With the test titles taken out of the table, this names the right language for 96.8% of them, and
for 94.2% of those from 2022 or later. Where no person is known (2% of them), it mostly says English.
A title without any sign gets no language.

Rated titles are not guessed at. One that is not in the table keeps the language it was given while
it was unrated, for people's pages and the profile. If it was rated before that, it has none.

## Extending the table

Worth doing now and then, because the table knows more than the rule. Take titles by public facts
alone, for example everything new with 1,000 votes, and give a language model lines like
`number | title | original title | year | type | genres | makers | cast` with these instructions:

> The original language is the one most of the dialogue or narration is spoken in, in the version
> the makers first released.
>
> - Co-productions: the language of most of the dialogue, not the home of the director or the money.
> - Animation: the language of the original production. Anime is `ja`. A cartoon made first in English
>   is `en` even if a French or Canadian studio drew it.
> - Silent films: the language of the original intertitles. No words at all, or only invented ones:
>   `zxx`.
> - Documentaries and shows: the language of the narration and most of the interviews. Concerts: the
>   language of the performers.
> - Two languages in equal parts: the main character's.
> - India: do not default to Hindi. Decide from the title, the makers and the cast.
> - The code of ISO 639-1, or a three-letter code where there is none. A question mark behind it if
>   you would not bet 9 to 1 on it.

Then list the titles by language, hide some known mistakes among them, and have another agent look
for wrong ones. That found nearly all mistakes for a fraction of the work.

Write the codes as the table has them (`cmn`, `yue` and `nan` become `zh`; `sr`, `hr`, `bs` and `cnr`
become `sh`), keep it sorted, and raise `_CATALOGUE_VERSION` in `app/services/candidates.py`.
`tests/test_original_languages.py` checks the file. A code without a name in `LANGUAGE_NAMES` fails
there.
