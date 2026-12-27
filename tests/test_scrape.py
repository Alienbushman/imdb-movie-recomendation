"""What a fetch of the ratings from IMDb makes of the answers it gets, with a stand-in browser.

The list it returns replaces the one kept here, so it has to be complete or not come at all.
"""

import csv
import io
import json
import re
from types import SimpleNamespace

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from app.services import scrape

USER = "ur0000001"
UNAVAILABLE = ("503 Service Unavailable", "")
REFUSED = ("403 Forbidden", "")
MISSING = ("404 Error", "")
REBUILT = ("Ratings", '<script id="__NEXT_DATA__">{"props": {"pageProps": {}}}</script>')
BROKEN = ("Ratings", '<script id="__NEXT_DATA__">{"props": {"pagePr</script>')
CUT = PlaywrightError("Page.goto: net::ERR_CONNECTION_RESET at https://www.imdb.com/\nCall log:")
SILENT = PlaywrightTimeoutError("Page.goto: Timeout 120000ms exceeded.\nCall log:")


def _ids(first: int, last: int) -> list[str]:
    return [f"tt{n:07d}" for n in range(first, last + 1)]


def _listing(ids: list[str], total: int, more: bool = False, rated=True, late=False) -> tuple:
    """A ratings page: its title, its content, the ratings the browser loads with it, and whether
    they come later than the rest."""
    search = {
        "edges": [{"node": {"title": {"id": i, "titleText": {"text": i}}}} for i in ids],
        "pageInfo": {"hasNextPage": more},
        "total": total,
    }
    data = {"props": {"pageProps": {"mainColumnData": {"advancedTitleSearch": search}}}}
    content = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
    return "Ratings", content, ids[: len(ids) if rated is True else rated], late


class _Browser:
    """Browser, context and page in one. A page of the list gets its answers one by one, the last
    of them for good."""

    def __init__(self, *answers):
        self.answers = [a if isinstance(a, list) else [a] for a in answers]
        self.visited = []

    def __call__(self):
        return self

    def __enter__(self):
        return SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_k: self))

    def __exit__(self, *_e):
        return False

    def new_context(self, **_k):
        return self

    def new_page(self):
        return self

    def add_init_script(self, _script):
        pass

    def wait_for_load_state(self, *_a, **_k):
        pass

    def close(self):
        pass

    def on(self, _event, listener):
        self.listener = listener

    def goto(self, url, **_k):
        number = int((re.search(r"page=(\d+)", url) or [0, 1])[1])
        self.visited.append(number)
        answers = self.answers[number - 1]
        self.now = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(self.now, Exception):
            raise self.now
        if not self.now[3:] or not self.now[3]:
            self.wait_for_timeout(0)

    def wait_for_timeout(self, _ms):
        rated = [{"id": i, "otherUserRating": {"value": 7}} for i in [*self.now[2:], []][0]]
        request = SimpleNamespace(method="POST", post_data="PersonalizedUserData")
        body = {"data": {"titles": [None, *rated]}}  # one it knows nothing of does no harm
        self.listener(SimpleNamespace(url="graphql", request=request, json=lambda: body))

    def title(self):
        return self.now[0]

    def content(self):
        return self.now[1]


@pytest.fixture
def imdb(monkeypatch):
    """Put a browser in place that finds these answers, and fetch the ratings with it."""

    def fetch(*answers) -> tuple[list[str], list[int]]:
        browser = _Browser(*answers)
        fetch.visited = browser.visited
        monkeypatch.setattr(scrape, "sync_playwright", browser)
        monkeypatch.setattr(scrape, "_running_in_docker", lambda: False)
        monkeypatch.setattr(scrape.time, "sleep", lambda _s: None)
        monkeypatch.setattr(scrape, "_SCORES_TIMEOUT", 0.05)
        rows = csv.DictReader(io.StringIO(scrape.fetch_imdb_ratings_csv(USER)))
        return [row["Const"] for row in rows], browser.visited

    return fetch


def test_all_pages_are_read(imdb):
    pages = [_listing(_ids(1, 250), 600, more=True), _listing(_ids(251, 500), 600, more=True)]
    assert imdb(*pages, _listing(_ids(501, 600), 600)) == (_ids(1, 600), [1, 2, 3])


def test_the_total_may_come_with_a_later_page(imdb):
    pages = [_listing(_ids(1, 250), 0, more=True), _listing(_ids(251, 500), 600, more=True)]
    last = _listing(_ids(501, 600), 600, more=True)
    assert imdb(*pages, last, NO_TITLES) == (_ids(1, 600), [1, 2, 3])


NO_TITLES = _listing([], 0)
LAST_AGAIN = _listing(_ids(2001, 2250), 2289, more=True)


@pytest.mark.parametrize(
    "beyond",
    [None, NO_TITLES, LAST_AGAIN, UNAVAILABLE, REFUSED, MISSING, REBUILT, BROKEN, CUT, SILENT],
)
def test_what_imdb_does_not_list_is_no_failure(imdb, beyond):
    """Its pages end at 2,250 ratings, however many there are, and whether the last of them
    says so or not."""
    pages = [_listing(_ids(n * 250 + 1, n * 250 + 250), 2289, more=True) for n in range(8)]
    pages.append(_listing(_ids(2001, 2250), 2289, more=beyond is not None))
    visited = list(range(1, 10 if beyond is None else 11))
    assert imdb(*pages, beyond) == (_ids(1, 2250), visited)


def test_titles_imdb_counts_but_hides_are_no_failure(imdb):
    """Unless a whole page of them is missing although it was announced."""
    pages = [_listing(_ids(1, 250), 510, more=True), _listing(_ids(251, 500), 510, more=True)]
    assert imdb(*pages, _listing(_ids(501, 505), 510, more=True), NO_TITLES)[0] == _ids(1, 505)


def test_scores_that_come_after_the_titles_are_waited_for(imdb):
    pages = [_listing(_ids(1, 250), 300, more=True, late=True)]
    assert imdb(*pages, _listing(_ids(251, 300), 300, late=True)) == (_ids(1, 300), [1, 2])


def test_a_single_title_without_a_score_is_left_out(imdb, monkeypatch):
    asked = []
    wait = scrape._wait_for_scores
    monkeypatch.setattr(scrape, "_wait_for_scores", lambda *a: asked.append(len(a[1])) or wait(*a))
    first = _listing(_ids(1, 250), 270, more=True, rated=249)
    second = _listing(_ids(251, 270), 270, rated=19)
    assert imdb(first, second)[0] == _ids(1, 249) + _ids(251, 269)
    assert asked == [250, 20]  # once for each page


def test_a_single_title_without_a_score_is_left_out_of_a_short_page_too(imdb):
    pages = [_listing(_ids(1, 250), 253, more=True), _listing(_ids(251, 253), 253, rated=2)]
    assert imdb(*pages) == (_ids(1, 252), [1, 2])


FIRST = _listing(_ids(1, 250), 300, more=True)
SECOND = _listing(_ids(251, 300), 300)
NO_SCORES = _listing(_ids(251, 300), 300, rated=0)
SOME_SCORES = _listing(_ids(251, 300), 300, rated=30)


@pytest.mark.parametrize(
    "hiccup", [UNAVAILABLE, NO_TITLES, FIRST, NO_SCORES, SOME_SCORES, BROKEN, CUT, SILENT]
)
def test_a_page_that_does_not_come_at_once_is_asked_for_again(imdb, hiccup):
    assert imdb(FIRST, [hiccup, hiccup, SECOND]) == (_ids(1, 300), [1, 2, 2, 2])


@pytest.mark.parametrize("hiccup", [_listing(_ids(1, 250), 300, more=True, rated=30), CUT])
def test_so_is_the_first_page_if_the_address_can_be_right(imdb, hiccup):
    assert imdb([hiccup, hiccup, FIRST], SECOND) == (_ids(1, 300), [1, 1, 1, 2])


@pytest.mark.parametrize(
    "answer",
    [UNAVAILABLE, REFUSED, MISSING, REBUILT, NO_TITLES, FIRST, NO_SCORES, SOME_SCORES, BROKEN, CUT],
)
def test_a_part_of_the_list_is_not_taken_for_all_of_it(imdb, answer):
    with pytest.raises(RuntimeError, match="broke off after 250 ratings"):
        imdb(_listing(_ids(1, 250), 600, more=True), answer)


@pytest.mark.parametrize("answer", [MISSING, NO_TITLES], ids=["nobody's", "empty"])
def test_an_address_without_ratings_is_a_wrong_one(imdb, answer):
    with pytest.raises(scrape.WrongAddressError, match=f"for (user )?{USER}"):
        imdb(answer)


@pytest.mark.parametrize(
    "answer", [UNAVAILABLE, REFUSED, REBUILT, NO_SCORES, SOME_SCORES, BROKEN, CUT]
)
def test_a_failure_of_imdb_says_nothing_about_the_address(imdb, answer):
    with pytest.raises(RuntimeError, match="IMDB.* upload the CSV manually"):
        imdb(answer)


def test_nobody_waits_three_times_for_a_first_page_that_never_comes(imdb):
    with pytest.raises(RuntimeError, match="could not be loaded, or not in time"):
        imdb(SILENT)
    assert imdb.visited == [1]
