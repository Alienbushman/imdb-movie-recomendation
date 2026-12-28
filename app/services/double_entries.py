"""Films and series that IMDb lists twice, so that a list shows each of them once.

IMDb has a second entry for some foreign versions: Dragon Ball from 1986, and with English voices
again from 1995. Nothing in its files says that the two belong together. So the anime list held
both, and a series could be suggested although it had been rated under its other entry.
"""

from collections.abc import Callable, Iterable, Iterator

# The entries of each work. A person's page prefers the first. CLAUDE.md says what belongs here.
WORKS = (
    ("tt13194658", "tt13003038"),  # Bratya
    ("tt0221735", "tt0250141"),  # Cardcaptor Sakura, CardCaptors
    ("tt0240425", "tt11917056"),  # Comet in Moominland
    ("tt5487250", "tt3693936"),  # Deswa, Once Upon a Time in Bihar
    ("tt7921292", "tt9601246"),  # The Detectives, The Case That Haunts Me
    ("tt0765441", "tt1138300"),  # Digimon Savers, Digimon Data Squad
    ("tt1783878", "tt2746566"),  # Digimon Xros Wars, Digimon Fusion
    ("tt10055028", "tt6781638"),  # Dolphin Reef, Blue
    ("tt9141128", "tt10518240"),  # The Donkey King
    ("tt0088509", "tt0280249"),  # Dragon Ball
    ("tt0121220", "tt0214341"),  # Dragon Ball Z
    ("tt0142233", "tt4663062"),  # Dragon Ball Z: The Tree of Might
    ("tt28419009", "tt29478532"),  # Durgo Rawhoshyo
    ("tt11290960", "tt33478267"),  # Falling Into Your Smile
    ("tt12989256", "tt3954108"),  # Garfunkel and Oates
    ("tt0068792", "tt0302109"),  # Gatchaman, G-Force: Guardians of Space
    ("tt1794171", "tt1001471"),  # Iron Kid, Eon Kid
    ("tt8123326", "tt0251514"),  # Jim Button
    ("tt5335128", "tt14349934"),  # Kali, Hey Pillagada
    ("tt0293327", "tt0341985"),  # Kinnikuman Nisei, Ultimate Muscle
    ("tt3105504", "tt10342048"),  # Kyousogiga
    ("tt21145478", "tt9573854"),  # Lord El-Melloi II's Case Files
    ("tt18184012", "tt32106143"),  # Love Mocktail 2
    ("tt11852402", "tt14100672"),  # Lucy Worsley's Royal Myths & Secrets
    ("tt1037629", "tt2278150"),  # Megafactories, Ultimate Factories
    ("tt2765302", "tt5480832"),  # Monica and Friends
    ("tt0302129", "tt0286366"),  # The New Adventures of Kimba the White Lion
    ("tt14025322", "tt14026156"),  # Otdel Izdirvane, The Hunt for Salamander
    ("tt0103369", "tt0114327"),  # Sailor Moon
    ("tt0161952", "tt6400608"),  # Saint Seiya, Knights of the Zodiac
    ("tt1263006", "tt1014786"),  # Sasuke, Ninja Warrior
    ("tt2399993", "tt4476002", "tt4525628"),  # Savdhaan India
    ("tt12853970", "tt7768502", "tt0245612", "tt7769342"),  # Shin-chan
    ("tt8883700", "tt21241992"),  # SOKO Potsdam, Luna & Sophie
    ("tt7126776", "tt12960310"),  # Stillwater, Who Killed Cooper Dunn?
    ("tt4067420", "tt15156682"),  # Super Mario Logan
    ("tt0375466", "tt0374460"),  # Takeshi's Castle
    ("tt0108954", "tt6188134"),  # Tekkaman Blade, Teknoman
    ("tt0386820", "tt1560987"),  # Terkel in Trouble
    ("tt11669950", "tt3803728"),  # Wild Yellowstone
    ("tt3432210", "tt4523640"),  # Yo-kai Watch
    ("tt0247902", "tt0249327"),  # Yu-Gi-Oh!
)
_FIRST = {entry: work[0] for work in WORKS for entry in work}


def work_of(imdb_id: str) -> str:
    """The first entry of the work that this entry belongs to: itself, for most titles."""
    return _FIRST.get(imdb_id, imdb_id)


def once_each[T](
    titles: Iterable[T], id_of: Callable[[T], str], taken: Iterable[str] = ()
) -> Iterator[T]:
    """The titles of a list, best first, without those whose work came before under another
    entry or is ``taken``: dismissed, or what the list is about."""
    works = {work_of(imdb_id) for imdb_id in taken}
    for title in titles:
        work = work_of(id_of(title))
        if work not in works:
            works.add(work)
            yield title
