"""The premium rule, and the memory of sold-out prices it rests on."""
import datetime as dt
import json

import pytest

import evaluate
import ledger
import market
import notify
import scraper
import worth
from canned_shop import product, shopify

MULT = {375: 0.55, 620: 0.83, 750: 1.0, 1500: 2.3}
NAMES = {"Overnoy/Houillon": scraper.PRODUCERS["Overnoy/Houillon"],
         "Ganevat": ["ganevat"], "Labet": ["labet"]}
BOOK = evaluate.load_pricebook()


def who(title, producer):
    line = evaluate.classify_line(
        title, evaluate.find_producer_entry(BOOK, producer))[0]
    return worth.identity(title, producer, NAMES[producer], line)


def row(title, price, shop="a", producer="Overnoy/Houillon", url=None):
    return {"shop": shop, "producer": producer, "title": title, "price": price,
            "url": url or f"https://{shop}.test/{title}", "variant_title": ""}


def judge(hits, listings, entries=()):
    def size(r):
        return evaluate.evaluate_hit(r, BOOK)
    return worth.attach([size(h) for h in hits], listings, list(entries),
                        NAMES, MULT, size)


# --- the rule ---------------------------------------------------------------

@pytest.mark.parametrize("price, expected", [
    (55, "worth"), (70, "worth"), (90, "worth"),   # the case it was written for
    (110, "market"), (180, "market"), (200, "over"),
])
def test_a_premium_is_judged_against_the_auction(price, expected):
    assert worth.verdict(price, last=55, low=125, high=250) == expected


@pytest.mark.parametrize("price, expected", [
    (50, "release"), (57, "release"), (80, "check"), (111, "over")])
def test_without_an_auction_range_a_premium_is_never_called_worth_it(price, expected):
    assert worth.verdict(price, last=55) == expected


def test_nothing_known_says_nothing():
    assert worth.verdict(80) is None
    assert worth.verdict(None, 55, 125, 250) is None


# --- which wine is this -----------------------------------------------------

@pytest.mark.parametrize("producer, a, b", [
    ("Ganevat", "Savagnin Les Rescapés 2021 Magnum - Jean-François Ganevat",
     "Les rescapés, 2021, blanc"),
    ("Ganevat", "Les rescapées, 2021, Blanc",
     "1 GANEVAT DOMAINE SAVAGNIN LES RESCAPES 2021 JURA BLANC"),
    ("Ganevat", "Au Sommet 2021 - Anne & Jean-François Ganevat",
     "Au Sommet 2021 Ganevat"),
    ("Overnoy/Houillon", "Arbois Pupillin Poulsard 2018 - Pierre Overnoy",
     "Ploussard 2018 Emmanuel Houillon"),
    ("Labet", 'Côtes du Jura Chardonnay "En Billat" 2019 Labet',
     "En Billat, 2019, Blanc"),
])
def test_one_wine_spelled_two_ways(producer, a, b):
    x, y = who(a, producer), who(b, producer)
    assert worth.same_wine(x, y) and x["line"] == y["line"]


@pytest.mark.parametrize("producer, a, b", [
    ("Ganevat", "Pinot Noir Les Grands Teppes 2023", "Chardonnay Grands Teppes 2023"),
    ("Ganevat", "Vin jaune 2012", "GANEVAT NEGOCE VIN JAUNE 2012"),
    ("Overnoy/Houillon", "Savagnin 2018 Pierre Overnoy", "Poulsard 2018 Pierre Overnoy"),
    ("Overnoy/Houillon", "Savagnin 2018 Pierre Overnoy",
     "Vin Jaune Savagnin 2018 Pierre Overnoy"),
    ("Labet", "En Chalasse 2019", "Fleur de Chalasse 2019"),
])
def test_two_wines_that_look_alike(producer, a, b):
    x, y = who(a, producer), who(b, producer)
    assert not (worth.same_wine(x, y) and x["line"] == y["line"])


# --- the last price ---------------------------------------------------------

def test_the_cheapest_sold_out_listing_of_the_same_vintage_is_used():
    listings = ledger.update({}, [], [
        row("Poulsard 2018 Pierre Overnoy", 65, "a"),
        row("Ploussard 2018 Overnoy-Houillon", 55, "b"),
        row("Poulsard 2017 Pierre Overnoy", 30, "c"),
    ])
    hit = judge([row("Arbois Pupillin Poulsard 2018 Pierre Overnoy", 85, "d")],
                listings)[0]
    assert hit["last_price"]["price"] == 55
    assert hit["last_price"]["shop"] == "b"
    assert hit["signal"] == "check"


def test_a_magnum_is_compared_with_a_magnum_first():
    listings = ledger.update({}, [], [
        row("Poulsard 2018 Pierre Overnoy", 55, "a"),
        row("Poulsard 2018 Magnum Pierre Overnoy", 160, "b")])
    hit = judge([row("Poulsard 2018 Magnum Pierre Overnoy", 170, "c")], listings)[0]
    assert (hit["last_price"]["price"], hit["last_price"]["scaled"]) == (160, False)


def test_a_bottle_that_returns_dearer_is_held_against_its_own_old_price():
    r = row("Poulsard 2018 Pierre Overnoy", 55)
    s = ledger.update({}, [r], [])
    s = ledger.update(s, [], [r])
    s = ledger.update(s, [{**r, "price": 90}], [])
    assert judge([{**r, "price": 90}], s)[0]["last_price"]["price"] == 55


def test_a_pack_gets_no_verdict():
    listings = ledger.update({}, [], [row("Poulsard 2018 Pierre Overnoy", 55)])
    hit = judge([row("Coffret Poulsard 2018 Pierre Overnoy", 300, "b")], listings)[0]
    assert hit["signal"] is None and hit["last_price"] is None


# --- auctions.yaml ----------------------------------------------------------

ENTRY = {"producer": "Overnoy/Houillon", "cuvee": "poulsard", "vintage": 2018,
         "low": 125, "high": 250}


def test_an_auction_range_is_never_borrowed_for_another_vintage():
    hits = judge([row("Poulsard 2018 Pierre Overnoy", 85),
                  row("Poulsard 2016 Pierre Overnoy", 85)], {}, [ENTRY])
    assert [h["signal"] for h in hits] == ["worth", None]


def test_a_clavelin_range_is_not_scaled_for_a_clavelin():
    e = {"producer": "Overnoy/Houillon", "cuvee": "vin jaune", "low": 900,
         "high": 1100, "size_ml": 620}
    hit = judge([row("Vin Jaune 62cl 1999 Pierre Overnoy", 600)], {}, [e])[0]
    assert (hit["auction"]["low"], hit["auction"]["scaled"]) == (900, False)


def test_a_bad_entry_is_reported_and_the_good_ones_still_load(tmp_path):
    f = tmp_path / "a.yaml"
    f.write_text("edge: 7\nwines:\n"
                 "- {producer: X, cuvee: poulsard, low: 10, high: 20}\n"
                 "- {producer: X, cuvee: poulsard, low: 30, high: 20}\n"
                 "- {producer: X, cuvee: le, low: 1, high: 2}\n- nonsense\n")
    settings, entries, problems = worth.load_auctions(f)
    assert settings["edge"] == worth.DEFAULT_EDGE
    assert len(entries) == 1 and len(problems) == 4


def test_the_committed_auctions_file_is_valid_and_names_watched_producers():
    _, entries, problems = worth.load_auctions()
    assert problems == []
    assert {e["producer"] for e in entries} <= set(scraper.PRODUCERS)


# --- the ledger -------------------------------------------------------------

def days(n):
    return dt.date(2026, 1, 1) + dt.timedelta(days=n)


def test_vanishing_counts_as_sold_only_after_two_complete_reads():
    r = row("Poulsard 2018 Pierre Overnoy", 55)
    s = ledger.update({}, [r], [], {"a"}, days(0))
    s = ledger.update(s, [], [], (), days(1))        # a sweep, or cut short
    key = ledger.listing_key(r)
    assert s[key]["missed"] == 0
    s = ledger.update(s, [], [], {"a"}, days(2))
    assert s[key]["state"] == "in"
    s = ledger.update(s, [], [], {"a"}, days(3))
    assert s[key]["state"] == "gone"
    assert s[key]["went"] == {"price": 55, "date": days(3).isoformat()}


def test_a_truncated_or_empty_shop_declares_nothing_gone():
    r = row("Poulsard 2018 Pierre Overnoy", 55)
    doc = {"listings": ledger.update({}, [r], []), "shops": {}, "runs": {}}
    for status, products in (("TRUNCATED", 40), ("unreachable", 0), ("ok", 0)):
        for _ in range(3):
            doc = ledger.record_run(doc, [], [], [
                {"shop": "a", "status": status, "products": products}])
    assert doc["listings"][ledger.listing_key(r)]["state"] == "in"


def test_reuploading_a_pdf_list_is_not_the_whole_shop_selling_out():
    a = row("X 2018", 55, url="https://a.test/v1.pdf#1-x-2018")
    b = {**a, "url": "https://a.test/v2.pdf#1-x-2018"}
    assert ledger.listing_key(a) == ledger.listing_key(b)


def test_a_sold_out_card_without_a_price_keeps_the_one_we_knew():
    r = row("Poulsard 2018 Pierre Overnoy", 55)
    s = ledger.update({}, [r], [])
    s = ledger.update(s, [], [{**r, "price": None}])
    assert s[ledger.listing_key(r)]["went"]["price"] == 55


def test_the_first_run_does_not_call_every_bottle_new():
    r = row("Poulsard 2018 Pierre Overnoy", 55)
    s = ledger.update({}, [r], [])
    assert s[ledger.listing_key(r)]["first_seen"] is None
    s = ledger.update(s, [r, row("Savagnin 2018 Pierre Overnoy", 80)], [], today=days(5))
    assert [e["first_seen"] for e in s.values()] == [None, days(5).isoformat()]


# --- what reaches the inbox -------------------------------------------------

NOW = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
HIGH = {**row("Poulsard 2018 Pierre Overnoy", 90), "classification": "HIGH"}


def test_a_known_bottle_alerts_once_when_it_becomes_worth_its_premium():
    _, state = notify.select_alerts([dict(HIGH)], {}, NOW)
    worthy = {**HIGH, "signal": "worth"}
    alerts, state = notify.select_alerts([dict(worthy)], state, NOW)
    assert [a["alert_reason"] for a in alerts] == ["worth"]
    alerts, _ = notify.select_alerts([dict(worthy)], state, NOW)
    assert alerts == []


def limit_on(title, size=750, confidence="high"):
    entries, faults = worth.load_private(
        '- {"producer":"Overnoy/Houillon","cuvee":"Poulsard","max":10}\n'
        '- {"producer":"Overnoy/Houillon","cuvee":"Vieux Savagnin Ouillé","size_ml":500,"max":20}')
    assert not faults
    row = {"title": title, "producer": "Overnoy/Houillon", "size_ml": size, "size_confidence": confidence}
    me = worth._who(row, {"Overnoy/Houillon": scraper.PRODUCERS["Overnoy/Houillon"]})
    return worth.limit_for(me, entries, {500: 0.72, 1500: 2.3})


@pytest.mark.parametrize("title, expected", [
    ("Arbois Pupillin Poulsard Emmanuel Houillon 2018 Pierre Overnoy", 10),
    ("Pierre Overnoy Ploussard 2023", 10),
    ("Pierre Overnoy VSO 2015", 20), ("Overnoy Houillon V.S.O. 2012", 20),
    ("Overnoy-Houillon Vieux Savagnin Ouillé (VSO) 2011", 20),
    ("Pierre Overnoy Savagnin Ouillé 2017", None), ("Overnoy-Houillon Vin Jaune 2015", None),
])
def test_a_limit_finds_its_wine_however_the_shop_writes_it(title, expected):
    assert limit_on(title, confidence="low") == expected


def test_a_premium_worth_paying_leads_and_is_not_filed_as_overpriced():
    worthy = {**HIGH, "signal": "worth", "signal_why": "Worth the premium: x"}
    deal = {**row("B", 20), "classification": "DEAL"}
    body = notify.build_digest_body([deal, worthy])
    assert body.index("Worth the premium") < body.index("DEAL")
    assert "Above the usual price" not in body
    assert notify.subject_for("x", [deal, worthy]).startswith("worth it")


def test_a_silenced_line_stays_silent_however_good_the_price():
    h = {**HIGH, "signal": "worth", "alertable": False, "classification": "NOALERT"}
    assert notify.select_alerts([h], {}, NOW)[0] == []
    assert notify.section_of(h) == "NOALERT"


# --- a whole run ------------------------------------------------------------

EMPTY = {"https://woo.test": "[]", "https://html.test": "<html></html>"}


def bodies(*products):
    return {"https://shopify.test": shopify(list(products)), **EMPTY}


def test_a_sold_out_listing_reaches_the_ledger_and_nothing_else(pipeline):
    pipeline(bodies(product("Zzz Domaine Cuvee 2019", 40, available=False),
                    product("Zzz Domaine Autre 2019", 30)))
    doc = json.loads((pipeline.tmp / "ledger.json").read_text())
    assert sorted(e["state"] for e in doc["listings"].values()) == ["in", "sold"]
    for name in ("seen.json", "hits.json", "observations.json"):
        assert "cuvee-2019" not in (pipeline.tmp / name).read_text().lower()


def test_a_dry_run_writes_no_ledger_and_no_board(pipeline, monkeypatch):
    monkeypatch.setenv("SITE_PASSPHRASE", "a long enough passphrase")
    pipeline(bodies(product("Zzz Domaine Cuvee 2019", 40)), dry_run=True)
    assert not (pipeline.tmp / "ledger.json").exists()
    assert not (pipeline.tmp / "board.enc.json").exists()
