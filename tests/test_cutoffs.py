"""The owner's price list: which bottles are one wine, and what a figure does.

Every price here is made up. The real ones are nobody's business.
"""
import re
import datetime as dt
import json

import pytest

import board
import cutoffs
import finds
import notify
import worth
from test_board import SCRIPT, WORDS, node, run_js

ALIASES = {"Ganevat": ["ganevat"], "Labet": ["labet"], "Richard Leroy": ["richard leroy"],
           "Overnoy/Houillon": ["pierre overnoy", "overnoy houillon", "emmanuel houillon"],
           "Tom Gauditiabois": ["tom gauditiabois"], "Roumier": ["roumier"]}
SIZES = {375: 0.55, 500: 0.72, 620: 0.83, 750: 1.0, 1500: 2.0}


def bottle(title, price=50, shop="near", producer="Ganevat", line=None, size=750):
    return {"title": title, "price": price, "shop": shop, "producer": producer, "line": line,
            "size_ml": size, "size_confidence": "high"}


def listed(*rows, entries=(), typed=(), web=("far.example",)):
    return cutoffs.listing({f"{n:02}": r for n, r in enumerate(rows)}, list(entries), list(typed),
                           ALIASES, SIZES, web)


def entry(cuvee, most, producer="Ganevat", at=1000, **more):
    return {"kind": "cut", "producer": producer, "cuvee": cuvee, "line": None,
            "size_ml": 750, "max": most, "at": at, **more}


@pytest.mark.parametrize("producer, titles", [
    ("Ganevat", ["1 DOMAINE SAVAGNIN LES RESCAPES 2021 JURA BLANC", "Les rescapés, 2020, blanc",
                 "Savagnin Les Rescapés 2021 Magnum - Jean-François Ganevat"]),
    ("Ganevat", ["1 DOMAINE GRANDS TEPPES VV 2018 JURA BLANC", "Domaine Ganevat Les Grands Teppes Vieilles Vignes 2018",
                 "1 GANEVAT DOMAINE GRANDS TEPPES 2020 JURA BLANC"]),
    ("Ganevat", ["Sulq Blanc - Anne et Jean-François Ganevat", "1 GANEVAT NEGOCE BLANC SUL Q JURA BLANC",
                 "Anne & Jean-François Ganevat - SUL'Q - 2018"]),
    ("Richard Leroy", ["Les Noels de Montbenault Richard Leroy 2022", "1 RICHARD LEROY LES NOELS DE MONTBENAULT 2020 LOIRE BLANC"]),
    ("Labet", ["Gamay La Croix Hatty 2024 - Labet Charline, Julien et Romain (club members only)",
               'Vin de France Gamay "La croix hatty"']),
    ("Overnoy/Houillon", ["Arbois Pupillin Poulsard Emmanuel Houillon 2018 Pierre Overnoy",
                          'Poulsard "Arbois Pupillin" 2023 75 cl Houillon - Overnoy']),
    ("Tom Gauditiabois", ["1 TOM GAUDITIABOIS EXPLORATION 3 CHAMPAGNE CHAMPAGNE", "Tom Gauditiabois Exploration E 08 Brut Nature"]),
])
def test_one_line_covers_every_spelling_vintage_and_size(producer, titles):
    wines, of = listed(*[bottle(t, producer=producer) for t in titles])
    assert len(wines) == 1 and set(of.values()) == {0}
    # And one figure, saved as the page saves it, reaches each of them.
    saved = entry(wines[0]["save"], 70, producer)
    for t in titles:
        assert worth.limit_for(worth._who(bottle(t, producer=producer), ALIASES), [saved], SIZES, ALIASES) == 70


@pytest.mark.parametrize("producer, one, other", [
    ("Ganevat", "Pinot Noir Les Grands Teppes 2023", "Chardonnay Les Grands Teppes 2023"),
    ("Ganevat", "Vin jaune 2012", "Vieux Macvin"),
    ("Roumier", "Chambolle-Musigny 2020 Roumier", "Chambolle-Musigny 1er Cru 2020 Roumier"),
    ("Overnoy/Houillon", "Pierre Overnoy Chardonnay 2016", "Pierre Overnoy Savagnin 2016"),
    ("Overnoy/Houillon", "Pierre Overnoy VSO 2015", "Pierre Overnoy Savagnin Ouillé 2015"),
])
def test_wines_that_differ_keep_a_line_each(producer, one, other):
    assert len(listed(bottle(one, producer=producer), bottle(other, producer=producer))[0]) == 2


def test_a_label_that_says_little_does_not_join_the_red_and_the_white():
    wines, _ = listed(bottle("Les Grands Teppes 2020"), bottle("Pinot Noir Les Grands Teppes 2023"),
                      bottle("Chardonnay Les Grands Teppes 2023"))
    assert len(wines) == 2


def test_a_wine_named_only_by_its_style_belongs_to_one_line_of_the_grower():
    rows = [bottle("Vin jaune 2012", 100, line="domaine"), bottle("Ganevat negoce vin jaune 2012", 60, line="negoce_unclassified")]
    rows[1]["alertable"] = False
    wines, _ = listed(*rows)
    assert [(w["line"], w["quiet"]) for w in wines] == [(None, False), ("negoce", True)]
    saved = [entry("Vin jaune", 120), entry("Vin jaune", 70, line="negoce")]
    assert [worth.limit_for(worth._who(r, ALIASES), saved, SIZES, ALIASES) for r in rows] == [120, 70]


def test_the_suggestion_comes_from_the_owners_own_shops():
    def of(*prices):
        w = listed(*[bottle("Les Rescapés", p, s) for p, s in prices])[0][0]
        return w["suggest"], w["why"]["kind"], w["weak"]
    assert of((55, "a")) == (80, "usual", False)
    # A resale price beside it changes nothing.
    assert of((55, "a"), (300, "far.example")) == (80, "usual", False)
    # One slip among four shops does not set it.
    assert of((10, "a"), (55, "b"), (56, "c"), (60, "d"))[0] == 80
    # Half as much again on a dear bottle would be a resale price.
    assert of((400, "a"))[0] == 475
    assert of((200, "far.example")) == (150, "resale", True)


def test_an_auction_figure_caps_the_suggestion():
    typed = [{"producer": "Ganevat", "cuvee": "Les Rescapés", "low": 80, "high": 120}]
    w = listed(bottle("Les Rescapés", 55), typed=typed)[0][0]
    assert (w["suggest"], w["why"]["kind"]) == (60, "auction")


def judged(rows, entries):
    rows = [{"classification": "FAIR", "url": f"https://s.test/{n}", "alertable": True, "variant_title": "", **r}
            for n, r in enumerate(rows)]
    worth.attach(rows, {}, entries, ALIASES, SIZES, None)
    finds.judge_prices(rows, [], {"far.example"}, SIZES)
    finds.explain(rows, {"wines": {}}, {r["shop"]: {"verdict": "yes", "web": "." in r["shop"]} for r in rows})
    return [r["alertable"] for r in rows]


def test_the_list_decides_what_is_emailed():
    rows = [bottle("Les Rescapés 2023", 70), bottle("Les Rescapés 2019", 71),
            bottle("Les Rescapés 2022 Magnum", 139, size=1500), bottle("Les Rescapés", 70, "far.example")]
    assert judged(rows, [entry("Les Rescapés", 70)]) == [True, False, True, True]
    assert judged(rows, [entry("Les Rescapés", 0)]) == [False] * 4


def test_a_cutoff_wakes_a_silent_line_and_only_from_the_list():
    quiet = [{**bottle("Anne et Jean-François Ganevat Sulq", 50, line="negoce_jura"), "alertable": False}]
    assert judged(quiet, [entry("Sulq Blanc", 60)]) == [True]
    assert judged(quiet, [{"producer": "Ganevat", "cuvee": "Sulq", "max": 60}]) == [False]


def test_a_cutoff_taken_back_does_not_revive_an_older_one():
    old = {"producer": "Ganevat", "cuvee": "Les Rescapés", "max": 40}
    me = worth._who(bottle("Les Rescapés 2021"), ALIASES)
    assert worth.limit_for(me, [old], SIZES, ALIASES) == 40
    assert worth.limit_for(me, [entry("Les Rescapés", 60), old], SIZES, ALIASES) == 60
    assert worth.limit_for(me, [entry("Les Rescapés", None), old], SIZES, ALIASES) is None
    assert worth.limit_for(me, [entry("Les Rescapés", 60, at=1), entry("Rescapés", 50, at=2)], SIZES, ALIASES) == 50


def test_approving_a_list_does_not_mail_the_shelf_again():
    now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    hit = {**bottle("Les Rescapés", 70), "url": "https://s.test/1", "variant_title": "", "classification": "FAIR"}
    _, state = notify.select_alerts([dict(hit)], {}, now)
    approved = {**hit, "wanted": True, "limit": 80, "limit_listed": True}
    assert notify.select_alerts([dict(approved)], state, now)[0] == []
    # A price that comes down to the cutoff is news, however small the step.
    down = {**approved, "limit": 68, "price": 67}
    assert [h["alert_reason"] for h in notify.select_alerts([down], state, now)[0]] == ["wanted"]


def test_a_list_that_will_not_open_is_said_out_loud_and_never_quoted(tmp_path):
    path = tmp_path / "limits.enc.json"
    assert cutoffs.load(WORDS, path) == ([], [])
    path.write_text("{}")
    assert cutoffs.load(WORDS, path) == ([], [cutoffs.UNREAD])
    good = entry("Les Rescapés", 60)
    path.write_text(json.dumps(board.seal({"entries": [good, {**good, "max": "secret"}, 7]}, WORDS, iterations=1000)))
    entries, problems = cutoffs.load(WORDS, path)
    assert entries == [good] and problems == ["2 of your cutoffs could not be used"]
    assert cutoffs.load("another-passphrase-altogether", path) == ([], [cutoffs.UNREAD])


# --- the page ---------------------------------------------------------------

def on_page(js, rows, entries=(), stored=(), setup=""):
    wines, of = listed(*rows, entries=entries)
    shown = [{"id": k, "of": of[k], "group": k, "state": "in", "url": "https://s.test/", "history": [], "class": "FAIR",
              "vintage": 2020, "size": f"{r['size_ml']}ml", **{f: r[f] for f in ("title", "producer", "price", "shop")}}
             for k, r in ((f"{n:02}", r) for n, r in enumerate(rows))]
    data = {"wines": shown, "cuvees": wines, "saved": list(entries), "sizes": SIZES, "edge": 0.75,
            "runs": {}, "delivery": {}}
    return json.loads(run_js(f"feed = {json.dumps(data)}; cuts = {json.dumps(list(stored))}; {setup}"
                             f"console.log(JSON.stringify({js}));", inside=True))


ROWS = [bottle("Les Rescapés 2021", 55), bottle("Les Rescapés Magnum", 150, size=1500), bottle("Antide 2020", 60)]


@node
def test_a_run_opens_the_list_the_page_sealed(tmp_path):
    """Typed on the page, sealed there, opened and obeyed by the run."""
    out = run_js(f"""
    (async()=>{{ const k = await board.toKey({json.dumps(WORDS)});
      console.log(JSON.stringify(await board.seal({{entries: {json.dumps([entry("Les Rescapés", 70)])}}}, k))); }})()""")
    path = tmp_path / "limits.enc.json"
    path.write_text(out)
    entries, problems = cutoffs.load(WORDS, path)
    assert problems == [] and "Rescap" not in out
    assert judged([bottle("Rescapés 2019", 70), bottle("Rescapés 2019", 90)], entries) == [True, False]


@node
def test_approving_one_line_covers_its_magnum_and_reaches_the_run():
    out = on_page("[feed.wines.map(judge).map(w => [w.max, bucket(w)]), cuts, lines().map(l => l.cut)]", ROWS,
                  setup="approve(lines().find(l => l.titles.includes('Les Rescapés 2021')), 80);")
    assert out[0] == [[80, "wanted"], [160, "wanted"], [None, "rest"]]
    assert sorted(out[2], key=str) == [80, None]
    assert all(cutoffs._usable(e) for e in out[1])
    assert judged(ROWS, out[1]) == [True, True, True]


@node
def test_a_figure_can_be_taken_back_and_the_newest_one_wins():
    saved = [entry("Les Rescapés 2021", 70)]
    cut = "lines().map(l => l.cut).filter(c => c != null)"
    assert on_page(cut, ROWS, saved) == [70]
    assert on_page(cut, ROWS, saved, [entry("Les Rescapés 2021", 90, at=2000)]) == [90]
    assert on_page(cut, ROWS, saved, [entry("Les Rescapés 2021", 90, at=500)]) == [70]
    assert on_page(cut, ROWS, saved, [entry("Les Rescapés 2021", None, at=2000)]) == []


@node
def test_two_lines_called_the_same_share_one_figure():
    out = on_page("[lines().length, feed.cuvees.map((c, i) => cutOf(i)), cuts]", ROWS,
                  setup="join(1, 0); approve(lines()[0], 65);")
    assert out[0] == 1 and out[1] == [65, 65] and all(cutoffs._usable(e) for e in out[2])


@node
def test_approve_all_leaves_out_what_rests_on_resale_prices():
    rows = [*ROWS, bottle("Florine 2020", 300, "far.example"), {**bottle("Sulq - Anne et Ganevat", 40, line="negoce_jura"), "alertable": False}]
    assert on_page("lines().filter(ready).length", rows) == 2


@node
def test_the_button_says_what_pressing_it_does():
    line = "lines().find(l => l.titles[0].startsWith('Antide'))"
    assert on_page(f"['90', '85', '', 'x'].map(v => press({line}, v))", ROWS) == [
        ["Approve", False], ["Set", False], ["Set", True], ["Set", True]]


@node
def test_an_older_figure_typed_beside_a_listing_moves_to_the_list():
    out = on_page("cuts", ROWS, setup="adopt({'00': {max: 70, low: 100, high: 150}});")
    assert [(e["kind"], e.get("max"), e.get("low"), e.get("vintage")) for e in out] == [
        ("cut", 70, None, None), ("auction", None, 100, 2020)]


def test_the_key_to_github_goes_to_github_alone():
    lines = [ln for ln in SCRIPT.splitlines() if "token" in ln]
    assert sum("Bearer" in ln for ln in lines) == 1
    assert "https://api.github.com/repos/" in next(ln for ln in lines if "Bearer" in ln)
    # It is read where the Wine tracker page left it, and written nowhere.
    assert SCRIPT.count("wine.gh.pat") == 1 and 'setItem("wine' not in SCRIPT


def test_saving_asks_the_key_for_nothing_it_was_not_given():
    """Wine tracker has the owner make a key with Actions and Issues only.
    Reading a file with it is a 403, which is how the first real save failed."""
    save = SCRIPT.split("async function save()")[1].split("\n}\n")[0]
    paths = re.findall(r'\bapi\("([^"]+)"', save)
    assert paths and all(p.startswith("actions/") for p in paths)
    read = SCRIPT.split("async function storedList()")[1].split("\n}\n")[0]
    assert "Authorization" not in read and "token" not in read
