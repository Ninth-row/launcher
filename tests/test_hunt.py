"""The search beyond the listed shops, with no network anywhere near it.

Captions and pages here are written for the tests. Real people's posts taught
the rules and are not kept.
"""
import datetime as dt
import json

import pytest

import board
import crawler
import delivery
import drops
import finds
import hunt
import notify
import scraper

NOW = dt.datetime(2026, 12, 20, 12, tzinfo=dt.timezone.utc)
KEY = "fc-secret-key"
SHOP = "https://cave-inconnue.fr"
WINE = f"{SHOP}/12-ganevat-les-grands-teppes-2018.html"


def product(name="Ganevat Les Grands Teppes 2018", price="120.00", stock="InStock",
            currency="EUR", extra="", links=""):
    data = {"@type": "Product", "name": name,
            "offers": {"price": price, "priceCurrency": currency,
                       "availability": f"https://schema.org/{stock}"}}
    return (f'<html><script type="application/ld+json">{json.dumps(data)}</script>{extra}'
            f'<h1>{name}</h1><a href="/livraison">Livraison</a>{links}</html>')


DELIVERS = "<p>Nous livrons en Allemagne, au Danemark et en Italie.</p>"


class Client:
    request_count, max_requests = 0, 100

    def __init__(self, pages=None, web=(), posts=(), stop=None):
        self.pages, self.web, self.posts, self.stop = pages or {}, web, posts, stop
        self.asked, self.opened = [], []

    def get(self, url, params=None, max_age=None):
        self.request_count += 1
        self.opened.append(url)
        body = self.pages.get(url)
        if body is None:
            raise crawler.UpstreamError("no such page", status_code=404)
        return type("R", (), {"text": body})()

    def api(self, url, key, payload=None):
        self.asked.append((url, key, payload))
        if self.stop:
            raise crawler.UpstreamError("refused", status_code=self.stop)
        rows = self.posts if "instagram" in payload["query"] else self.web
        return type("R", (), {"text": json.dumps(
            {"success": True, "data": {"web": list(rows)}, "creditsUsed": 2})})()


@pytest.fixture
def go(monkeypatch, tmp_path):
    monkeypatch.setattr(finds, "FINDS_PATH", tmp_path / "finds.json")
    monkeypatch.setenv("FIRECRAWL_API_KEY", KEY)
    for name in ("INSTAGRAM_TOKEN", "INSTAGRAM_USER_ID", "INSTAGRAM_SHOPS"):
        monkeypatch.delenv(name, raising=False)

    def run(client, doc=None, now=NOW):
        doc = doc or finds.load()
        hunt.run(doc, client, now)
        return doc
    return run


def web(url=WINE, title="Ganevat Les Grands Teppes"):
    return [{"url": url, "title": title, "description": ""}]


# --- what is kept, and what is not --------------------------------------------

def test_a_bottle_is_kept_with_the_price_and_delivery_its_own_page_states(go):
    doc = go(Client({WINE: product(), f"{SHOP}/livraison": DELIVERS}, web()))
    wine = doc["wines"][WINE]
    assert (wine["state"], wine["price"], wine["stock_stated"]) == ("in", 120, True)
    assert doc["hosts"]["cave-inconnue.fr"]["verdict"] == "yes"


def test_a_shop_that_will_not_send_it_here_is_never_offered(go):
    doc = go(Client({WINE: product(), f"{SHOP}/livraison":
                     "<p>Livraison uniquement en France métropolitaine.</p>"}, web()))
    assert not doc["wines"]
    assert doc["hosts"]["cave-inconnue.fr"]["verdict"] == "no"
    assert finds.rows(doc, NOW) == ([], [], [])


def test_silence_about_delivery_is_neither_a_yes_nor_a_no(go):
    doc = go(Client({WINE: product()}, web()))
    assert doc["wines"][WINE]["state"] == "in"
    assert doc["hosts"]["cave-inconnue.fr"]["verdict"] == "ask"


def test_a_sold_out_page_is_remembered_and_not_offered(go):
    doc = go(Client({WINE: product(stock="OutOfStock")}, web()))
    hits, sold, _ = finds.rows(doc, NOW)
    assert not hits and sold[0]["price"] == 120


def test_a_price_shown_to_an_american_gets_its_tax_back(go):
    abroad = '''<script>var p={"country":{"id_zone":2,"iso_code":"US"},
                "display_taxes_label":false}</script>'''
    doc = go(Client({WINE: product(price="166.67", extra=abroad)}, web()))
    assert doc["wines"][WINE]["price"] == pytest.approx(200, abs=.01)
    assert "before VAT" in doc["wines"][WINE]["asked"]


def test_a_french_price_page_is_left_alone():
    assert not hunt.without_vat('{"country":{"iso_code":"FR"},"display_taxes_label":false}')
    assert not hunt.without_vat('{"country":{"iso_code":"US"},"display_taxes_label":true}')


def test_a_danish_price_is_compared_in_euros_and_shown_as_asked(go):
    doc = go(Client({WINE: product(price="746", currency="DKK")}, web()))
    assert doc["wines"][WINE]["price"] == 100
    assert doc["wines"][WINE]["asked"] == "DKK 746"


@pytest.mark.parametrize("name", ["Ganevat poster A3", "Livre : Ganevat, une vie", "Raffle Ganevat"])
def test_things_nobody_can_drink_are_not_finds(go, name):
    assert not go(Client({WINE: product(name=name)}, web()))["wines"]


def test_a_growers_page_is_opened_up_and_its_price_filters_are_not(go):
    shelf = f"{SHOP}/jura/ganevat"
    page = (f'<h1>Jean-François Ganevat</h1><a href="{WINE}">Ganevat Les Grands Teppes 2018</a>'
            f'<a href="{shelf}?price=0-20">Ganevat 0 à 20 €</a>')
    client = Client({shelf: page, WINE: product()}, web(shelf, "Ganevat"))
    assert WINE in go(client)["wines"]
    assert not [u for u in client.opened if "price=" in u]


def test_an_empty_shelf_at_a_danish_shop_is_worth_knowing(go):
    shelf = "https://vinhandel.dk/collections/ganevat"
    stock = {"products": [{"title": "Ganevat, Chalasses", "handle": "x", "vendor": "Ganevat",
                           "variants": [{"available": False}]}]}
    doc = go(Client({shelf: "<script src='//cdn.shopify.com/a.js'></script><h1>Ganevat</h1>",
                     shelf + "/products.json?limit=250": json.dumps(stock)}, web(shelf, "Ganevat")))
    assert doc["pages"][shelf]["what"] == "soldout"
    payload = board.build({"listings": {}, "shops": {}, "runs": {}}, {}, ["Ganevat"], .75, {},
                          (), finds.delivery_of(doc), doc, NOW)
    assert [s["shop"] for s in payload["hunt"]["shelves"]] == ["vinhandel.dk"]


def test_one_page_that_breaks_the_reader_costs_that_page_only(go, monkeypatch):
    other = f"{SHOP}/13-ganevat-chalasses.html"
    real = hunt.read_product

    def broken(html, url=""):
        if "BROKEN" in html:
            raise AttributeError("something nobody foresaw")
        return real(html, url)
    monkeypatch.setattr(hunt, "read_product", broken)
    doc = go(Client({WINE: "BROKEN", other: product("Ganevat Chalasses 2019")},
                    web() + web(other, "Ganevat Chalasses")))
    assert list(doc["wines"]) == [other]


# --- spending and saying ------------------------------------------------------

def test_the_key_goes_to_the_search_and_into_no_log(go, capsys):
    client = Client({WINE: product()}, web())
    go(client)
    assert client.asked and all(u.startswith("https://api.firecrawl.dev/") and k == KEY
                                and KEY not in u + json.dumps(p) for u, k, p in client.asked)
    log = capsys.readouterr().out
    # The log of a public repository is public.
    assert KEY not in log and "cave-inconnue" not in log and "Ganevat" not in log


def test_an_index_that_refuses_is_asked_once_and_reported(go):
    client = Client(stop=402)
    doc = go(client)
    assert len(client.asked) == 1 and doc["problem"]


def test_no_key_is_said_out_loud(go, monkeypatch):
    monkeypatch.delenv("FIRECRAWL_API_KEY")
    client = Client()
    assert "no search key" in go(client)["problem"] and not client.asked


def test_a_month_of_credits_is_never_overspent(go):
    doc = finds.load()
    doc["spent"]["2026-12"] = 10 ** 6
    client = Client()
    go(client, doc)
    assert not client.asked


def test_no_search_names_the_owner_or_a_price_aggregator():
    said = " ".join(hunt.WEB_QUERIES + hunt.POST_QUERIES).lower()
    assert "@" not in said and "danmark" not in said.replace("køb", "")
    assert any("wine-searcher" in h for h in hunt.NOT_SHOPS)


def test_a_find_nobody_has_checked_lately_is_no_longer_for_sale(go):
    doc = go(Client({WINE: product()}, web()))
    assert finds.rows(doc, NOW)[0]
    assert not finds.rows(doc, NOW + dt.timedelta(days=finds.BELIEVED_DAYS + 1))[0]


# --- delivery -----------------------------------------------------------------

@pytest.mark.parametrize("text, verdict", [
    ("Vi leverer til hele Danmark", "yes"),
    ("Livraison : Belgique, Danemark, Espagne", "yes"),
    ("Livraison uniquement en France métropolitaine", "no"),
    ("Contact us", "ask"),
    ("We deliver to France, Europe and several non-EU countries", "likely"),
    ("The word natural is not regulated worldwide", "ask"),
    ("Shipping</p><p>DENMARK</p><p>1 to 3 bottles 31 EUR", "yes"),
    ("Congo</p><p>Cuba</p><p>Denmark", "likely"),
    ("Danmark (DKK kr)", "ask"),
    ("Commandes hors Union Européenne : sans TVA", "ask"),
])
def test_a_delivery_page_is_judged_by_its_own_words(text, verdict):
    assert delivery.judge(f"<p>{text}</p>")[0] == verdict


def test_every_shop_we_read_has_an_answer_about_denmark():
    known = delivery.load_shops()
    missing = [s["name"] for s in scraper.SHOPS if s.get("verified") and s["name"] not in known]
    assert not missing, "read their delivery pages and add them to delivery.yaml"


def test_a_bare_yes_or_no_in_the_file_is_still_a_word(tmp_path):
    path = tmp_path / "d.yaml"
    path.write_text("a:\n  verdict: yes\nb:\n  verdict: no\n")
    assert {k: v["verdict"] for k, v in delivery.load_shops(path).items()} == {"a": "yes", "b": "no"}
    path.write_text("a:\n  verdict: perhaps\n")
    with pytest.raises(ValueError):
        delivery.load_shops(path)


def test_an_example_address_is_not_a_contact():
    assert delivery.contact_on("your@email.com logo@2x.png cave@boutique.fr") == "cave@boutique.fr"


def test_a_bottle_that_cannot_come_here_is_left_out_of_mail_and_board():
    hit = {"shop": "x", "url": "u"}
    finds.explain([hit], finds.load("/nowhere"), {"x": {"verdict": "no"}})
    assert hit["alertable"] is False


# --- posts --------------------------------------------------------------------

@pytest.mark.parametrize("title, excerpt, verdict", [
    ("Cave du Port | Arrivage Ganevat !", "Arrivage Ganevat ! Quantités limitées, disponible en boutique.", "shop"),
    ("Paul | Dinner with friends", "Dinner with friends, we drank a Ganevat, notes of walnut and salt.", "private"),
    ("Ganevat 2018", "Ganevat 2018", "silent"),
    # A customer, with a shop's words from another post joined on.
    ("Went to a cave in Lyon and bought a couple ...",
     "Went to a cave in Lyon and bought a couple bottles ... ARRIVAGE Ganevat", "private"),
    ("Ganevat Chalasses dans la lumière ...",
     "Ganevat Chalasses dans la lumière du soir ... Nouvel arrivage à la cave", "maybe"),
])
def test_a_shop_and_a_dinner_are_told_apart(title, excerpt, verdict):
    assert drops.read(title, excerpt)["verdict"] == verdict


def test_a_shops_own_page_counts_and_a_drinkers_does_not():
    def one(handle, text):
        return drops.post({"url": f"https://www.instagram.com/{handle}/?hl=fr",
                           "title": f"X (@{handle})", "description": text},
                          scraper.match_producers, NOW)
    assert one("cavex", "Ganevat vient d'arriver, quantités limitées, disponible")["undated"]
    assert one("paulx", "Ganevat for my birthday dinner, what a wine") is None


def test_a_post_is_mailed_once_and_only_when_a_shop_wrote_it():
    doc = finds.load("/nowhere")
    base = {"posted": NOW.isoformat(), "producers": ["Ganevat"]}
    doc["posts"] = {"a": {**base, "verdict": "shop"}, "b": {**base, "verdict": "maybe"},
                    "c": {**base, "verdict": "shop", "mailed": True}}
    assert finds.news(doc, NOW) == [doc["posts"]["a"]]


# --- the right price, and shops that charge too much --------------------------

def old_prestashop(price="825", strip=("75", "65"), label=""):
    """prestige-cellar's markup: the bottle, then a strip of similar wines
    tagged exactly as thoroughly, and drawn afresh on every visit."""
    cards = "".join(
        f'<div itemscope itemtype="http://schema.org/Product"><h5 itemprop="name">Tissot</h5>'
        f'<div itemprop="offers" itemscope itemtype="http://schema.org/Offer">'
        f'<meta itemprop="price" content="{p}"><meta itemprop="priceCurrency" content="EUR"></div></div>'
        for p in strip)
    return (f'<script>var noTaxForThisProduct=true;var taxRate=0;</script>'
            f'<div itemscope itemtype="https://schema.org/Product"><h1 itemprop="name">Bruyere-Houillon '
            f'- Arbois Pupillin "Poulsard" 2014 MAGNUM</h1><form id="buy_block"><p itemprop="offers" itemscope '
            f'itemtype="https://schema.org/Offer"><span itemprop="price" content="{price}">{price},00 € {label}'
            f'</span><meta itemprop="priceCurrency" content="EUR"></p></form></div>{cards}')


def test_a_neighbours_price_is_never_this_bottles():
    for strip in (("75", "65"), ("1500",), ()):
        assert hunt.read_product(old_prestashop(strip=strip))["price"] == 825
    # Nothing marked up as this bottle's own: no price rather than another's.
    page = old_prestashop().replace('content="825"', "").replace("825,00 €", "")
    assert hunt.read_product(page) is None


def test_an_older_shop_that_drops_the_tax_for_abroad_is_noticed(go):
    doc = go(Client({WINE: old_prestashop() + DELIVERS}, web()))
    assert doc["wines"][WINE]["price"] == 990
    assert not hunt.without_vat(old_prestashop(label="TTC"))


def test_a_price_read_wrongly_before_is_hidden_then_corrected_and_is_no_drop(go):
    doc = go(Client({WINE: product() + DELIVERS}, web()))
    wine = doc["wines"][WINE]
    assert finds.believed(wine, NOW) and not wine["corrected"]
    wine.pop("reader")
    wine["price"] = 900
    assert not finds.believed(wine, NOW) and finds.rows(doc, NOW)[0] == []

    doc = go(Client({WINE: product() + DELIVERS}, web()), doc)
    hit = finds.rows(doc, NOW)[0][0]
    assert hit["price"] == 120 and hit["corrected"]
    entry = {"shop": "cave-inconnue.fr", "url": WINE, "state": "sold", "price": 900,
             "history": [["2026-12-01", 900]], "went": {"price": 900, "date": "2026-12-02"}}
    clean = finds.clean_ledger({"k": entry}, doc)["k"]
    assert (clean["history"], clean["went"]["price"]) == ([], 120)
    before = {notify.item_key(hit): {"last_alerted_price": 900, "last_alerted_at": NOW.isoformat(),
                                     "last_seen_at": NOW.isoformat()}}
    news, state = notify.select_alerts([hit], before, NOW)
    assert news == [] and state[notify.item_key(hit)]["last_alerted_price"] == 120

    doc = go(Client({WINE: product() + DELIVERS}, web()), doc)
    assert not doc["wines"][WINE]["corrected"]


def test_a_shop_the_owner_left_out_is_forgotten_everywhere(go):
    url = "https://www.prestige-cellar.fr/fr/jura/1-ganevat-les-grands-teppes-2018.html"
    finds.save({"wines": {url: {"shop": "prestige-cellar.fr"}}, "pages": {url: {}},
                "hosts": {"prestige-cellar.fr": {}}, "waiting": [url]})
    doc = finds.load()
    assert not (doc["wines"] or doc["pages"] or doc["hosts"] or doc["waiting"])
    client = Client({url: product() + DELIVERS}, web(url))
    assert not go(client, doc)["wines"] and url not in client.opened
    assert finds.clean_ledger({"k": {"shop": "prestige-cellar.fr"}}, doc) == {}


def listing(shop, price, **more):
    return {"shop": shop, "producer": "Labet", "price": price, "size_ml": 750, **more}


def dear(*rows, ours=(40, 50, 60, 90)):
    finds.judge_prices(rows, [listing("winenot", p) for p in ours], {"a.fr", "b.fr"}, {1500: 2.3})
    return [bool(r.get("dear")) for r in rows]


def test_a_found_bottle_far_above_our_own_shops_is_dear():
    assert dear(listing("a.fr", 200), listing("b.fr", 92)) == [True, False]
    # Our own shops, a magnum at a bottle's price, and a grower whose range
    # reaches that high are none of them dear.
    assert dear(listing("winenot", 900), listing("a.fr", 200, size_ml=1500)) == [False, False]
    assert dear(listing("a.fr", 200), ours=(40, 50, 60, 220)) == [False]
    # The same wine elsewhere is better evidence than the grower's range.
    assert dear(listing("a.fr", 200, ratio=1.4, reference_basis="same wine at 2 shops")) == [False]


def test_a_find_nobody_can_price_is_for_the_board_and_not_the_inbox():
    rows = [listing(s, 900, **m) for s, m in (("a.fr", {}), ("winenot", {}), ("b.fr", {"wanted": True}))]
    finds.judge_prices(rows, [], {"a.fr", "b.fr"}, {})
    finds.explain(rows, {"wines": {}}, {})
    assert [r.get("alertable", True) for r in rows] == [False, True, True]


def test_the_last_price_judges_our_own_shops_too():
    last = {"last_price": {"price": 55}}
    assert dear(listing("winenot", 90, **last), listing("winenot", 100, **last)) == [False, True]


def test_far_over_the_owners_own_limit_is_dear_whatever_else_says_yes():
    assert dear(listing("winenot", 12, limit=10), listing("winenot", 13, limit=10, signal="release"),
                listing("a.fr", 13, limit=10, signal="worth"), listing("a.fr", None, limit=10)
                ) == [False, True, True, False]


def test_a_resale_that_sold_out_is_not_the_price_to_beat():
    kept = finds.chosen_only({"a": {"shop": "a.fr"}, "b": {"shop": "winenot"},
                              "c": {"shop": "ours.fr"}}, {"ours.fr"})
    assert list(kept) == ["b", "c"]


def test_a_bottle_held_back_for_its_price_is_mailed_when_it_comes_within_reach():
    hit = {**listing("a.fr", 300), "url": WINE, "title": "x", "alertable": False}
    news, state = notify.select_alerts([hit], {}, NOW)
    assert news == []
    news, state = notify.select_alerts([{**hit, "price": 80, "alertable": True}], state, NOW)
    assert [h["alert_reason"] for h in news] == ["new"]
    assert notify.select_alerts([{**hit, "price": 80, "alertable": True}], state, NOW)[0] == []


def test_a_shop_that_is_mostly_dear_is_dear_altogether():
    unknown = {**listing("a.fr", 80), "producer": "Roumier"}
    assert dear(listing("a.fr", 300), listing("a.fr", 200), unknown) == [True, True, True]


def test_the_owners_own_figures_outrank_a_dear_price():
    assert dear(listing("a.fr", 200, wanted=True), listing("a.fr", 200, signal="worth")) == [False, False]


def test_a_dear_bottle_is_kept_out_of_the_mail(go):
    doc = go(Client({WINE: product() + DELIVERS}, web()))
    hit = {**finds.rows(doc, NOW)[0][0], "dear": "x"}
    finds.explain([hit], doc, finds.delivery_of(doc))
    assert hit["alertable"] is False
