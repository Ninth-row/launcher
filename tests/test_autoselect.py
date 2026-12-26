"""Reading a catalogue nobody wrote selectors for.

Each fixture below is a different real-world shape. leszinzinsduvin is
hand-rolled PHP whose product URLs look like
/vin-2669-alsace_Rouge__Pinot_Noir_2018_Pierre_Andrey.html, which is the
case that motivated the module: nine shops serve HTML like this and match
none of the generic div.product guesses in SHOPS.
"""
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

import autoselect
import scraper

PRICE = scraper.PRICE_PATTERN
PARSE = scraper.parse_price
BASE = "https://shop.test/catalogue"


def find(html):
    return autoselect.find_products(html, BASE, PRICE, PARSE)


# --- the shapes real shops serve --------------------------------------------

TABLE_PHP = """
<html><body><table class="liste">
 <tr>
   <td><a href="/vin-2669-alsace_Rouge__Pinot_Noir_2018_Pierre_Andrey.html">
       Pinot Noir Gamay 2018 Pierre Andrey</a></td>
   <td><span>14,50 &euro;</span></td>
 </tr>
 <tr>
   <td><a href="/vin-3120-jura_Blanc__Poulprix_2024_Ganevat.html">
       Poulprix 2024 Ganevat</a></td>
   <td><span>29,00 &euro;</span></td>
 </tr>
 <tr>
   <td><a href="/vin-4001-loire_Blanc__Les_Noels_2019_Richard_Leroy.html">
       Les Noels de Montbenault 2019 Richard Leroy</a></td>
   <td><span>85,00 &euro;</span></td>
 </tr>
</table></body></html>
"""

WOOCOMMERCE = """
<html><body><ul class="products columns-4">
  <li class="product type-product">
    <a href="/produit/poulprix-2024/" class="woocommerce-LoopProduct-link">
      <h2 class="woocommerce-loop-product__title">Poulprix 2024 Ganevat</h2>
      <span class="price"><span class="amount">29,00&nbsp;&euro;</span></span>
    </a>
  </li>
  <li class="product type-product">
    <a href="/produit/vin-jaune-2012/" class="woocommerce-LoopProduct-link">
      <h2 class="woocommerce-loop-product__title">Vin Jaune 2012 Ganevat</h2>
      <span class="price"><span class="amount">118,00&nbsp;&euro;</span></span>
    </a>
  </li>
  <li class="product type-product">
    <a href="/produit/lattard-rouge/" class="woocommerce-LoopProduct-link">
      <h2 class="woocommerce-loop-product__title">Lattard Cotes du Jura Rouge</h2>
      <span class="price"><span class="amount">24,00&nbsp;&euro;</span></span>
    </a>
  </li>
</ul></body></html>
"""

CARD_GRID = """
<html><body>
<nav><a href="/panier">Panier 0,00 &euro;</a></nav>
<div class="grid">
  <article><a href="/products/a" title="Poulprix 2024 Ganevat"><img alt="Poulprix"></a>
    <div class="money">29,00 &euro;</div></article>
  <article><a href="/products/b" title="Les Grands Teppes 2018 Ganevat"><img alt="Teppes"></a>
    <div class="money">105,00 &euro;</div></article>
  <article><a href="/products/c" title="Lattard Chardonnay 2021"><img alt="Lattard"></a>
    <div class="money">24,00 &euro;</div></article>
</div></body></html>
"""


def test_reads_a_hand_rolled_php_table():
    items = find(TABLE_PHP)
    assert len(items) == 3
    assert items[1]["price"] == 29.0
    assert "Poulprix 2024 Ganevat" in items[1]["title"]
    assert items[1]["url"] == "https://shop.test/vin-3120-jura_Blanc__Poulprix_2024_Ganevat.html"


def test_reads_a_woocommerce_loop():
    items = find(WOOCOMMERCE)
    assert [i["price"] for i in items] == [29.0, 118.0, 24.0]
    assert items[0]["title"] == "Poulprix 2024 Ganevat"


def test_reads_a_card_grid_and_ignores_the_cart_link():
    items = find(CARD_GRID)
    assert len(items) == 3
    assert all("/panier" not in i["url"] for i in items)
    assert items[0]["title"] == "Poulprix 2024 Ganevat"


def test_relative_links_become_absolute():
    for item in find(TABLE_PHP):
        assert item["url"].startswith("https://shop.test/")


def test_the_block_text_is_enough_for_producer_matching():
    """The point of all this: the text handed on must still let
    match_producers do its job."""
    hits = [scraper.match_producers(i["text"]) for i in find(TABLE_PHP)]
    assert ["Ganevat"] in hits
    assert ["Richard Leroy"] in hits


# --- what it must refuse to do ----------------------------------------------

def test_a_vintage_is_never_read_as_a_price():
    """The rule from CLAUDE.md, enforced here too: only a currency-adjacent
    number is a price, so a page of vintages yields no products at all."""
    html = """<html><body><ul>
      <li><a href="/a">Chardonnay 2018</a></li>
      <li><a href="/b">Savagnin 2019</a></li>
      <li><a href="/c">Trousseau 2020</a></li>
    </ul></body></html>"""
    assert find(html) == []


def test_a_single_featured_bottle_is_not_a_catalogue():
    html = """<html><body><div class="hero">
      <a href="/products/one">Poulprix 2024</a><span>29,00 &euro;</span>
    </div></body></html>"""
    assert find(html) == []


def test_a_page_with_no_structure_returns_nothing_rather_than_guessing():
    assert find("<html><body><p>Bienvenue</p></body></html>") == []
    assert find("") == []


def test_the_same_product_is_not_returned_twice():
    html = """<html><body><div class="grid">
      <div><a href="/p/a">A</a><span>10,00 &euro;</span></div>
      <div><a href="/p/a">A again</a><span>10,00 &euro;</span></div>
      <div><a href="/p/b">B</a><span>20,00 &euro;</span></div>
      <div><a href="/p/c">C</a><span>30,00 &euro;</span></div>
    </div></body></html>"""
    assert sorted(i["url"] for i in find(html)) == [
        "https://shop.test/p/a", "https://shop.test/p/b", "https://shop.test/p/c",
    ]


# --- pagination -------------------------------------------------------------

def test_follows_rel_next():
    html = '<html><body><a rel="next" href="/catalogue?page=2">2</a></body></html>'
    assert autoselect.find_next_page(html, BASE) == "https://shop.test/catalogue?page=2"


def test_follows_a_next_worded_link_in_french():
    html = '<html><body><a href="/vins.php?p=2">Suivant</a></body></html>'
    assert autoselect.find_next_page(html, BASE) == "https://shop.test/vins.php?p=2"


def test_a_next_link_pointing_at_the_current_page_is_not_followed():
    """Otherwise the fetcher loops until the page budget runs out."""
    html = f'<html><body><a rel="next" href="{BASE}">Next</a></body></html>'
    assert autoselect.find_next_page(html, BASE) is None


def test_the_last_page_linking_itself_with_a_sort_is_not_a_next_page():
    """winenot's real last page, and a wasted request per catalogue per run.

    On https://winenot.fr/s/1/blanc?page=36 the rel="next" is
    ?page=36&order=product.name.asc -- the same page with the sort the site
    was already applying spelled out. As strings the two differ, so the walk
    fetched page 36 a second time before the duplicate URLs stopped it.
    """
    current = "https://winenot.fr/s/1/blanc?page=36"
    html = ('<html><body><a rel="next" '
            'href="/s/1/blanc?page=36&amp;order=product.name.asc">36</a>'
            '</body></html>')
    assert autoselect.find_next_page(html, current) is None


def test_page_one_linking_itself_as_page_one_is_not_a_next_page():
    """An unnumbered catalogue URL is page one, so ?page=1 is where we are."""
    html = ('<html><body><a rel="next" '
            'href="/s/1/blanc?page=1&amp;order=product.name.asc">1</a>'
            '</body></html>')
    assert autoselect.find_next_page(html, "https://winenot.fr/s/1/blanc") is None


def test_a_real_next_page_is_still_followed_when_it_carries_a_sort():
    """The guard is about the page number, not about extra parameters."""
    html = ('<html><body><a rel="next" '
            'href="/s/1/blanc?page=36&amp;order=product.name.asc">36</a>'
            '</body></html>')
    assert autoselect.find_next_page(html, "https://winenot.fr/s/1/blanc?page=35") \
        == "https://winenot.fr/s/1/blanc?page=36&order=product.name.asc"


def test_no_next_link_means_the_last_page():
    assert autoselect.find_next_page("<html><body><p>fin</p></body></html>", BASE) is None


def test_a_javascript_next_link_is_ignored():
    html = '<html><body><a href="javascript:void(0)">Next</a></body></html>'
    assert autoselect.find_next_page(html, BASE) is None


# --- the fetcher around it ---------------------------------------------------

class PagedCrawler:
    """Serves a fixed map of url -> html and counts what was asked for."""

    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    def get(self, url, params=None, max_age=None):
        self.requested.append(url)
        return scraper.crawler.FetchResult(200, self.pages.get(url, ""))


def page(items, next_url=None):
    rows = "".join(
        f'<div><a href="/p/{n}">Ganevat cuvee {n}</a><span>{10 + n},00 &euro;</span></div>'
        for n in items
    )
    nxt = f'<a rel="next" href="{next_url}">Next</a>' if next_url else ""
    return f'<html><body><div class="grid">{rows}</div>{nxt}</body></html>'


SHOP = {
    "name": "zzzshop", "platform": "html", "url": "https://shop.test",
    "item_selector": "div.product", "title_selector": "h2.product-title",
    "price_selector": "span.price", "verified": True,
}


def test_the_fetcher_walks_every_page():
    """Catalogues are paged; reading only page one turns a real hit into a
    silent miss."""
    crawler_client = PagedCrawler({
        "https://shop.test": page([1, 2, 3], "https://shop.test/?p=2"),
        "https://shop.test/?p=2": page([4, 5, 6], "https://shop.test/?p=3"),
        "https://shop.test/?p=3": page([7, 8, 9]),
    })
    items = scraper.fetch_html(SHOP, crawler_client)
    assert len(items) == 9
    assert len(crawler_client.requested) == 3


def test_the_fetcher_starts_at_the_catalogue_path_when_one_is_set():
    shop = dict(SHOP, catalog_path="vins.php")
    crawler_client = PagedCrawler({"https://shop.test/vins.php": page([1, 2, 3])})
    assert len(scraper.fetch_html(shop, crawler_client)) == 3
    assert crawler_client.requested == ["https://shop.test/vins.php"]


def test_a_pager_that_points_at_itself_does_not_loop():
    crawler_client = PagedCrawler(
        {"https://shop.test": page([1, 2, 3], "https://shop.test")})
    scraper.fetch_html(SHOP, crawler_client)
    assert len(crawler_client.requested) == 1


def test_configured_selectors_still_win_when_they_match():
    """Auto-detection is the fallback, not a replacement -- a shop that has
    been given real selectors keeps using them."""
    html = ('<html><body><div class="product">'
            '<h2 class="product-title">Ganevat Poulprix</h2>'
            '<span class="price">29,00 &euro;</span>'
            '<a href="/p/1">link</a></div></body></html>')
    items = scraper.fetch_html(SHOP, PagedCrawler({"https://shop.test": html}))
    assert len(items) == 1
    assert items[0]["title"] == "Ganevat Poulprix"


def test_an_empty_first_page_is_still_an_error():
    import pytest
    with pytest.raises(scraper.EmptyResponseError):
        scraper.fetch_html(SHOP, PagedCrawler({"https://shop.test": "   "}))


# --- producer indexes --------------------------------------------------------

DOMAINES_INDEX = """
<html><body>
 <a href="/index.php">Accueil</a>
 <a href="/panier.php">Panier</a>
 <a href="/domaine-4-31-Languedoc__Roussillon_MAS_COUTELOU.html">Mas Coutelou</a>
 <a href="/domaine-14-58-Rhone_DOMAINE_GRAMENON.html">Gramenon</a>
 <a href="/domaine-9-12-Jura_DOMAINE_GANEVAT.html">Domaine Ganevat</a>
 <a href="/domaine-3-20-Loire_RICHARD_LEROY.html">Richard Leroy</a>
</body></html>
"""


def test_finds_only_the_growers_we_watch():
    found = autoselect.find_producer_links(
        DOMAINES_INDEX, "https://z.test/domaines.php", scraper.match_producers)
    assert [p for p, _ in found] == ["Ganevat", "Richard Leroy"]
    assert found[0][1] == "https://z.test/domaine-9-12-Jura_DOMAINE_GANEVAT.html"


def test_the_cart_link_is_never_a_producer_page():
    found = autoselect.find_producer_links(
        DOMAINES_INDEX, "https://z.test/domaines.php", scraper.match_producers)
    assert all("/panier" not in u for _, u in found)


def test_a_shop_with_no_crawlable_catalogue_falls_back_to_its_producer_index():
    """leszinzinsduvin's /vins.php is a POST search form -- nothing to walk.
    Its grower index is the way in."""
    grower_page = ('<html><body><table>'
                   '<tr><td><a href="/vin-1-a.html">Les Chalasses 2018</a></td><td>55,00 &euro;</td></tr>'
                   '<tr><td><a href="/vin-2-b.html">Poulprix 2024</a></td><td>29,00 &euro;</td></tr>'
                   '<tr><td><a href="/vin-3-c.html">Vin Jaune 2012</a></td><td>118,00 &euro;</td></tr>'
                   '</table></body></html>')
    crawler_client = PagedCrawler({
        "https://shop.test/vins.php": DOMAINES_INDEX,
        "https://shop.test/domaine-9-12-Jura_DOMAINE_GANEVAT.html": grower_page,
        "https://shop.test/domaine-3-20-Loire_RICHARD_LEROY.html": grower_page,
    })
    shop = dict(SHOP, catalog_path="vins.php")
    items = scraper.fetch_html(shop, crawler_client)

    assert len(items) == 6, "both grower pages should be read"
    # The grower's page need not repeat their name on every row, so the
    # producer is carried over from the index entry.
    assert any("Ganevat" in i["text"] for i in items)
    assert any("Richard Leroy" in i["text"] for i in items)
    assert scraper.match_producers(items[0]["text"]) == ["Ganevat"]


def test_the_index_fallback_only_runs_when_the_catalogue_is_empty():
    """It costs a request per grower, so a shop that parses normally must
    never pay for it."""
    crawler_client = PagedCrawler({"https://shop.test": page([1, 2, 3])})
    scraper.fetch_html(SHOP, crawler_client)
    assert crawler_client.requested == ["https://shop.test"]


# --- the real leszinzinsduvin grower index -----------------------------------

import pathlib

REAL_INDEX = (pathlib.Path(__file__).parent / "fixtures"
              / "leszinzinsduvin-domaines-excerpt.html").read_text()


def test_reads_grower_cards_that_have_no_anchor_at_all():
    """395 cards, zero <a> elements: the destination is in data-url and
    script does the navigating. Looking only at href found nothing."""
    found = autoselect.find_producer_links(
        REAL_INDEX, "https://www.leszinzinsduvin.com/domaines.php", scraper.match_producers)
    urls = {u.rsplit("/", 1)[-1] for _, u in found}
    assert "domaine-6-193-Ganevat_Jean_franecois.html" in urls
    assert "domaine-6-407-Ganevat_Anne_et_jean_franecois_SAS.html" in urls


def test_the_shared_surname_goes_to_the_right_estate():
    found = dict((u.rsplit("/", 1)[-1], p) for p, u in autoselect.find_producer_links(
        REAL_INDEX, "https://www.leszinzinsduvin.com/domaines.php", scraper.match_producers))
    assert found["domaine-6-366-Bruyeere_houillon.html"] == "Bruyere Houillon"
    assert found["domaine-6-37-Overnoy_PierreHouillon_Emmanuel.html"] == "Overnoy/Houillon"


def test_a_blurb_name_dropping_another_grower_is_not_that_grower():
    """Thomas Batardiere's card mentions Richard Leroy in its description.
    Matching the whole card reported his page as Richard Leroy's."""
    found = autoselect.find_producer_links(
        REAL_INDEX, "https://www.leszinzinsduvin.com/domaines.php", scraper.match_producers)
    assert not any("Batardieere" in u for _, u in found)


def test_growers_we_do_not_watch_are_left_alone():
    found = autoselect.find_producer_links(
        REAL_INDEX, "https://www.leszinzinsduvin.com/domaines.php", scraper.match_producers)
    assert not any("Abate_Marino" in u for _, u in found)


def test_the_index_route_uses_the_page_already_fetched():
    """Re-fetching the index by URL wasted a request, and under the probe's
    replay crawler it fetched a different page than the one just parsed --
    so the index was never read and the shop could not be verified."""
    grower = ('<html><body><table>'
              '<tr><td><a href="/vin-1-x.html">Les Chalasses 2018</a></td><td>55,00 &euro;</td></tr>'
              '<tr><td><a href="/vin-2-y.html">Poulprix 2024</a></td><td>29,00 &euro;</td></tr>'
              '<tr><td><a href="/vin-3-z.html">Vin Jaune 2012</a></td><td>118,00 &euro;</td></tr>'
              '</table></body></html>')

    class OnceThenGrowers:
        max_requests = 99

        def __init__(self):
            self.n = 0
            self.urls = []

        def get(self, url, params=None, max_age=None):
            self.n += 1
            self.urls.append(url)
            return scraper.crawler.FetchResult(200, REAL_INDEX if self.n == 1 else grower)

    client = OnceThenGrowers()
    shop = dict(SHOP, catalog_path="vins.php")
    items = scraper.fetch_html(shop, client)

    assert items, "the grower index yielded nothing"
    # The index page itself is fetched once, then one request per grower.
    assert client.urls[0] == "https://shop.test/vins.php"
    assert all("domaine-" in u for u in client.urls[1:])
    producers = {p for i in items for p in scraper.match_producers(i["text"])}
    assert "Ganevat" in producers and "Bruyere Houillon" in producers


def test_a_product_grid_built_from_data_url_cards_parses():
    """Regression: link detection learned to read data-url, but the product
    path still indexed ["href"] and raised KeyError on those elements."""
    html = ('<html><body><div class="grid">'
            '<div class="card" data-url="/vin-1-a.html"><h3>Poulprix 2024</h3>'
            '<span>29,00 &euro;</span></div>'
            '<div class="card" data-url="/vin-2-b.html"><h3>Les Chalasses 2018</h3>'
            '<span>55,00 &euro;</span></div>'
            '<div class="card" data-url="/vin-3-c.html"><h3>Vin Jaune 2012</h3>'
            '<span>118,00 &euro;</span></div>'
            '</div></body></html>')
    items = find(html)
    assert len(items) == 3
    assert items[0]["url"] == "https://shop.test/vin-1-a.html"
    assert items[0]["price"] == 29.0


def test_the_real_grower_index_does_not_crash_the_product_parser():
    """The probe hit KeyError: 'href' on exactly this page."""
    items = autoselect.find_products(
        REAL_INDEX, "https://www.leszinzinsduvin.com/domaines.php",
        scraper.PRICE_PATTERN, scraper.parse_price)
    assert isinstance(items, list)   # no prices on an index: [] is correct


# --- a real grower page ------------------------------------------------------

REAL_GROWER = (pathlib.Path(__file__).parent / "fixtures"
               / "leszinzinsduvin-grower-labet.html").read_text()
GROWER_URL = "https://www.leszinzinsduvin.com/domaine-6-200-Labet_alain.html"


def test_a_grower_page_listing_two_bottles_is_read():
    """Labet's page lists exactly two wines. The three-block rule is for
    deciding whether an unknown page is a catalogue; arriving from the
    producer index already answers that, so it must not apply here."""
    items = autoselect.find_products(
        REAL_GROWER, GROWER_URL, scraper.PRICE_PATTERN, scraper.parse_price, min_blocks=1)
    assert len(items) == 2
    assert sorted(i["price"] for i in items) == [110.0, 130.0]


def test_the_catalogue_threshold_still_applies_to_an_unknown_page():
    """Two priced rows on a page nobody vouched for is a featured strip."""
    assert autoselect.find_products(
        REAL_GROWER, GROWER_URL, scraper.PRICE_PATTERN, scraper.parse_price) == []


def test_sold_out_listings_are_marked_not_dropped():
    """Both of Labet's bottles say "Produit épuisé". Dropping them in the
    parser would make a shop whose stock is out today read as broken to the
    probe, so they are marked and skipped later."""
    items = autoselect.find_products(
        REAL_GROWER, GROWER_URL, scraper.PRICE_PATTERN, scraper.parse_price, min_blocks=1)
    assert items and all(i["in_stock"] is False for i in items)


def test_out_of_stock_matches_accented_french():
    assert autoselect.is_out_of_stock("Produit épuisé")
    assert autoselect.is_out_of_stock("RUPTURE DE STOCK")
    assert autoselect.is_out_of_stock("Sold out")
    assert not autoselect.is_out_of_stock("Chercheurs d'or 2009 Labet 110,00 €")


def test_check_shop_does_not_alert_on_a_bottle_nobody_can_buy():
    class Serve:
        max_requests = 99

        def __init__(self):
            self.n = 0

        def get(self, url, params=None, max_age=None):
            self.n += 1
            return scraper.crawler.FetchResult(
                200, REAL_INDEX if self.n == 1 else REAL_GROWER)

    shop = dict(SHOP, catalog_path="vins.php")
    assert scraper.fetch_html(shop, Serve()), "the adapter must still parse them"
    assert scraper.check_shop(shop, Serve()) == []


def test_a_facet_never_crowds_out_the_catalogue_it_slices():
    """lacaveduchateau's real menu, and a shop whose range was never fetched.

    It links ten facets of /vins.html -- ?couleur=Rouge, ?region=Bourgogne,
    ... -- and the bare /vins.html holding the whole range. All eleven share
    a path, so they ranked identically, the ten facets filled
    MAX_CATALOGUE_LINKS in document order, and the catalogue itself was cut
    off the end. The probe seeds its queue from here, so that shop had only
    ever been read as the 17 bottles on its home page.
    """
    html = (pathlib.Path(__file__).parent / "fixtures"
            / "lacaveduchateau.html").read_text(encoding="utf-8", errors="replace")
    found = autoselect.find_catalogue_links(html, "https://www.lacaveduchateau.com")

    assert "https://www.lacaveduchateau.com/vins.html" in found
    assert not [u for u in found if "couleur=" in u or "region=" in u], \
        "a facet of a path we already offer bare is the same page with less in it"


def test_a_shop_whose_only_catalogue_is_a_query_url_keeps_it():
    """Demoted, not dropped: with no bare sibling the facet is what there is."""
    html = ('<html><body><nav>'
            '<a href="/index.php?controller=category&amp;id=vins">Tous les vins</a>'
            '<a href="/contact">Contact</a></nav></body></html>')
    found = autoselect.find_catalogue_links(html, "https://shop.test")
    assert any("controller=category" in u for u in found)


# --- stock, and how we know ---------------------------------------------------

def test_winenot_marks_a_sold_out_bottle_with_a_disabled_buy_button():
    """The reported bug, from the shop's own catalogue page.

    winenot's PrestaShop theme stamps schema.org/InStock into every card and
    leaves product-flags empty even on a bottle nobody can buy: the disabled
    add-to-cart is the only truthful statement on the card. The button rule
    used to require the card *text* to have condemned every card first --
    written for leszinzinsduvin -- and winenot's text says nothing at all, so
    all 1228 of its listings read as buyable, every run.
    """
    html = (pathlib.Path(__file__).parent / "fixtures"
            / "winenot.html").read_text(encoding="utf-8", errors="replace")
    items = find_at(html, "https://winenot.fr")

    sold_out = [i for i in items if not i["in_stock"]]
    assert len(items) == 12
    assert [i["url"] for i in sold_out] == [
        "https://winenot.fr/champagne/3880-blanc-de-noirs.html"]
    # The load-bearing half: that card claims InStock and is sold out anyway.
    assert "schema.org/InStock" in html


def test_schema_org_in_stock_is_never_evidence_of_stock():
    """A claim, not a fact -- winenot makes it on every card it serves."""
    card = ('<div class="card"><a href="/vin-{i}">Ganevat Cuvee {i}</a>'
            '<link itemprop="availability" href="https://schema.org/InStock"/>'
            '<span>29,00 &euro;</span>'
            '<button data-button-action="add-to-cart" {dis}>panier</button></div>')
    html = ("<html><body><div class='grid'>"
            + card.format(i=0, dis="disabled")
            + "".join(card.format(i=i, dis="") for i in (1, 2))
            + "</div></body></html>")
    items = find_at(html, "https://shop.test")
    assert [i["in_stock"] for i in items] == [False, True, True]


def test_a_shop_that_states_nothing_about_stock_says_so():
    """"In stock" from silence is what put a sold-out bottle in a digest."""
    cards = "".join(
        f'<div class="card"><a href="/vin-{i}">Ganevat Cuvee {i}</a>'
        f'<span>29,00 &euro;</span></div>' for i in range(3))
    items = find_at(f"<html><body><div class='grid'>{cards}</div></body></html>",
                    "https://shop.test")
    assert {i["stock_basis"] for i in items} == {"none"}


def test_a_disabled_filter_input_is_not_a_sold_out_bottle():
    """cavepurjus ships `<input type=hidden name=orderby disabled>` in a
    filter form. Reading that as stock would suppress a real bottle."""
    cards = "".join(
        f'<div class="card"><a href="/vin-{i}">Ganevat Cuvee {i}</a>'
        f'<span>29,00 &euro;</span>'
        f'<input type="hidden" name="orderby" {"disabled" if i == 0 else ""}/>'
        f'</div>' for i in range(3))
    items = find_at(f"<html><body><div class='grid'>{cards}</div></body></html>",
                    "https://shop.test")
    assert all(i["in_stock"] for i in items)


def test_out_of_stock_stated_as_a_content_attribute_is_read():
    """PrestaShop 1.7 writes <meta itemprop="availability" content="OutOfStock">
    where 1.6 writes an href. Scanning for the full schema.org URL missed
    every 1.7 shop -- vinnouveau's sold-out cards were caught only by the
    French words beside them, and a restyle would have taken it silently to
    zero sold out."""
    card = ('<div class="card"><a href="/vin-{i}">Ganevat Cuvee {i}</a>'
            '<span>29,00 &euro;</span>{avail}</div>')
    html = ("<html><body><div class='grid'>"
            + card.format(i=0, avail='<meta itemprop="availability" content="OutOfStock"/>')
            + "".join(card.format(i=i, avail="") for i in (1, 2))
            + "</div></body></html>")
    assert [i["in_stock"] for i in find_at(html, "https://shop.test")] == [False, True, True]


def test_in_store_only_is_not_a_bottle_you_can_buy():
    """schema.org's availability vocabulary is wider than the three obvious
    values, and InStoreOnly is the one this reader was missing. A shop's
    counter is not reachable from here, so such a listing read as buyable,
    got alerted once, and was written to seen.json -- which is what silences
    the restock that watching it is for."""
    card = ('<div class="card"><a href="/vin-{i}">Ganevat Cuvee {i}</a>'
            '<span>29,00 &euro;</span>{avail}</div>')
    html = ("<html><body><div class='grid'>"
            + card.format(i=0, avail='<link itemprop="availability" '
                                     'href="https://schema.org/InStoreOnly"/>')
            + "".join(card.format(i=i, avail="") for i in (1, 2))
            + "</div></body></html>")
    assert [i["in_stock"] for i in find_at(html, "https://shop.test")] == [False, True, True]


def test_a_bottle_you_can_still_order_is_not_sold_out():
    """The other half, and the reason this set stays small. A pre-order is
    often the only way to buy a grower allocated in dozens of bottles, and
    PrestaShop's own allow_oosp sells stock the shop does not hold. Filing
    either as sold out suppresses the best find there is, and a suppressed
    find is the failure this project cannot recover from."""
    card = ('<div class="card"><a href="/vin-{i}">Ganevat Cuvee {i}</a>'
            '<span>29,00 &euro;</span>{avail}</div>')
    for value in ("PreOrder", "PreSale", "BackOrder", "OnlineOnly",
                  "LimitedAvailability"):
        html = ("<html><body><div class='grid'>"
                + card.format(i=0, avail='<meta itemprop="availability" '
                                         f'content="{value}"/>')
                + "".join(card.format(i=i, avail="") for i in (1, 2))
                + "</div></body></html>")
        got = [i["in_stock"] for i in find_at(html, "https://shop.test")]
        assert got == [True, True, True], f"{value} was read as sold out"


# --- the price you would actually pay ----------------------------------------

def test_a_discounted_card_records_the_new_price_not_the_old_one():
    """pangee's real cards, 9 of 36 discounted. PrestaShop renders the old
    price first, so the first currency-adjacent number in the card is the one
    crossed out -- and a discount is exactly the news this scraper exists to
    send, so a real DEAL was reported FAIR and never alerted."""
    html = (pathlib.Path(__file__).parent / "fixtures"
            / "pangee.html").read_text(encoding="utf-8", errors="replace")
    items = find_at(html, "https://la-pangee.com")
    lucy = next(i for i in items if "Out of Control" in i["title"])
    assert lucy["price"] == 12.15


def test_the_discount_amount_is_never_taken_as_the_price():
    """"729,90 € -40,00 € 689,90 €" priced at 40 would be a worse lie than
    the one being fixed, which is why this is not "the smallest number"."""
    html = ('<html><body><div class="grid">'
            + "".join('<div class="card"><a href="/pack-%d">Selosse pack</a>'
                      '<span class="regular-price">729,90 &euro;</span>'
                      '<span class="discount-amount">-40,00 &euro;</span>'
                      '<span class="price">689,90 &euro;</span></div>' % i
                      for i in range(3))
            + '</div></body></html>')
    assert {i["price"] for i in find_at(html, "https://shop.test")} == {689.90}


# --- a filter is not a listing -----------------------------------------------

def test_a_price_filter_slider_is_not_a_product():
    """caves-carriere's real rows, and eight false DEALs a run.

    Its landing page parses to nothing, so the shop is read through its
    producer index: each grower page at min_blocks=1. The only group those
    pages yielded was PrestaShop's faceted price slider -- "Prix 22 € 550 €",
    linking /prix -- so every row the shop put in the digest was that widget,
    with a dead link, the grower's name attached by the index reader, and the
    slider's minimum read as the price. EUR 22 against a Ganevat reference is
    a permanent DEAL.
    """
    facet = ('<div id="search_filters"><section class="facet"><p>Prix</p>'
             '<a href="/prix"><span>22 &euro;</span><span>550 &euro;</span></a>'
             '</section></div>')
    items = autoselect.find_products(
        f"<html><body>{facet}</body></html>", "https://www.caves-carriere.fr/",
        scraper.PRICE_PATTERN, scraper.parse_price, min_blocks=1)
    assert items == []


def test_a_price_filter_beside_a_real_grid_is_dropped_and_the_grid_kept():
    facet = ('<div id="search_filters"><section><p>Prix</p>'
             '<a href="/prix"><span>22 &euro;</span><span>550 &euro;</span></a>'
             '</section></div>')
    cards = "".join(
        f'<div class="card"><a href="/vin-{i}">Ganevat Cuvee {i}</a>'
        f'<span>29,00 &euro;</span></div>' for i in range(3))
    items = autoselect.find_products(
        f'<html><body>{facet}<div class="grid">{cards}</div></body></html>',
        "https://www.caves-carriere.fr/", scraper.PRICE_PATTERN,
        scraper.parse_price)
    assert len(items) == 3
    assert all("/prix" not in i["url"] for i in items)


# --- every hit must be nameable ----------------------------------------------

def test_a_region_badge_inside_the_link_is_not_the_wine_name():
    """lacaveduchateau's real markup: the product link's text is the region
    and the img alt is the bottle. Seventeen rows a run were named "Corse",
    "Loire", "Bourgogne" -- in a digest that is not a wine at all."""
    html = ('<html><body><div class="grid">'
            '<div><a href="/li-tara-di-sognu-2024-rouge.html">Corse'
            '<img alt="Clos Canarelli, Tara Di Sognu 2024 Rouge 75cl"/></a>'
            '<span>65,00 &euro;</span></div>'
            '<div><a href="/on-p-tit-max-2024-rouge.html">Beaujolais'
            '<img alt="Guy Breton, P&#39;tit Max 2024 Rouge 75cl"/></a>'
            '<span>35,00 &euro;</span></div>'
            '<div><a href="/e-de-vaccelli-unu-2025-rose.html">Corse'
            '<img alt="Domaine de Vaccelli, Unu 2025 Ros&eacute; 75cl"/></a>'
            '<span>19,00 &euro;</span></div>'
            '</div></body></html>')
    titles = [i["title"] for i in find(html)]
    assert titles[0] == "Clos Canarelli, Tara Di Sognu 2024 Rouge 75cl"
    assert not any(t in ("Corse", "Beaujolais") for t in titles)


def test_a_one_word_name_is_still_used_when_it_is_all_there_is():
    """The rule prefers something longer, it does not require one."""
    html = ('<html><body><div class="grid">'
            + "".join(f'<div><a href="/vin-{i}" title="Poulsard"></a>'
                      f'<span>29,00 &euro;</span></div>' for i in range(3))
            + '</div></body></html>')
    assert all(i["title"] == "Poulsard" for i in find(html))


def test_a_card_with_only_an_image_and_a_price_still_gets_a_name():
    """vinovivo parsed products whose titles were all empty, and an
    untitled hit is unreadable in a digest. The product URL spells the wine
    out even when the markup does not."""
    html = ('<html><body><div class="grid">'
            '<div><a href="/vin-3120-jura_Blanc__Poulprix_2024_Ganevat.html"></a>'
            '<span>29,00 &euro;</span></div>'
            '<div><a href="/vin-4001-jura_Blanc__Les_Chalasses_2018_Ganevat.html"></a>'
            '<span>55,00 &euro;</span></div>'
            '<div><a href="/vin-5002-jura_Rouge__Poulsard_2020_Labet.html"></a>'
            '<span>41,00 &euro;</span></div>'
            '</div></body></html>')
    items = find(html)
    assert len(items) == 3
    assert all(i["title"] for i in items), "every hit needs a name"
    assert "Poulprix" in items[0]["title"]
    # And the name is still enough for producer matching.
    assert scraper.match_producers(items[0]["title"]) == ["Ganevat"]


def test_a_real_title_is_never_replaced_by_the_slug():
    items = find(WOOCOMMERCE)
    assert items[0]["title"] == "Poulprix 2024 Ganevat"


# --- finding the catalogue from the shop's own menu ---------------------------
#
# Four HTML shops sat verified but nearly empty: winenot 3 products,
# vinnouveau 8, pangee 12, against catalogues that are obviously larger. Two
# causes, both here. The probe guessed catalogue paths from a fixed list, which
# cannot know that a shop calls its catalogue /la-cave or /notre-selection --
# but the shop's own navigation says so. And it accepted the first page that
# parsed at all, so a "featured wines" strip on the landing page won.

NAV = """
<html><body>
  <nav>
    <a href="/">Accueil</a>
    <a href="/la-cave">La cave</a>
    <a href="/nos-vins?page=1">Nos vins</a>
    <a href="/panier">Mon panier</a>
    <a href="/mon-compte">Mon compte</a>
    <a href="/blog/2024/vendanges">Le blog</a>
    <a href="/contact">Contact</a>
    <a href="/cgv">CGV</a>
    <a href="https://instagram.com/shop">Instagram</a>
  </nav>
</body></html>
"""


def test_catalogue_links_come_from_the_menu():
    found = autoselect.find_catalogue_links(NAV, "https://shop.test/")
    assert "https://shop.test/la-cave" in found
    assert "https://shop.test/nos-vins?page=1" in found


def test_the_cart_and_the_blog_are_not_catalogues():
    found = autoselect.find_catalogue_links(NAV, "https://shop.test/")
    for path in ("/panier", "/mon-compte", "/blog", "/contact", "/cgv"):
        assert not any(path in url for url in found), path


def test_another_domain_is_never_followed():
    found = autoselect.find_catalogue_links(NAV, "https://shop.test/")
    assert not any("instagram" in url for url in found)


def test_the_landing_page_itself_is_not_offered_again():
    found = autoselect.find_catalogue_links(NAV, "https://shop.test/")
    assert "https://shop.test/" not in found
    assert "https://shop.test" not in found


def test_catalogue_links_are_capped_and_deduped():
    many = "".join(
        f'<a href="/vins-{i}">Nos vins {i}</a>' for i in range(40)
    ) + '<a href="/vins-1">Nos vins 1 again</a>'
    found = autoselect.find_catalogue_links(f"<html><body>{many}</body></html>",
                                            "https://shop.test/")
    assert len(found) == len(set(found))
    assert len(found) <= autoselect.MAX_CATALOGUE_LINKS


def test_dutch_and_english_menus_count_too():
    html = """<html><body>
      <a href="/wijnen">Alle wijnen</a>
      <a href="/collections/all">Shop all wines</a>
      <a href="/winkelwagen">Winkelwagen</a>
    </body></html>"""
    found = autoselect.find_catalogue_links(html, "https://shop.test/")
    assert "https://shop.test/wijnen" in found
    assert "https://shop.test/collections/all" in found
    assert not any("winkelwagen" in u for u in found)


# --- a product page is not a catalogue ----------------------------------------
#
# vinnouveau's real landing page (probe_pages/capture.index.html) offers
# /12-vins-francais -- its top category -- alongside
# /accueil/4437-zulu-vin-de-france-rouge-l-estanyol-2014-magnum.html, a single
# bottle. Both contain "vin", and at 3s a request the bottles crowd out the
# categories.

PRODUCTS_AND_CATEGORIES = """
<html><body>
  <a href="/accueil/4437-zulu-vin-de-france-rouge-magnum.html">Zulu Vin de France</a>
  <a href="/12-vins-francais">Vins Français</a>
  <a href="/sud-ouest-rouge/5507-simon-busser-vin-de-france.html">Simon Busser</a>
  <a href="/18-jura">Jura</a>
</body></html>
"""


def test_a_page_already_read_as_a_product_is_not_a_catalogue_candidate():
    parsed = ["https://shop.test/accueil/4437-zulu-vin-de-france-rouge-magnum.html"]
    found = autoselect.find_catalogue_links(
        PRODUCTS_AND_CATEGORIES, "https://shop.test/", exclude=parsed)
    assert parsed[0] not in found


def test_shallower_paths_come_first():
    """A category lives near the root; a bottle lives under one. (A region
    name like /18-jura is not catalogue vocabulary and is not offered at all
    -- the parent category is what a scraper wants anyway.)"""
    found = autoselect.find_catalogue_links(
        PRODUCTS_AND_CATEGORIES, "https://shop.test/")
    assert found[0] == "https://shop.test/12-vins-francais"
    deep = "https://shop.test/sud-ouest-rouge/5507-simon-busser-vin-de-france.html"
    assert found.index(deep) > 0


def test_the_real_vinnouveau_menu_yields_its_categories_first():
    """Against the page as captured, not a synthetic menu.

    The parent category comes first because the menu lists it first; the
    region categories that follow are its children, so recording them too is
    redundant rather than wrong -- products are deduplicated by URL, and the
    path count is capped."""
    from pathlib import Path
    html = (Path(__file__).parent.parent / "probe_pages"
            / "capture.index.html").read_text(encoding="utf-8", errors="replace")
    found = autoselect.find_catalogue_links(html, "https://vinnouveau.fr")
    assert found[0] == "https://vinnouveau.fr/12-vins-francais"
    assert not any("/accueil/" in u for u in found), "a bottle is not a catalogue"


def test_the_real_pangee_menu_yields_its_wine_categories():
    from pathlib import Path
    html = (Path(__file__).parent.parent / "probe_pages"
            / "capture.fr.html").read_text(encoding="utf-8", errors="replace")
    found = autoselect.find_catalogue_links(html, "https://la-pangee.com/fr")
    assert "https://la-pangee.com/fr/25-vins" in found


# --- ranking: a category beats a filter, a filter beats a promo ----------------
#
# Two probes in a row recorded winenot's s/3/vin-effervescent (sparkling only)
# and pangee's /nouveaux-produits (new arrivals). Both shops' menus offer the
# real thing -- /19-jura and friends, /fr/25-vins -- but they appear later in
# the document than the promos and filters, so a cap of six cut them off.
# French shops number their categories: /12-alsace, /25-vins, /19-jura.

def test_a_numbered_category_outranks_a_promo_page():
    html = """<html><body>
      <a href="/nouveaux-produits">Nouveaux produits</a>
      <a href="/promotions">Promotions</a>
      <a href="/content/9-nos-caves">Nos caves</a>
      <a href="/s/3/vin-effervescent">Vin effervescent</a>
      <a href="/25-vins">Tous les vins</a>
    </body></html>"""
    found = autoselect.find_catalogue_links(html, "https://shop.test/")
    assert found[0] == "https://shop.test/25-vins", found


def test_the_real_winenot_menu_reaches_its_regions():
    """The page as captured lists nine region categories after four promo and
    filter links."""
    from pathlib import Path
    html = (Path(__file__).parent.parent / "tests" / "fixtures"
            / "winenot.html").read_text(encoding="utf-8", errors="replace")
    found = autoselect.find_catalogue_links(html, "https://winenot.fr")
    regions = [u for u in found if any(
        r in u for r in ("alsace", "languedoc", "loire", "bordeaux", "beaujolais"))]
    assert len(regions) >= 4, f"regions missing from {found}"
    assert found[0].split("/")[-1][0].isdigit(), f"a promo page came first: {found}"


def test_the_real_pangee_menu_prefers_its_wine_category():
    from pathlib import Path
    html = (Path(__file__).parent.parent / "probe_pages"
            / "capture.fr.html").read_text(encoding="utf-8", errors="replace")
    found = autoselect.find_catalogue_links(html, "https://la-pangee.com/fr")
    assert found[0] == "https://la-pangee.com/fr/25-vins", found
    # The new-arrivals page it kept choosing is now outranked by the shop's
    # numbered categories -- far enough down that it does not make the cut.
    promo = "https://la-pangee.com/nouveaux-produits"
    assert promo not in found or found.index(promo) > 0


# --- sample both kinds of candidate -------------------------------------------
#
# winenot.fr's region categories parse to zero products -- its 456KB pages
# carry 21 prices and five product links, so the grid is not in the HTML. The
# pages that *do* parse are its filter routes, and one of them,
# /s/35/blanc-rouge-rose-vin-effervescent-vin-moelleux-vin-mute, is every
# colour and type at once: the whole catalogue on one paginated route. With 17
# numbered categories ranked ahead of it and a cap of ten, it was never tried.

def test_both_categories_and_filters_are_sampled():
    """Ranking says which kind is more promising; the cap must not make that
    ranking an exclusion."""
    from pathlib import Path
    html = (Path(__file__).parent.parent / "probe_pages"
            / "capture.winenot-fr.index.html").read_text(encoding="utf-8",
                                                         errors="replace")
    found = autoselect.find_catalogue_links(html, "https://winenot.fr")

    numbered = [u for u in found if autoselect.NUMBERED_CATEGORY.search(u)]
    filters = [u for u in found if "/s/" in u]
    assert numbered, "the shop's categories were dropped"
    assert filters, "the only pages that parse on this shop were never offered"
    assert len(found) <= autoselect.MAX_CATALOGUE_LINKS
    # Preference is preserved: a category still comes before a filter.
    assert found.index(numbered[0]) < found.index(filters[0])


def test_filter_routes_are_reached_even_behind_seventeen_categories():
    """Not a promise about *which* filter -- winenot lists 28 of them and the
    cap is ten. Which is why winenot carries explicit catalog_paths: the probe
    proved its categories hold no products, and a generic sampler cannot be
    expected to guess that /s/35/blanc-rouge-rose-... is everything at once."""
    from pathlib import Path
    html = (Path(__file__).parent.parent / "probe_pages"
            / "capture.winenot-fr.index.html").read_text(encoding="utf-8",
                                                         errors="replace")
    found = autoselect.find_catalogue_links(html, "https://winenot.fr")
    assert sum(1 for u in found if "/s/" in u) >= 2


def test_one_kind_of_candidate_still_fills_the_list():
    """A shop with only categories should still get ten of them, not five."""
    many = "".join(f'<a href="/{i}-jura">Jura {i}</a>' for i in range(20))
    found = autoselect.find_catalogue_links(
        f"<html><body>{many}</body></html>", "https://shop.test/")
    assert len(found) == autoselect.MAX_CATALOGUE_LINKS


# --- a price split across tags, a wordless arrow, a 404 at the end -----------
#
# Three findings from the same shop. vinovivo.be is WooCommerce 3.4.8 with 315
# wines, and every one of them was invisible: the price lives in
# <span class="amount">12.50<span class="currencySymbol">€</span></span>, so no
# element's *own* text is currency-adjacent and _price_nodes returned nothing.
# Its pager is an arrow with no text, and WordPress 404s a paged URL past the
# last page.

SPLIT_PRICE_CARD = """
<ul class="products">
  <li class="product instock">
    <a class="link" href="/product/risveglio-2020">
      <span class="product-title">Ganevat Risveglio 2020</span>
      <span class="price"><span class="woocommerce-Price-amount amount">12.50<span
        class="woocommerce-Price-currencySymbol">&euro;</span></span></span>
    </a>
  </li>
  <li class="product instock">
    <a class="link" href="/product/apus-2020">
      <span class="product-title">Ganevat Apus 2020</span>
      <span class="price"><span class="woocommerce-Price-amount amount">45.00<span
        class="woocommerce-Price-currencySymbol">&euro;</span></span></span>
    </a>
  </li>
  <li class="product outofstock">
    <a class="link" href="/product/tocade-2021">
      <span class="product-title">Ganevat Tocade 2021</span>
      <span class="price"><span class="woocommerce-Price-amount amount">30.00<span
        class="woocommerce-Price-currencySymbol">&euro;</span></span></span>
    </a>
  </li>
</ul>
"""


def parse(html, base=BASE):
    return autoselect.find_products(html, base, scraper.PRICE_PATTERN, scraper.parse_price)


def test_a_price_split_across_a_currency_span_is_still_a_price():
    items = parse(SPLIT_PRICE_CARD)
    assert [i["price"] for i in items] == [12.50, 45.00, 30.00]
    # The title is derived; when the card's anchor wraps the price too, it
    # comes along. What matters is that the wine is named.
    assert "Ganevat Risveglio 2020" in items[0]["title"]


def test_each_split_price_is_its_own_product():
    """The innermost rule must not climb into a container holding several
    prices and report the lot as one bottle."""
    items = parse(f'<div class="grid">{SPLIT_PRICE_CARD}</div>')
    assert len(items) == 3
    assert len({i["url"] for i in items}) == 3


def test_a_shipping_threshold_in_prose_is_not_a_listing():
    """purovino's real page says "In heel Belgie vanaf 190 Euro gratis
    verzending" -- a currency-adjacent number in a paragraph, in a shop whose
    grid is elsewhere."""
    prose = (
        '<html><body><div class="banner"><p>Gratis verzending: in heel Belgie '
        'vanaf 190 Euro bestellen en wij leveren gratis aan huis, vraag ernaar '
        'in de winkel of via mail.</p><a href="/webshop">Webshop</a></div>'
        '</body></html>'
    )
    assert parse(prose) == []


def test_the_markup_can_say_sold_out_when_the_text_does_not():
    """A WooCommerce sold-out card reads identically to an in-stock one except
    for its class list. Believing the text alerts a bottle nobody can buy and
    writes it to seen.json, which is what kills the restock alert."""
    items = parse(SPLIT_PRICE_CARD)
    assert [i["in_stock"] for i in items] == [True, True, False]
    # products_parsed must not move: the probe counts parsed products to
    # decide whether an adapter works.
    assert len(items) == 3


def test_a_hidden_sold_out_badge_does_not_condemn_the_whole_catalogue():
    """Themes ship a hidden badge inside every card. Reading a descendant's
    class would mark an entire shop sold out -- and because sold-out matches
    are never alerted, nothing would ever report it."""
    hidden = SPLIT_PRICE_CARD.replace(
        '<span class="product-title">',
        '<span class="sold-out" style="display:none">Uitverkocht badge</span>'
        '<span class="product-title">')
    # The badge's own text would be a text-level signal, so strip that too:
    hidden = hidden.replace(">Uitverkocht badge<", "><")
    items = parse(hidden)
    assert [i["in_stock"] for i in items] == [True, True, False]


def test_an_arrow_with_no_text_is_still_a_next_page():
    html = ('<html><body><nav class="woocommerce-pagination"><ul>'
            '<li><a class="page-numbers" href="/shop/page/2">2</a></li>'
            '<li><a class="next page-numbers" href="/shop/page/2">'
            '<span class="arrow"></span></a></li></ul></nav></body></html>')
    assert autoselect.find_next_page(html, "https://shop.test/shop") == \
        "https://shop.test/shop/page/2"


def test_a_class_that_merely_starts_with_next_is_not_a_pager():
    html = ('<html><body><a class="nextgen-gallery" href="/gallery">g</a>'
            '<a class="nextcloud" href="/cloud">c</a></body></html>')
    assert autoselect.find_next_page(html, BASE) is None


class FlakyPagedCrawler(PagedCrawler):
    """Serves pages, then raises for anything not in the map."""

    def __init__(self, pages, status=404):
        super().__init__(pages)
        self.status = status

    def get(self, url, params=None, max_age=None):
        self.requested.append(url)
        if url not in self.pages:
            raise scraper.crawler.UpstreamError(f"HTTP {self.status}",
                                                status_code=self.status)
        return scraper.crawler.FetchResult(200, self.pages[url])


def test_a_404_past_the_last_page_keeps_the_pages_already_read():
    """WordPress 404s a paged URL past the end. raise_for_status() sat outside
    the try, so one 404 discarded all three pages already read and the shop --
    which had answered every request -- was reported unreachable."""
    crawler_client = FlakyPagedCrawler({
        "https://shop.test": page([1, 2, 3], "https://shop.test/?p=2"),
        "https://shop.test/?p=2": page([4, 5, 6], "https://shop.test/?p=3"),
    })
    items = scraper.fetch_html(SHOP, crawler_client)
    assert len(items) == 6
    assert items.truncated is False


def test_a_404_on_page_one_is_still_the_shop_failing():
    crawler_client = FlakyPagedCrawler({})
    with pytest.raises(scraper.crawler.UpstreamError):
        scraper.fetch_html(SHOP, crawler_client)


# --- the four shapes that kept real catalogues invisible -----------------------
#
# Each of these was live: a shop reporting "ok" in the coverage table while
# reading a fraction of its range, or none of it.

def test_a_card_with_a_sale_price_is_still_one_product():
    """PrestaShop shows the old price beside the new one. Counting prices to
    decide "one product" stopped the climb below the level holding the link,
    so cavescarriere parsed 10 prices into 0 products and every vinnaturel
    card formed a two-member group -- one short of MIN_BLOCKS."""
    card = ('<article class="card"><a href="/wine-{i}">Wine {i}</a>'
            '<div><span class="old">30,00 €</span>'
            '<span class="now">21,50 €</span></div></article>')
    html = "<div class='grid'>" + "".join(card.format(i=i) for i in range(4)) + "</div>"
    items = find(html)
    assert len(items) == 4, "a struck-through price must not hide the card"
    assert {i["url"].rsplit("/", 1)[-1] for i in items} == {f"wine-{i}" for i in range(4)}


def test_microdata_availability_is_not_a_product_link():
    """<link itemprop="availability" href="https://schema.org/InStock"> is
    vocabulary, not navigation. Read as a product link it made each card look
    like two products, and the climb stopped below the card."""
    card = ('<li class="card"><link itemprop="availability" '
            'href="https://schema.org/InStock"/>'
            '<a href="/wine-{i}">Wine {i}</a>'
            '<div><span>30,00 €</span><span>21,50 €</span></div></li>')
    html = "<ul class='grid'>" + "".join(card.format(i=i) for i in range(4)) + "</ul>"
    assert len(find(html)) == 4
    assert autoselect._link_target(
        _tag('<link href="https://schema.org/InStock"/>')) is None


def _tag(markup):
    from bs4 import BeautifulSoup
    return BeautifulSoup(markup, "html.parser").find(True)


def test_a_price_filter_is_not_a_product():
    """lacaveduchateau offers "Moins de 50€", "51-100€" and "Plus de 100€" as
    links. Each is a short element whose whole text is a currency-adjacent
    number -- a perfect price cell -- so they parsed as three products priced
    50, 100 and 100 and went into the observed reference pool."""
    html = """
    <div class="facets">
      <a href="/champagnes.html?price=22-50"><span>Moins de 50 €</span></a>
      <a href="/champagnes.html?price=51-100"><span>51-100 €</span></a>
      <a href="/champagnes.html?price=101-400"><span>Plus de 100 €</span></a>
    </div>"""
    assert find(html) == [], "a filter label carries no bottle"


def test_cards_wrapped_one_per_column_still_form_a_grid():
    """Magento wraps every card in a column div of its own, so no two cards
    are siblings and each formed a group of one: lacaveduchateau's 25 cards
    read as nothing at all."""
    # The filler divs matter: they push the price far enough from the card
    # that MAX_CLIMB is spent before the climb reaches the shared grid, so
    # the widest block is the card's own wrapper and every card's parent is
    # a different column. That is the real lacaveduchateau shape; a shallower
    # one groups correctly by accident and proves nothing.
    card = ('<div class="col"><div class="slide"><form class="card">'
            '<a href="/wine-{i}">Wine {i}</a>'
            '<div><div><div><div><span>21,50 €</span></div></div></div></div>'
            '</form></div></div>')
    html = "<div class='grid'>" + "".join(card.format(i=i) for i in range(5)) + "</div>"
    items = find(html)
    assert len(items) == 5
    assert len({i["url"] for i in items}) == 5, "each column is a separate wine"


def test_a_gift_catalogue_is_not_the_wine_list():
    """"Catalogue" is what a French shop calls its range and also its
    Christmas hampers. lacaveduchateau links
    La_Cave_du_Chateau_Catalogue_cadeaux_2025.pdf, and reading it would
    report gift sets as wines at gift-set prices."""
    html = ('<a href="/docs/La_Cave_du_Chateau_Catalogue_cadeaux_2025.pdf">'
            'Catalogue cadeaux</a>')
    assert autoselect.find_pdf_link(html, "https://shop.test") is None


def test_a_real_wine_list_pdf_is_still_found():
    """The exclusion must not cost the two shops whose catalogue *is* a
    document."""
    html = '<a href="/files/wijnlijst_winkel_257.pdf">Wijnlijst</a>'
    assert autoselect.find_pdf_link(html, "https://shop.test").endswith(
        "wijnlijst_winkel_257.pdf")


# --- a shop that needs two pages ---------------------------------------------

from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"
LANDING = (FIXTURES / "leszinzinsduvin-landing.html").read_text()
DOMAINES = (FIXTURES / "leszinzinsduvin-domaines-excerpt.html").read_text()
GROWER = (FIXTURES / "leszinzinsduvin-grower-labet.html").read_text()

ZINZIN = {
    "name": "leszinzinsduvin", "platform": "html",
    "url": "https://www.leszinzinsduvin.com",
    "producer_index": "domaines.php",
    "item_selector": "div.product", "title_selector": "h2.product-title",
    "price_selector": "span.price", "verified": True,
}


class TwoPageShop:
    """Landing page, grower index, and a page per grower."""

    def __init__(self):
        self.urls = []

    def get(self, url, params=None, max_age=None):
        self.urls.append(url)
        if url.rstrip("/").endswith("leszinzinsduvin.com"):
            return scraper.crawler.FetchResult(200, LANDING)
        if "domaines.php" in url:
            return scraper.crawler.FetchResult(200, DOMAINES)
        if "/domaine-6-" in url:
            return scraper.crawler.FetchResult(200, GROWER)
        return scraper.crawler.FetchResult(200, "")


def test_the_landing_page_is_read_as_well_as_the_grower_index():
    """Reading either alone loses the other half. The landing page carries
    the newest arrivals -- the only crawlable listing this shop has, since
    /vins.php is a nav shell with no wine link on it -- and /domaines.php is
    how the watched growers are reached. As a fallback the index only ran
    when the catalogue found nothing, so the two were mutually exclusive."""
    client = TwoPageShop()
    items = scraper.fetch_html(ZINZIN, client)
    titles = " ".join(i["title"] for i in items)
    assert "Poulsard" in titles, "the landing page's new arrivals are missing"
    assert any("/domaine-6-" in u for u in client.urls), \
        "the grower index was never followed"
    # The grower pages contribute their bottles, not their own URLs.
    assert "Chercheurs d'or" in titles, "the grower page's bottles are missing"
    assert len(items) > 4, "the index added nothing to the landing page"


def test_the_landing_page_new_arrivals_read_stock_from_the_buy_button():
    """Reversed. This asserted that all four are sold out, which is what the
    parser said and not what the page says.

    Every card in this real capture contains the string "Produit épuisé" --
    the theme ships it in all of them and reveals it with CSS -- but only
    card 7175 carries `-outOfStock` and a disabled button; 7176, 7177 and
    7178 have enabled ones. Reading the text alone reported the whole shop
    sold out on every run, and a sold-out match is never alerted and never
    persisted, so three real bottles a page were suppressed in a way nothing
    could report."""
    items = find_at(LANDING, "https://www.leszinzinsduvin.com")
    assert len(items) == 4
    assert all(i["price"] for i in items)
    assert [i["in_stock"] for i in items] == [False, True, True, True]


def test_a_page_where_everything_is_really_sold_out_stays_sold_out():
    """The buy-button rule needs the markup to distinguish some cards from
    others. A category page genuinely sold out top to bottom says so in the
    text and disables nothing -- calling it available would alert on bottles
    nobody can buy and write them to seen.json, silencing the restock."""
    cards = "".join(
        f'<div class="card"><a href="/vin-{i}">Ganevat Cuvee {i}</a>'
        f'<span>29,00 &euro;</span><span>Produit épuisé</span></div>'
        for i in range(3))
    items = find_at(f'<html><body><div class="grid">{cards}</div></body></html>',
                    "https://shop.test")
    assert len(items) == 3
    assert all(i["in_stock"] is False for i in items)


def test_a_shop_without_a_producer_index_fetches_no_extra_page():
    """The index costs a request per grower, so it must stay opt-in."""
    shop = dict(ZINZIN)
    del shop["producer_index"]
    client = TwoPageShop()
    scraper.fetch_html(shop, client)
    assert not any("domaines.php" in u for u in client.urls)


def find_at(html, base):
    return autoselect.find_products(html, base, PRICE, PARSE)


# --- overlapping categories must not truncate each other ----------------------

def _page(ids, next_url=None):
    cards = "".join(
        f'<div class="card"><a href="/wine-{i}">Wine {i}</a>'
        f'<span>21,50 €</span></div>' for i in ids)
    nxt = f'<a rel="next" href="{next_url}">next</a>' if next_url else ""
    return f'<div class="grid">{cards}</div>{nxt}'


class TwoCategories:
    """Two catalogues that share their first page of wines."""

    def __init__(self):
        self.urls = []

    def get(self, url, params=None, max_age=None):
        self.urls.append(url)
        pages = {
            # First category: wines 1-3, then 4-6.
            "https://shop.test/a": _page([1, 2, 3], "https://shop.test/a?p=2"),
            "https://shop.test/a?p=2": _page([4, 5, 6]),
            # Second category repeats 1-3 on its first page, and its own wines
            # only appear on page two.
            "https://shop.test/b": _page([1, 2, 3], "https://shop.test/b?p=2"),
            "https://shop.test/b?p=2": _page([7, 8, 9]),
        }
        return scraper.crawler.FetchResult(200, pages.get(url, ""))


OVERLAPPING = {
    "name": "overlap-shop", "platform": "html", "url": "https://shop.test",
    "catalog_paths": ["a", "b"],
    "item_selector": "div.nope", "title_selector": "h2.nope",
    "price_selector": "span.nope", "verified": True,
}


def test_a_category_sharing_a_page_with_another_is_still_read_to_the_end():
    """"Nothing new on this page" was asked against the set shared by every
    catalogue, so it answered no wherever two categories overlap -- and then
    broke, abandoning the rest of that catalogue. winenot's six type
    categories overlap by construction: a moelleux white is in `blanc` too."""
    client = TwoCategories()
    items = scraper.fetch_html(OVERLAPPING, client)
    urls = {i["url"].rsplit("/", 1)[-1] for i in items}
    assert "wine-7" in urls and "wine-9" in urls, (
        "the second category stopped on its overlapping first page and its own "
        f"wines were never read; got {sorted(urls)}"
    )
    assert len(urls) == 9, f"expected all nine wines once each, got {sorted(urls)}"


def test_a_pager_that_loops_still_stops():
    """The break exists for a pager that serves the same page for ever. That
    must keep working: the fix narrows it to repeats within one walk."""
    class Looping:
        def get(self, url, params=None, max_age=None):
            # Always the same three wines, always offering a "next".
            return scraper.crawler.FetchResult(
                200, _page([1, 2, 3], "https://shop.test/a?p=99"))

    shop = dict(OVERLAPPING, catalog_paths=["a"])
    items = scraper.fetch_html(shop, Looping())
    assert len(items) == 3, f"a looping pager was followed round, got {len(items)}"


def test_a_card_with_nothing_struck_through_is_not_copied():
    """_payable_text used to duplicate every card's subtree in order to
    delete nothing from it -- the most expensive thing done per listing, on a
    sample where not one card in forty had a struck-through price. The guard
    must not change the answer, so the plain card and the discounted one are
    both pinned here beside the copy being skipped."""
    from bs4 import BeautifulSoup
    plain = BeautifulSoup('<div class="card"><span>12,15 &euro;</span></div>',
                          "html.parser").div
    assert autoselect._payable_text(plain, "fb") == "12,15 €"

    discounted = BeautifulSoup(
        '<div class="card"><del>13,50 &euro;</del><span>12,15 &euro;</span></div>',
        "html.parser").div
    assert autoselect._payable_text(discounted, "fb") == "12,15 €"

    by_class = BeautifulSoup(
        '<div class="card"><span class="old-price">13,50 &euro;</span>'
        '<span>12,15 &euro;</span></div>', "html.parser").div
    assert autoselect._payable_text(by_class, "fb") == "12,15 €"


def test_an_alias_key_is_computed_once_per_alias():
    """The matcher asked for the same 52 answers on every one of 14773
    listings. Memoised per alias string, so patching PRODUCERS needs no
    invalidation -- a new string is simply a new entry."""
    scraper.alias_key("pierre overnoy")
    before = dict(scraper._ALIAS_KEYS)
    for _ in range(50):
        assert scraper.alias_key("pierre overnoy") == before["pierre overnoy"]
    assert dict(scraper._ALIAS_KEYS) == before, "recomputed a key it already had"
    assert scraper.alias_key("brand new name") == scraper.match_key("brand new name")


class FailingPathCrawler(PagedCrawler):
    """Serves the map, and raises for URLs named in `dead` -- a category that
    has been renamed or retired, which is a thing shops do one path at a
    time."""

    def __init__(self, pages, dead=()):
        super().__init__(pages)
        self.dead = set(dead)

    def get(self, url, params=None, max_age=None):
        self.requested.append(url)
        if url in self.dead:
            raise scraper.crawler.UpstreamError("HTTP 404", status_code=404)
        return scraper.crawler.FetchResult(200, self.pages.get(url, ""))


def test_one_dead_category_does_not_black_out_the_whole_shop():
    """A catalog_paths list is a set of categories, and _walk_pages raises
    when page one fails. That is right for a shop with one catalogue and
    wrong for a shop with six: the whole range would go dark because one URL
    moved."""
    shop = dict(SHOP, catalog_paths=["a", "b"])
    client = FailingPathCrawler(
        {"https://shop.test/a": page([1, 2, 3])},
        dead={"https://shop.test/b"})

    items = scraper.fetch_html(shop, client)

    assert len(items) == 3, "a live category was lost with the dead one"
    assert items.truncated, "the shortfall must reach the coverage row"


def test_a_shop_whose_every_catalogue_fails_is_still_a_failed_shop():
    shop = dict(SHOP, catalog_paths=["a", "b"])
    client = FailingPathCrawler({}, dead={"https://shop.test/a",
                                          "https://shop.test/b"})
    with pytest.raises(scraper.crawler.UpstreamError):
        scraper.fetch_html(shop, client)


def test_a_new_arrivals_walk_says_what_it_did_even_when_it_did_nothing(capsys):
    """The first live run of this read winenot's strip, added nothing, and
    printed not one line about it -- so "the path is wrong", "the page is
    unreadable" and "the catalogue really does hold everything" were
    indistinguishable from the log."""
    shop = dict(SHOP, new_arrivals="nouveaux-produits")
    client = PagedCrawler({"https://shop.test": page([1, 2, 3]),
                           "https://shop.test/nouveaux-produits": page([1, 2])})

    scraper.fetch_html(shop, client)

    out = capsys.readouterr().out
    assert "new arrivals" in out
    assert "0 not in the catalogue" in out


def test_a_new_arrivals_walk_that_fails_says_so(capsys):
    shop = dict(SHOP, new_arrivals="nouveaux-produits")
    client = FailingPathCrawler({"https://shop.test": page([1, 2, 3])},
                                dead={"https://shop.test/nouveaux-produits"})

    items = scraper.fetch_html(shop, client)

    assert len(items) == 3, "a failed strip must not lose the catalogue"
    out = capsys.readouterr().out
    assert "could not be read" in out


def test_a_carousel_showing_three_wines_twice_does_not_beat_the_grid():
    """Real markup from winenot.fr/nouveaux-produits.

    Its grid holds four cards, three of them packs that no catalogue of that
    shop lists -- PACK LABET LA REINE among them, in stock at EUR 290 -- and
    the fourth carries no price. Beside it sits a cross-sell carousel that
    renders the same three Cortons twice. Six priced blocks beat three, so
    the carousel won every run and the packs were never read, while the walk
    reported success.
    """
    html = (pathlib.Path(__file__).parent / "fixtures"
            / "winenot-new-arrivals-excerpt.html").read_text()

    items = autoselect.find_products(
        html, "https://winenot.fr/nouveaux-produits",
        scraper.PRICE_PATTERN, scraper.parse_price)

    urls = [i["url"] for i in items]
    assert any("4979-pack-labet-la-reine" in u for u in urls), \
        f"the grid lost to the carousel again: {urls}"
    assert not any("corton" in u for u in urls), \
        "the carousel was read instead of the grid"
    assert items[0]["price"] == 290.0


# --- how big does the catalogue say it is ---------------------------------
#
# oenovinia read 2149 products over 44 pages and printed a bare `44` with no
# total anywhere, so the one cell that says whether a row can be compared
# with the shop's real selection said nothing, and a 51-wine shortfall was
# invisible. Its page states the size outright; nothing was reading it.

OENOVINIA = (pathlib.Path(__file__).parent / "fixtures" / "oenovinia.html")


def test_a_prestashop_heading_counter_states_the_catalogue_size():
    total, per_page, pages = autoselect.catalogue_size(OENOVINIA.read_text())

    assert total == 2200
    # It states a total and nothing about page size, so there is no page
    # count -- and that matters, because the caller uses the page count to
    # bound the walk and a number we invented there cuts a catalogue short.
    assert per_page is None
    assert pages is None


@pytest.mark.parametrize("cart", [
    "Il y a 1 produit dans votre panier.",
    "Il y a 0 produits dans votre panier.",
    "Il y a 12 produits dans votre panier.",
])
def test_the_cart_widget_is_not_the_catalogue_counter(cart):
    """The trap is on the real page, twice, and before the real counter.

    Unanchored, the pattern reads the cart: a 2200-wine catalogue becomes one
    page long, or zero. A cart total is not a catalogue total, the same way a
    cart's "0,00 EUR" is not a price.
    """
    assert autoselect.catalogue_size(
        f"<html><body><p>{cart}</p></body></html>") is None


def test_the_counter_wins_even_though_the_cart_comes_first():
    html = ("<html><body>"
            "<p>Il y a 0 produits dans votre panier.</p>"
            "<p>Il y a 1 produit dans votre panier.</p>"
            '<h1><span class="heading-counter">Il y a 2200 produits.</span></h1>'
            "</body></html>")

    assert autoselect.catalogue_size(html)[0] == 2200


def test_the_counted_idioms_still_read():
    """Regression guard: the total-only reader must not shadow these."""
    presta = "<html><body><p>Affichage 1-24 de 2827 article(s)</p></body></html>"
    assert autoselect.catalogue_size(presta)[:2] == (2827, 24)

    woo = "<html><body><p>1-10 de 315 resultats</p></body></html>"
    assert autoselect.catalogue_size(woo)[:2] == (315, 10)


def test_a_page_stating_nothing_still_states_nothing():
    assert autoselect.catalogue_size(
        "<html><body><p>Nos vins</p></body></html>") is None


# --- A shop whose card text never states stock -------------------------------
#
# leszinzinsduvin ships "Produit epuise" inside *every* card and reveals it
# with CSS. The cross-card guard in _stock_reader handles that on a page where
# some card is demonstrably buyable and some is not, and cannot handle it at
# all on a small page -- which is every grower page, because a grower we watch
# is allocated two or three cuvees. These three cases are the three shapes,
# all of them captured bytes.
LZD_FIXTURES = Path(__file__).parent / "fixtures"


def _lzd_items(name):
    shop = next(s for s in scraper.SHOPS if s["name"] == "leszinzinsduvin")
    html = (LZD_FIXTURES / name).read_text()
    items, _ = scraper._parse_html_page(
        shop, html, "https://www.leszinzinsduvin.com/x.html", min_blocks=1)
    return items


def test_every_card_buyable_is_not_a_sold_out_page():
    """The defect this flag exists for, on the bytes that proved it.

    Both cards on the captured Labet grower page carry an enabled buy button
    and `<option> 1 </option>` in the quantity select -- a Chercheurs d'or at
    EUR 110 and a Cuvee du hasard at EUR 130, on the shelf -- and nothing is
    disabled, so "some and not others" cannot fire and the decoration used to
    condemn the page. Labet is a watched producer, so this was a find being
    suppressed, every run, in silence.
    """
    items = _lzd_items("leszinzinsduvin-grower-labet.html")
    assert len(items) == 2
    assert [i["in_stock"] for i in items] == [True, True]


def test_every_card_marked_gone_stays_gone():
    """The flag must not flip an all-sold-out page to available.

    Alice Fahrenkrug's three 2025s, captured hours after they dropped: each
    card carries `novelties__cart -outOfStock`, an empty quantity select and a
    disabled button. Reading these as buyable would alert on bottles nobody
    can buy and then write them to seen.json, silencing the restock.
    """
    items = _lzd_items("leszinzinsduvin-grower-fahrenkrug.html")
    assert len(items) == 3
    assert [i["in_stock"] for i in items] == [False, False, False]


def test_mixed_page_reads_each_card_from_its_own_markup():
    items = _lzd_items("leszinzinsduvin-landing.html")
    assert len(items) == 4
    assert sum(1 for i in items if i["in_stock"]) == 3
    gone = [i for i in items if not i["in_stock"]]
    assert [i["stock_basis"] for i in gone] == ["markup"]


def test_descendant_sold_out_class_is_only_read_for_such_a_shop():
    """A hidden sold-out badge in every card must not take a shop to zero.

    The deep class read is what lets `-outOfStock`, one level inside the
    card, be seen at all -- and it is exactly the shape that would silence a
    whole catalogue if it were on for every shop. So it is asserted through
    the reader with a shop that does *not* carry the flag, not against the
    helper's own default: the question is what the plumbing passes.
    """
    html = "<div class='grid'>" + "".join(
        f"<div class='card'><a href='/w{n}'>Wine {n}</a>"
        f"<span class='out-of-stock'></span>"
        f"<span class='price'>1{n},00 \u20ac</span></div>" for n in (1, 2, 3)
    ) + "</div>"
    plain = {**next(s for s in scraper.SHOPS if s["name"] == "leszinzinsduvin")}
    plain.pop("stock_from_markup")
    items, _ = scraper._parse_html_page(plain, html, "https://x.test/")
    assert len(items) == 3
    assert [i["in_stock"] for i in items] == [True, True, True]

    flagged = {**plain, "stock_from_markup": True}
    items, _ = scraper._parse_html_page(flagged, html, "https://x.test/")
    assert [i["in_stock"] for i in items] == [False, False, False]


# Synthetic markup, and labelled as such. No committed capture puts a
# non-payable figure inside a card -- measured: across all ten fixtures that
# parse, reading the price from the price node and reading it from the whole
# card agree on every single card. These shapes are therefore a guard against
# markup not yet captured rather than a repair of markup that was, which is
# also why the reader falls back to the whole card: it can only narrow where a
# price is read from, never remove a reading that used to work.
_CARD = """
<div class="grid">
  %s
</div>
"""
_ITEM = """
  <div class="product">
    %s
    <a href="/p/%s">%s</a>
    <span class="price">%s</span>
  </div>
"""


def _grid(extra, n=3):
    items = "".join(_ITEM % (extra, i, f"Cuvee Number {i}", "80,00 &euro;")
                    for i in range(n))
    return _CARD % items


def test_a_title_ending_in_a_digit_is_not_a_thousands_separator():
    """"PACK LABET 1" priced 151,00 EUR is 151, not 1151.

    The card is found *by* its price node and the node used to be discarded,
    so the price was re-read from the card's concatenated text and every
    number in the card competed for the title. A title's trailing digit and a
    three-figure price form a perfectly well-shaped thousands group, and no
    regex can separate that from a real "1 250,00 EUR" -- test_scraper.py pins
    the second spelling and the two are character-for-character the same
    shape. Only the markup tells them apart, and the markup was in hand.
    """
    items = "".join(_ITEM % ("", i, f"PACK LABET {i}", "151,00 &euro;")
                    for i in range(1, 4))
    found = autoselect.find_products(_CARD % items, "http://shop.test/",
                                     scraper.PRICE_PATTERN, scraper.parse_price)
    assert found, "the grid should still parse"
    assert {i["price"] for i in found} == {151.0}, (
        f"the title's digit was read into the price: "
        f"{sorted({i['price'] for i in found})}")


def test_a_per_unit_rate_is_not_the_price_of_the_bottle():
    """EU law requires a unit price beside the retail price.

    "16,67 EUR / Litre" is currency-adjacent, frequently rendered before the
    figure a buyer pays, and its wording is fixed by regulation rather than by
    a theme author -- which is why it is excluded by its text. Guessing at
    class names for it is not an option: a marker of "shipping" matched
    PrestaShop's own `product-price-and-shipping`, the element that holds the
    price, and took four verified shops to zero.
    """
    found = autoselect.find_products(
        _grid('<span class="pu">16,67 &euro; / Litre</span>'),
        "http://shop.test/", scraper.PRICE_PATTERN, scraper.parse_price)
    assert found, "the grid should still parse"
    assert {i["price"] for i in found} == {80.0}, (
        f"the per-litre rate was priced as the bottle: "
        f"{sorted({i['price'] for i in found})}")


def test_no_marker_may_match_the_element_that_holds_the_price():
    """PrestaShop calls it `product-price-and-shipping`.

    Any marker in STRUCK_THROUGH is matched as a substring against every
    class in the card, so a marker that appears inside a price container
    decomposes the price. That is not hypothetical: adding "shipping" took
    cavepurjus, cavescarriere, mesbourgognes and oenovinia to zero products.
    """
    containers = ("product-price-and-shipping", "price", "product-price",
                  "current-price", "price-container", "ajax_block_price")
    for container in containers:
        clashing = [m for m in autoselect.STRUCK_THROUGH if m in container]
        assert not clashing, (
            f"{clashing} appear inside {container!r}, the element a theme puts "
            f"the payable price in -- these would delete the price, not the "
            f"figure beside it")
