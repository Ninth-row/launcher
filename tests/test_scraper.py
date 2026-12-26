import inspect
import json
import re
from pathlib import Path

import pytest

import scraper

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name):
    return json.loads((FIXTURES / name).read_text())


class FakeJSONResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class FakeTextResponse:
    def __init__(self, text):
        self.text = text

    @property
    def content(self):
        """Even a canned text response has bytes. The PDF route reads
        `.content`, and without this the fixture test crashed the moment
        fetch_html reached it -- which failed the probe's own pre-commit
        suite and refused a shop the probe had just read successfully."""
        return self.text.encode("utf-8")

    def raise_for_status(self):
        pass


class FakeCrawler:
    """Stands in for crawler.Crawler in fetch-shape/producer-matching tests
    -- these don't care about robots/rate-limit/backoff, just about what
    check_shop() does with a canned response."""

    def __init__(self, response):
        self._response = response
        self.request_count = 0
        self.max_requests = 1000

    def get(self, url, params=None, max_age=None):
        self.request_count += 1
        return self._response


def shop_by_name(name):
    return next(s for s in scraper.SHOPS if s["name"] == name)


def test_shopify_fixture_matches_ganevat_and_ignores_other_wines():
    data = load_json("example-shopify-shop.json")
    shop = shop_by_name("example-shopify-shop")

    hits = scraper.check_shop(shop, FakeCrawler(FakeJSONResponse(data)))

    assert len(hits) == 1
    assert hits[0]["producer"] == "Ganevat"
    assert hits[0]["price"] == pytest.approx(68.00)


def test_woocommerce_fixture_matches_labet():
    data = load_json("example-woo-shop.json")
    shop = shop_by_name("example-woo-shop")

    hits = scraper.check_shop(shop, FakeCrawler(FakeJSONResponse(data)))

    assert len(hits) == 1
    assert hits[0]["producer"] == "Labet"
    assert hits[0]["price"] == pytest.approx(39.00)


def test_html_fixture_matches_overnoy_houillon_alias():
    html = (FIXTURES / "example-html-shop.html").read_text()
    shop = shop_by_name("example-html-shop")

    hits = scraper.check_shop(shop, FakeCrawler(FakeTextResponse(html)))

    assert len(hits) == 1
    assert hits[0]["producer"] == "Overnoy/Houillon"
    assert hits[0]["price"] == pytest.approx(189.00)


def test_empty_html_response_raises_empty_response_error():
    shop = shop_by_name("example-html-shop")

    with pytest.raises(scraper.EmptyResponseError):
        scraper.fetch_html(shop, FakeCrawler(FakeTextResponse("   ")))


def test_alias_matching_is_accent_and_case_insensitive(monkeypatch):
    # A synthetic roster: naming a real producer here pinned today's config
    # as an invariant, and the test failed the moment one was dropped --
    # which is a legitimate edit, not a regression.
    monkeypatch.setattr(scraper, "PRODUCERS", {"Zzz Estate": ["zzz estate"]})
    assert scraper.match_producers("Domaine ZZZ ESTATE Chardonnay") == ["Zzz Estate"]
    # Accents are stripped from text and alias alike, so an accented
    # spelling of an unaccented alias still matches -- that is the point.
    assert scraper.match_producers("cuvee by zzz éstate") == ["Zzz Estate"]
    assert scraper.match_producers("some unrelated winery") == []

    monkeypatch.setattr(scraper, "PRODUCERS", {"Zzz Éstate": ["zzz éstate"]})
    assert scraper.match_producers("ZZZ ESTATE Chardonnay") == ["Zzz Éstate"]
    assert scraper.match_producers("zzz éstate chardonnay") == ["Zzz Éstate"]


@pytest.mark.parametrize("text,expected", [
    # The two real separators, both from committed captures: PrestaShop
    # renders every four-figure price this way, and pangee lists a Selosse
    # pack at 1 600,00 EUR.
    ("1\u00a0600,00 \u20ac", 1600.0),
    ("3\u202f259,00 \u20ac", 3259.0),
    ("1 250,00 \u20ac", 1250.0),
    ("\u20ac1 250,00", 1250.0),
    ("1.250,00 \u20ac", 1250.0),          # dot grouping, half of Europe
    ("9 999,00 \u20ac", 9999.0),
    ("45,00 \u20ac", 45.0),               # and the ordinary case, unchanged
    ("12,50 \u20ac", 12.5),
])
def test_a_thousands_separator_is_part_of_the_number(text, expected):
    """A EUR 1600 bottle was recorded as EUR 600: the pattern started
    matching at the 600. The error only ever points downwards -- towards
    DEAL -- and it lands on the dearest bottles in the watchlist. Worse than
    the wrong verdict, that number was every other shop's reference for the
    180 days an observation lives."""
    assert scraper.parse_price(text) == expected


def test_a_price_below_a_credible_bottle_is_not_a_price():
    """`EUR 1 250,00` once read as 1.00, and a 1.00 reference makes every
    honest listing of that wine a HIGH. pdflist has had this floor since it
    was written."""
    assert scraper.parse_price("1,50 \u20ac") is None
    assert scraper.parse_price("0,00 EUR") is None
    assert scraper.parse_price("7,20 \u20ac") == 7.20


def test_price_parser_ignores_bare_vintage_year():
    assert scraper.parse_price("2018 Domaine Ganevat Chardonnay") is None
    assert scraper.parse_price("Domaine Ganevat 2018 - 45,00€") == pytest.approx(45.00)
    assert scraper.parse_price("$89.99 (vintage 2019)") == pytest.approx(89.99)


def test_price_parser_ignores_vintage_with_explicit_currency_code():
    assert scraper.parse_price("Chardonnay 2020 210,00 EUR") == pytest.approx(210.0)


def test_a_vintage_before_a_symbol_first_price_is_not_the_price():
    """Every verified HTML shop is French and writes "45,00 €" -- number
    first. Belgium and the Netherlands write "€45,00", and against that the
    number-then-marker branch matched the *vintage* plus the following
    price's symbol: "Ganevat Poulprix 2022 €45,00" parsed as 2022.0.

    market.py keeps observations for 180 days and needs only one other shop
    to set a reference, so a single poisoned row makes an honest EUR 44
    bottle elsewhere a DEAL -- and the correction later reads as a 97.8%
    price drop, which is exactly the news that ignores the cooldown."""
    assert scraper.parse_price("Ganevat Poulprix 2022 €45,00") == pytest.approx(45.00)
    assert scraper.parse_price("Riesling 2018 €24,50") == pytest.approx(24.50)
    assert scraper.parse_price("Overnoy Arbois Pupillin 2015 €125,00") == pytest.approx(125.0)


def test_a_year_with_a_currency_marker_and_nothing_else_is_not_a_price():
    """No number beats a confident wrong one: a real EUR 2018 bottle written
    "2018 €" is lost to this, and that is the trade."""
    assert scraper.parse_price("Arbois 2018 €") is None
    assert scraper.parse_price("2019 EUR") is None


def test_a_price_that_looks_like_a_year_is_still_a_price():
    """The guard looks past a decimal part, so the clavelin at 2018,50 EUR
    keeps its price. (CLAUDE.md's warning about match_key turning "2018,50 €"
    into "2018 50" is about the same string from the other direction.)"""
    assert scraper.parse_price("Vin jaune 2018,50 €") == pytest.approx(2018.50)
    assert scraper.parse_price("€2018") == pytest.approx(2018.0)


def test_rejecting_a_year_does_not_expose_its_own_tail():
    """Rejecting "2022 €" must not leave "022 €" behind for the next pass to
    match as EUR 22 -- which is what happens without a left boundary."""
    assert scraper.parse_price("Poulprix 2022 €") is None
    assert scraper.PRICE_PATTERN.search("2022 €") is None


def test_unverified_shops_are_skipped_by_main(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setattr(scraper, "DRY_RUN", True)
    # Keep this test from writing into the repo's real seen.json/hits.json.
    import notify
    monkeypatch.setattr(notify, "STATE_PATH", tmp_path / "seen.json")
    monkeypatch.setattr(notify, "HITS_PATH", tmp_path / "hits.json")

    # main() builds its own Crawler, so once any shop is verified this test
    # would make live requests to real shops -- slow, flaky, and rude. Stub
    # the crawl layer out entirely; this test is about the skip logic.
    import crawler as crawler_mod

    class NoNetwork:
        request_count = 0
        max_requests = 999

        def get(self, url, params=None, max_age=None):
            raise AssertionError(f"test must not hit the network: {url}")

    monkeypatch.setattr(crawler_mod, "Crawler", lambda *a, **k: NoNetwork())

    scraper.main()

    out = capsys.readouterr().out
    for shop in scraper.SHOPS:
        if not shop.get("verified", True):
            assert f"[{shop['name']}] skipped: unverified placeholder" in out


REAL_SHOPS = [s for s in scraper.SHOPS if not s["name"].startswith("example-")]
UNVERIFIED = [s for s in REAL_SHOPS if not s.get("verified")]
VERIFIED = [s for s in REAL_SHOPS if s.get("verified")]


def fixture_for(shop):
    ext = "html" if shop["platform"] == "html" else "json"
    return FIXTURES / f"{shop['name']}.{ext}"


def crawler_for(shop):
    path = fixture_for(shop)
    if shop["platform"] == "html":
        return FakeCrawler(FakeTextResponse(path.read_text()))
    return FakeCrawler(FakeJSONResponse(json.loads(path.read_text())))


@pytest.mark.parametrize("shop_name", [s["name"] for s in UNVERIFIED] or ["__none__"])
def test_unverified_shop_fixture_parses_without_crashing(shop_name):
    # Placeholder content, so this only proves the guessed selectors don't
    # crash -- not that they're right. Verified shops are covered below,
    # against their real fixtures.
    if shop_name == "__none__":
        pytest.skip("no unverified shops left")
    shop = shop_by_name(shop_name)
    scraper.check_shop(shop, crawler_for(shop))


@pytest.mark.parametrize("shop_name", [s["name"] for s in VERIFIED] or ["__none__"])
def test_verified_shop_fixture_yields_real_products(shop_name):
    # A verified shop's fixture is a real saved response, so it must parse
    # into actual products -- an empty parse means the adapter has drifted.
    if shop_name == "__none__":
        pytest.skip("no verified shops yet")
    import autoselect
    shop = shop_by_name(shop_name)
    body = fixture_for(shop).read_text() if shop["platform"] == "html" else ""

    # A shop whose catalogue is a document is settled before the fetcher runs.
    # purewijnen publishes its whole range as a PDF and has no price anywhere
    # in its HTML, so its fixture is the page that links the list: it cannot
    # parse to products, and a canned HTML response cannot stand in for the
    # document either -- handing that page to the PDF reader is how this test
    # crashed and refused a shop the probe had just read successfully. What
    # must hold for such a fixture is that it still leads somewhere.
    if body and autoselect.find_pdf_link(body, shop["url"]):
        return

    items = scraper.FETCHERS[shop["platform"]](shop, crawler_for(shop))
    if items:
        assert any(i["title"] for i in items), f"{shop_name} fixture has no product titles"
        return

    # Some shops have no crawlable catalogue and are reached through a
    # producer index instead. Their fixture is that index, and one canned
    # response cannot stand in for the grower pages the adapter goes on to
    # follow -- the stub hands the index back sixteen times, so the parse
    # is legitimately empty. What must hold for such a fixture is that it
    # still names producers we watch.
    growers = autoselect.find_producer_links(
        body, shop["url"], scraper.match_producers)
    assert growers, (
        f"{shop_name} is verified but its fixture yields no products, no link "
        f"to any producer we watch, and no catalogue document"
    )


def test_every_shop_has_a_fixture_matching_its_platform():
    # Guards the drift that broke things when platforms were corrected:
    # a JSON shop must not be left holding an .html fixture.
    for shop in REAL_SHOPS:
        assert fixture_for(shop).exists(), (
            f"{shop['name']} is platform={shop['platform']} but has no "
            f"{fixture_for(shop).suffix} fixture"
        )


# The markers the fixture generators actually write -- probe.py and
# apply_issue.write_shop_fixture. Matching the bare word "placeholder"
# instead rejected a real saved page, because every shop's search box is
# an <input placeholder="Rechercher">: the test called a genuine fixture
# fake and blocked the commit that would have brought the shop live.
PLACEHOLDER_MARKER = re.compile(r"PLACEHOLDER\s+(?:FIXTURE|--)", re.I)


def test_verified_shops_do_not_carry_placeholder_fixtures():
    # The whole point of `verified` is that the fixture is real. If a
    # placeholder marker survives, the flag is lying.
    for shop in VERIFIED:
        body = fixture_for(shop).read_text()
        assert not PLACEHOLDER_MARKER.search(body), (
            f"{shop['name']} is verified but its fixture is still a placeholder"
        )


def test_the_placeholder_marker_matches_what_the_generators_write():
    """Both generators must keep writing something this recognises, or the
    check above silently passes on a fake fixture."""
    import apply_issue
    assert PLACEHOLDER_MARKER.search("UNVERIFIED PLACEHOLDER FIXTURE for x")
    assert PLACEHOLDER_MARKER.search("PLACEHOLDER -- replace with a real listing")
    # ...and must not fire on ordinary markup.
    assert not PLACEHOLDER_MARKER.search('<input placeholder="Rechercher un vin">')
    assert not PLACEHOLDER_MARKER.search('placeholder="Search"')

    src = inspect.getsource(apply_issue.write_shop_fixture)
    assert "PLACEHOLDER" in src


def test_levinnaturel_fixture_has_labet_hit():
    # Levinnaturel genuinely stocks Domaine Labet (confirmed by probe run
    # 30255245592), so its fixture -- placeholder or real -- should show it.
    shop = shop_by_name("levinnaturel")
    hits = scraper.check_shop(shop, crawler_for(shop))
    assert any(h["producer"] == "Labet" for h in hits)


class PagingCrawler:
    """Serves a scripted sequence of pages, recording the page numbers
    actually requested so pagination behaviour can be asserted."""

    def __init__(self, pages, budget_after=None):
        self._pages = pages
        self._budget_after = budget_after
        self.request_count = 0
        self.max_requests = 1000
        self.pages_requested = []

    def get(self, url, params=None, max_age=None):
        page = (params or {}).get("page")
        self.pages_requested.append(page)
        if self._budget_after is not None and len(self.pages_requested) > self._budget_after:
            import crawler
            raise crawler.BudgetExceeded(url)
        self.request_count += 1
        index = (page or 1) - 1
        body = self._pages[index] if index < len(self._pages) else self._empty()
        return FakeTextResponseJSON(body)

    def _empty(self):
        return {"products": []} if isinstance(self._pages[0], dict) else []


class FakeTextResponseJSON:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def shopify_page(n, count):
    return {"products": [
        {"title": f"Wine {n}-{i}", "vendor": "V", "handle": f"w-{n}-{i}",
         "body_html": "", "variants": [{"price": "10.00"}]}
        for i in range(count)
    ]}


def woo_page(n, count):
    return [
        {"name": f"Wine {n}-{i}", "permalink": f"https://s/{n}/{i}",
         "short_description": "", "description": "",
         "prices": {"price": "1000", "currency_minor_unit": 2}}
        for i in range(count)
    ]


def test_shopify_walks_all_pages_until_short_page():
    shop = shop_by_name("example-shopify-shop")
    pages = [shopify_page(1, scraper.SHOPIFY_PAGE_SIZE),
             shopify_page(2, scraper.SHOPIFY_PAGE_SIZE),
             shopify_page(3, 7)]
    c = PagingCrawler(pages)

    items = scraper.fetch_shopify(shop, c)

    assert len(items) == scraper.SHOPIFY_PAGE_SIZE * 2 + 7
    assert c.pages_requested == [1, 2, 3]


def test_shopify_stops_on_empty_page():
    shop = shop_by_name("example-shopify-shop")
    c = PagingCrawler([shopify_page(1, scraper.SHOPIFY_PAGE_SIZE), {"products": []}])

    items = scraper.fetch_shopify(shop, c)

    assert len(items) == scraper.SHOPIFY_PAGE_SIZE
    assert c.pages_requested == [1, 2]


def test_shopify_single_short_page_makes_one_request():
    shop = shop_by_name("example-shopify-shop")
    c = PagingCrawler([shopify_page(1, 12)])

    items = scraper.fetch_shopify(shop, c)

    assert len(items) == 12
    assert c.pages_requested == [1]


def test_pagination_respects_max_pages_cap(capsys):
    shop = shop_by_name("example-shopify-shop")
    pages = [shopify_page(n, scraper.SHOPIFY_PAGE_SIZE) for n in range(scraper.MAX_PAGES_PER_SHOP + 5)]
    c = PagingCrawler(pages)

    items = scraper.fetch_shopify(shop, c)

    assert len(c.pages_requested) == scraper.MAX_PAGES_PER_SHOP
    assert len(items) == scraper.SHOPIFY_PAGE_SIZE * scraper.MAX_PAGES_PER_SHOP
    assert "TRUNCATED" in capsys.readouterr().out


def test_budget_exhaustion_mid_pagination_keeps_earlier_pages(capsys):
    shop = shop_by_name("example-shopify-shop")
    pages = [shopify_page(n, scraper.SHOPIFY_PAGE_SIZE) for n in range(5)]
    c = PagingCrawler(pages, budget_after=2)

    items = scraper.fetch_shopify(shop, c)

    # Two full pages survived; the run didn't lose them to the budget.
    assert len(items) == scraper.SHOPIFY_PAGE_SIZE * 2
    assert "TRUNCATED" in capsys.readouterr().out


def test_woocommerce_walks_all_pages():
    shop = shop_by_name("example-woo-shop")
    pages = [woo_page(1, scraper.WOO_PAGE_SIZE), woo_page(2, 4)]
    c = PagingCrawler(pages)

    items = scraper.fetch_woocommerce(shop, c)

    assert len(items) == scraper.WOO_PAGE_SIZE + 4
    assert c.pages_requested == [1, 2]


def test_producer_deep_in_catalogue_is_found():
    # The regression this whole change exists to prevent: a tracked
    # producer sitting on page 3 must not read as "not in stock".
    shop = shop_by_name("example-shopify-shop")
    page3 = shopify_page(3, 2)
    page3["products"][1]["title"] = "Pierre Overnoy Arbois Pupillin Ploussard 2019"
    pages = [shopify_page(1, scraper.SHOPIFY_PAGE_SIZE),
             shopify_page(2, scraper.SHOPIFY_PAGE_SIZE),
             page3]

    hits = scraper.check_shop(shop, PagingCrawler(pages))

    assert [h["producer"] for h in hits] == ["Overnoy/Houillon"]


def test_html_shops_all_declare_selectors():
    # A regression guard: an html shop without selectors raises KeyError
    # deep inside fetch_html at run time rather than failing loudly here.
    for shop in scraper.SHOPS:
        if shop["platform"] == "html":
            for key in ("item_selector", "title_selector", "price_selector"):
                assert key in shop, f"{shop['name']} (html) is missing {key}"


def test_an_index_fixture_satisfies_the_verified_shop_check():
    """The producer-index branch of the check above, exercised directly
    against the real leszinzinsduvin index so it cannot rot unnoticed."""
    import autoselect
    body = (FIXTURES / "leszinzinsduvin-domaines-excerpt.html").read_text()

    # It is an index: no prices on it at all.
    assert autoselect.find_products(
        body, "https://www.leszinzinsduvin.com/domaines.php",
        scraper.PRICE_PATTERN, scraper.parse_price) == []
    # ...but it names growers we watch, which is what makes it usable.
    growers = autoselect.find_producer_links(
        body, "https://www.leszinzinsduvin.com/domaines.php", scraper.match_producers)
    assert {p for p, _ in growers} >= {"Ganevat", "Bruyere Houillon"}


# --- shared surnames must not collide ----------------------------------------

OTHER_ESTATES = [
    "Chardonnay Charmille 2023 - Domaine Overnoy",
    "Trousseau 2023 - Domaine Overnoy",
    "Overnoy-Crinquand Ploussard 2020",
    "Overnoy Jean Louis et Guillaume, Arbois",
    "Corentin Houillon, Savoie",
    "Charlotte et Aurelien Houillon",
    "Fimbel-Houillon",
]


@pytest.mark.parametrize("title", OTHER_ESTATES)
def test_another_estate_is_not_reported_as_pupillin(title):
    """Several unrelated Jura and Savoie growers share these surnames.
    Asserting the misattribution is absent rather than that nothing
    matches, so tracking one of them later stays legitimate."""
    assert "Overnoy/Houillon" not in scraper.match_producers(title)


@pytest.mark.parametrize("title", [
    "Overnoy-Houillon Arbois Pupillin 2018",
    "Overnoy Pierre/Houillon Emmanuel",
    "Pierre Overnoy Arbois Pupillin",
    "Emmanuel Houillon Ploussard",
])
def test_the_pupillin_estate_still_matches_however_it_is_written(title):
    assert scraper.match_producers(title) == ["Overnoy/Houillon"]


# Real listings, from caves-carriere's own grower index and a captured
# product title. Christophe runs Domaine Georges Roumier; Laurent and Herve
# Roumier are separate estates, and Pierre and Francois Labet are a Burgundy
# family unrelated to the Jura Domaine Labet.
NAMESAKE_LISTINGS = [
    ("Clos-Vougeot Grand Cru ROUMIER LAURENT 2021 Rouge 75cl", "Roumier"),
    ("ROUMIER LAURENT", "Roumier"),
    ("LABET PIERRE", "Labet"),
    ("LABET FRANCOIS", "Labet"),
    ("Pierre Labet Beaune Clos du Dessus des Marconnets 2021", "Labet"),
]


@pytest.mark.parametrize("title,not_this", NAMESAKE_LISTINGS)
def test_a_namesake_is_not_reported_as_the_estate_we_watch(title, not_this):
    """A bare surname is kept where the shops need it, so the namesake is
    what carries the distinction. A Bourgogne at EUR 20 scored against a Jura
    reference is a false DEAL, not merely a wrong label."""
    assert not_this not in scraper.match_producers(title)


@pytest.mark.parametrize("title,expected", [
    ("Chercheurs d'or 2009 Labet", "Labet"),
    ("vin jaune 2018 Domaine Labet", "Labet"),
    ("Labet alain - Jura Bugey Savoie", "Labet"),
    ("Famille Labet Cotes du Jura", "Labet"),
    ("Bonnes-Mares Grand Cru ROUMIER CHRISTOPHE 2019", "Roumier"),
    ("Chambolle-Musigny ROUMIER GEORGES 2020", "Roumier"),
])
def test_the_estate_we_watch_still_matches_however_it_is_written(title, expected):
    """Every one of these is a real listing too. The namesakes must not cost
    us the bottles the bare surname exists to catch."""
    assert expected in scraper.match_producers(title)


def test_a_namesake_is_never_reported_as_a_producer_of_its_own():
    assert scraper.match_producers("LABET PIERRE Beaune 2021") == []
    assert not set(scraper.NAMESAKES) & set(scraper.PRODUCERS)


def test_a_grower_the_shops_spell_differently_is_still_matched():
    """leszinzinsduvin's grower page reads "Romain Lowson et Ariane Stern".
    Watching only "Lawson" reported him missing from every shop -- which
    looks exactly like an alias typo, and was one, just not ours."""
    assert scraper.match_producers(
        "Romain Lowson et Ariane Stern se sont installes dans le Jura") \
        == ["Romain Lawson"]
    assert scraper.match_producers("Romain Lawson Chardonnay 2022") \
        == ["Romain Lawson"]


def test_bruyere_houillon_is_its_own_estate():
    assert scraper.match_producers("Bruyère houillon Savagnin") == ["Bruyere Houillon"]


# --- stock, as the platform reports it ---------------------------------------

def shopify_payload(available, title="Poulprix 2024 Ganevat"):
    variant = {"price": "29.00", "title": "Default"}
    if available is not None:
        variant["available"] = available
    return {"products": [{"title": title, "vendor": "Ganevat", "handle": "p",
                          "variants": [variant]}]}


def one_page(payload):
    class Paged(FakeCrawler):
        def __init__(self):
            super().__init__(None)
            self.n = 0

        def get(self, url, params=None, max_age=None):
            self.n += 1
            empty = {"products": []} if isinstance(payload, dict) else []
            return FakeJSONResponse(payload if self.n == 1 else empty)
    return Paged()


def test_a_sold_out_shopify_variant_is_not_alerted():
    shop = shop_by_name("example-shopify-shop")
    assert scraper.fetch_shopify(shop, one_page(shopify_payload(False)))
    assert scraper.check_shop(shop, one_page(shopify_payload(False))) == []


def test_an_available_shopify_variant_still_alerts():
    shop = shop_by_name("example-shopify-shop")
    assert len(scraper.check_shop(shop, one_page(shopify_payload(True)))) == 1


def test_an_unstated_shopify_stock_is_not_treated_as_sold_out():
    """Silence from the API is not a reason to hide a wine."""
    shop = shop_by_name("example-shopify-shop")
    assert len(scraper.check_shop(shop, one_page(shopify_payload(None)))) == 1


def test_a_title_saying_epuise_is_caught_even_when_the_api_is_silent():
    shop = shop_by_name("example-shopify-shop")
    payload = shopify_payload(None, title="Poulprix 2024 Ganevat - ÉPUISÉ")
    assert scraper.check_shop(shop, one_page(payload)) == []


def test_a_woocommerce_product_out_of_stock_is_not_alerted():
    shop = shop_by_name("example-woo-shop")
    product = {"name": "Labet Chardonnay", "permalink": "https://x.test/p",
               "prices": {"price": "3900", "currency_minor_unit": 2},
               "is_in_stock": False}
    assert scraper.check_shop(shop, one_page([product])) == []
    product["is_in_stock"] = True
    assert len(scraper.check_shop(shop, one_page([product]))) == 1


def test_the_real_mareehaute_catalogue_reports_only_buyable_bottles():
    shop = shop_by_name("mareehaute")
    data = load_json("mareehaute.json")
    hits = scraper.check_shop(shop, one_page(data))
    assert hits, "the shop should still yield something"
    assert all(h["producer"] != "Overnoy/Houillon" for h in hits), (
        "its Overnoy bottles are Domaine Overnoy, a different estate"
    )
    items = {i["url"]: i for i in scraper.fetch_shopify(shop, one_page(data))}
    assert all(items[h["url"]]["in_stock"] for h in hits)


# --- a zero is not a price ----------------------------------------------------
#
# Found by a live dry run, in the digest it would have emailed:
#
#   DEAL* | Ganevat [ganevat] | Voir mon panier | 750ml | EUR 0 | EUR 99 | ...
#            .../commande
#
# "Voir mon panier" is the cart widget. It carries "0,00 €", which is
# currency-adjacent, so it parsed as a product priced at zero -- and zero is
# below every reference there will ever be, so it scores DEAL for ever.

def test_a_zero_is_not_a_price():
    assert scraper.parse_price("0,00 €") is None
    assert scraper.parse_price("€0.00") is None
    assert scraper.parse_price("45,00 €") == 45.0


def test_a_zero_priced_shopify_variant_is_not_priced():
    """Gift cards and hidden products are listed at 0.00."""
    from canned_shop import FakeCrawler, product, shopify

    shop = {"name": "s", "platform": "shopify", "url": "https://shopify.test",
            "verified": True}
    items = scraper.fetch_shopify(shop, FakeCrawler({
        "https://shopify.test": shopify([product("Carte cadeau", 0)])}))
    assert items[0]["price"] is None


def test_a_zero_priced_woo_product_is_not_priced():
    from canned_shop import FakeCrawler, woo, woo_product

    shop = {"name": "w", "platform": "woocommerce", "url": "https://woo.test",
            "verified": True}
    items = scraper.fetch_woocommerce(shop, FakeCrawler({
        "https://woo.test": woo([woo_product("Bon cadeau", 0)])}))
    assert items[0]["price"] is None


def test_the_cart_widget_that_caused_this_is_not_a_product():
    """Reduced from vinnaturel's grower page: a block with a link and a
    0,00 EUR total is site furniture, not a listing."""
    import autoselect

    html = """
    <html><body><div class="grid">
      <div><a href="/commande">Voir mon panier</a><span>0,00 &euro;</span></div>
      <div><a href="/vin-1">Ganevat Chardonnay</a><span>45,00 &euro;</span></div>
      <div><a href="/vin-2">Ganevat Savagnin</a><span>55,00 &euro;</span></div>
      <div><a href="/vin-3">Ganevat Poulsard</a><span>35,00 &euro;</span></div>
    </div></body></html>
    """
    urls = [i["url"] for i in autoselect.find_products(
        html, "https://x.test/", scraper.PRICE_PATTERN, scraper.parse_price)]
    assert not any("commande" in u for u in urls)
    assert len(urls) == 3


# --- a catalogue split across categories --------------------------------------
#
# winenot.fr and vinnouveau.fr are PrestaShops whose wines live under region
# categories -- /12-alsace, /19-jura, /21-loire -- with no "all wines" page.
# One catalog_path can only ever read one region, which is how winenot ended
# up configured to read its sparkling-wine filter and nothing else.

def region_page(region, count, next_url=None):
    cells = "".join(
        f'<div><a href="/{region}/{i}-wine.html">Ganevat {region} {i}</a>'
        f'<span>{30 + i},00 &euro;</span></div>'
        for i in range(count)
    )
    nxt = f'<a rel="next" href="{next_url}">Suivant</a>' if next_url else ""
    return f'<html><body><div class="grid">{cells}</div>{nxt}</body></html>'


def test_every_configured_catalogue_path_is_walked():
    from canned_shop import FakeCrawler

    shop = {"name": "winenot", "platform": "html", "url": "https://winenot.test",
            "catalog_paths": ["19-jura", "21-loire"],
            "item_selector": "div.product", "title_selector": "h2.product-title",
            "price_selector": "span.price", "verified": True}
    client = FakeCrawler({
        "https://winenot.test/19-jura": region_page("jura", 4),
        "https://winenot.test/21-loire": region_page("loire", 3),
    })

    items = scraper.fetch_html(shop, client)

    urls = [i["url"] for i in items]
    assert len(items) == 7, f"read {len(items)}: {urls}"
    assert any("jura" in u for u in urls) and any("loire" in u for u in urls)


def test_the_same_bottle_in_two_categories_is_read_once():
    from canned_shop import FakeCrawler

    shop = {"name": "s", "platform": "html", "url": "https://s.test",
            "catalog_paths": ["a", "b"], "item_selector": "div.product",
            "title_selector": "h2.product-title", "price_selector": "span.price",
            "verified": True}
    both = region_page("shared", 3)
    client = FakeCrawler({"https://s.test/a": both, "https://s.test/b": both})

    assert len(scraper.fetch_html(shop, client)) == 3


def test_a_single_catalog_path_still_works():
    from canned_shop import FakeCrawler

    shop = {"name": "s", "platform": "html", "url": "https://s.test",
            "catalog_path": "vins", "item_selector": "div.product",
            "title_selector": "h2.product-title", "price_selector": "span.price",
            "verified": True}
    client = FakeCrawler({"https://s.test/vins": region_page("vins", 5)})
    assert len(scraper.fetch_html(shop, client)) == 5


def test_every_category_is_walked_to_its_own_end(monkeypatch):
    """The page budget is per catalogue, not shared across them.

    Sharing it is why winenot spent all twenty pages on its first categories
    and never once read its rose, sparkling, moelleux or mute -- at any budget,
    because the order never changed. Each category states its own size, so each
    is walked to the end of itself."""
    from canned_shop import FakeCrawler

    shop = {"name": "s", "platform": "html", "url": "https://s.test",
            "catalog_paths": ["a", "b", "c", "d"], "item_selector": "div.product",
            "title_selector": "h2.product-title", "price_selector": "span.price",
            "verified": True}
    # Four products each: autoselect needs a repeated structure (MIN_BLOCKS)
    # before it will call a page a listing at all.
    pages = {f"https://s.test/{p}": region_page(p, 4) for p in "abcd"}
    client = FakeCrawler(pages)

    items = scraper.fetch_html(shop, client)

    assert client.request_count == 4, "a category went unread"
    assert len(items) == 16, "not every category's products were collected"


def test_a_runaway_pager_still_stops(monkeypatch):
    """The net is the only thing between us and a pager that offers page N+1
    for ever -- a shop whose "next" link is generated rather than counted."""
    from canned_shop import FakeCrawler

    monkeypatch.setattr(scraper, "MAX_PAGES_PER_SHOP", 5)

    class EndlessPager(FakeCrawler):
        """Fresh products on every page, and a "next" link for ever -- a pager
        whose links are generated rather than counted. Repeating the same
        products instead would stop the walk at page two on URL dedupe, which
        is a different mechanism and not the one under test."""

        def get(self, url, params=None, max_age=None):
            self.request_count += 1
            page = int(url.rsplit("=", 1)[-1]) if "page=" in url else 1
            body = region_page(f"x{page}", 4).replace(
                "</body>", f'<a rel="next" href="/x?page={page + 1}">next</a></body>')
            return scraper.crawler.FetchResult(200, body)

    shop = {"name": "s", "platform": "html", "url": "https://s.test",
            "catalog_path": "x", "item_selector": "div.product",
            "title_selector": "h2.product-title", "price_selector": "span.price",
            "verified": True}
    client = EndlessPager({})
    result = scraper.fetch_html(shop, client)

    assert client.request_count == 5
    assert result.truncated, "a walk cut short by the net must say so"


# --- a grower filed under a different word order ------------------------------

def test_a_grower_index_filing_the_name_backwards_still_matches():
    """leszinzinsduvin files its growers surname-first. A two-word alias is
    matched as a phrase, so "Fahrenkrug Alice" matched nothing and she was
    reported "watched but found nowhere" while the shop had a page for her
    the whole time."""
    assert scraper.match_producers("Fahrenkrug Alice ....") == ["Alice Fahrenkrug"]
    assert scraper.match_producers("Alice Fahrenkrug") == ["Alice Fahrenkrug"]


@pytest.mark.parametrize("card", [
    # The same 395-grower index, read by a crude surname scan, "finds" a
    # watched producer on all of these. Every one is somebody else.
    "Andrey Pierre Travail pur avec des jus de qualite",
    "Boisson Anne fille de Bernard 1 5 ha du domaine",
    "Batardiere Thomas Rablay sur Layon",
    "Henin Romain Fils d une famille de vignerons",
    "Metras Jules Evidemment lui aussi installe en",
    "Leroy Fiona tout est bien dit sur le site",
    "Maisons Brulees Paul et Corinne Gillet on repris",
    "Tixier Thomas .....",
    "Overnoy Crinquand Le domaine OVERNOY CRINQUAND",
    "Fimbel/Houillon .....",
])
def test_a_first_name_in_common_is_not_a_producer(card):
    """The reversed-order alias must not become a licence to match on a
    given name. These are real cards from the same index."""
    assert scraper.match_producers(card) == [], (
        f"{card!r} was attributed to a watched producer"
    )


def test_the_empty_grower_pages_are_named_not_just_counted():
    """"3 listing nothing" cannot be acted on. Which grower came back empty
    is the difference between a page with no wines today and a page this
    adapter cannot read."""
    import io, contextlib
    import autoselect

    index = (FIXTURES / "leszinzinsduvin-domaines-excerpt.html").read_text()

    class Empty:
        def get(self, url, params=None, max_age=None):
            return scraper.crawler.FetchResult(200, "<html><body></body></html>")

    shop = shop_by_name("leszinzinsduvin")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        scraper._fetch_via_producer_index(
            shop, index, "https://www.leszinzinsduvin.com/domaines.php", Empty())
    line = out.getvalue()
    assert "listing nothing" in line
    assert "Ganevat" in line, "the empty grower pages must be named"


# --- a surname trusted at one shop and nowhere else ---------------------------
#
# winenot lists "PACK OVERNOY SAVAGNIN 2018" at EUR 580, in stock, and that
# title is the whole of what the shop says -- no "Pierre", no "Houillon". A
# bare "overnoy" is banned from PRODUCERS because Overnoy-Crinquand and
# Jean-Louis et Guillaume Overnoy share it, so the estate we watch was
# invisible at that shop while its bottle sat on the shelf. SHOP_ALIASES
# admits the surname where a human has judged the range, and nowhere else.

PACK = "PACK OVERNOY SAVAGNIN 2018"


def test_the_scoped_surname_matches_at_its_own_shop():
    assert scraper.matched_aliases(PACK, "winenot") == {"Overnoy/Houillon": "overnoy"}


def test_the_scoped_surname_matches_nowhere_else():
    """The whole point of scoping. A Burgundy shop's "Overnoy" is a guess."""
    for shop in ("pangee", "mareehaute", "cavescarriere", "nosuchshop"):
        assert scraper.matched_aliases(PACK, shop) == {}, shop


def test_no_shop_means_no_scoped_alias():
    """probe.py and discover.py pass no shop, and must not decide a shop is
    readable on the strength of a surname."""
    assert scraper.matched_aliases(PACK) == {}
    assert scraper.match_producers(PACK) == []


def test_the_namesake_still_takes_the_bottle_away_at_that_shop():
    """The guard that makes the trade survivable: admitting the surname is
    only safe while a longer alias can still out-match it."""
    for title in ("Overnoy-Crinquand Savagnin 2020",
                  "Domaine Overnoy-Crinquand Arbois Pupillin",
                  "Jean-Louis Overnoy Ploussard"):
        assert scraper.matched_aliases(title, "winenot") == {}, title


def test_the_real_estate_still_matches_everywhere():
    """Scoping adds a shop's surname; it must take nothing away."""
    for shop in (None, "winenot", "pangee"):
        assert scraper.matched_aliases(
            "Pierre Overnoy Arbois Pupillin 2018", shop) == {
                "Overnoy/Houillon": "pierre overnoy"}


def test_the_row_names_the_alias_that_fired():
    """A scoped match is weaker evidence than a full name, so the digest has
    to say which alias won -- that is how a misattribution is caught."""
    assert scraper.matched_aliases(PACK, "winenot")["Overnoy/Houillon"] == "overnoy"


def test_a_scoped_alias_never_mutates_the_producer_table():
    before = dict(scraper.PRODUCERS["Overnoy/Houillon"] and
                  {"Overnoy/Houillon": list(scraper.PRODUCERS["Overnoy/Houillon"])})
    scraper.matched_aliases(PACK, "winenot")
    assert list(scraper.PRODUCERS["Overnoy/Houillon"]) == before["Overnoy/Houillon"]
    assert "overnoy" not in scraper.PRODUCERS["Overnoy/Houillon"]


def test_every_producer_matches_its_own_name():
    """A producer whose aliases do not match its own name is invisible.

    Asserted as a rule rather than against today's list, because the issue
    form adds producers and `probe.py --apply` changes shops: a test naming
    particular estates turns the next legitimate edit into a CI failure.

    This is the shape that catches a bad entry -- `"Domaine Foo": ["bar"]`
    -- which the near-miss note cannot, since that note only looks at
    producers which matched nothing and one that matches nothing because its
    alias is wrong looks exactly like one nobody stocks.
    """
    missed = {name: scraper.matched_aliases(name)
              for name in scraper.PRODUCERS
              if name not in scraper.matched_aliases(name)}

    assert not missed, f"aliases do not match their own producer name: {missed}"


@pytest.mark.parametrize("text,expected", [
    # Comma groups, dot decimal: the anglophone mirror of "1.250,00".
    ("\u20ac12,600.00", 12600.0),
    ("$12,600.00", 12600.0),
    ("\u00a312,600.00", 12600.0),
    ("\u20ac1,250.00", 1250.0),
    ("12,600.00 \u20ac", 12600.0),
    # ... and every European spelling still reads the same way.
    ("1.250,00 \u20ac", 1250.0),
    ("1\u00a0600,00 \u20ac", 1600.0),
    ("\u20ac1.234.567,89", 1234567.89),
    ("12,50 \u20ac", 12.5),
    ("12.50 \u20ac", 12.5),
    ("2018,50 \u20ac", 2018.5),
])
def test_the_last_separator_is_the_decimal_point(text, expected):
    """Reading the comma as the decimal point unconditionally cost three
    orders of magnitude.

    "1.250,00" and "12,600.00" are mirror images of one another, and the
    parser knew only the first: a comma anywhere meant "this is the decimal
    point", so EUR 12,600.00 was read as **12.60**. That is below every
    reference there will ever be, which makes it a permanent DEAL -- the same
    direction and the same cause as the thousands-separator bug this table
    sits beside, one separator along.

    Whichever of the two comes last is the decimal point. Nothing prices a
    bottle to three decimal places, so a three-digit tail after a lone comma
    is a thousands group and a two-digit tail is a decimal.
    """
    assert scraper.parse_price(text) == expected
