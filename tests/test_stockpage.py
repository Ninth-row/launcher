"""Is the bottle still there? The markup is cut from real product pages."""
import hunt
import stockpage

URL = "https://cave.fr/24754-labet-la-bardette-2018.html"
NAME = "Domaine LABET - La Bardette 2018"
CLAIM = ('<script type="application/ld+json">{"@type": "Product", "name": "%s", "offers": '
         '{"availability": "http://schema.org/%s", "price": "34", "priceCurrency": "EUR"}}</script>')
# closdesmillesimes puts both of these in every page, buyable or not.
POPUP = ('<div class="modal fade" id="modalPanierErr"><div class="modal-content">'
         f'<h2 class="modal-title">Out of stock !</h2><strong>{NAME}</strong></div></div>')
OTHERS = ('<div class="slick-accessoire"><div class="unit"><a href="/29395-pignier.html"><img src="a.jpg"></a>'
          '<h5>Domaine PIGNIER</h5><a class="ajouterpanier" title="Add to cart" href="?action=ajouter">Add</a>'
          '</div><div class="unit"><a href="/3-x.html"><img src="b.jpg"></a><span>Sold out</span></div></div>')
BUTTON = '<button class="btn btn-warning">Add</button>'


def page(middle, state="InStock"):
    return (f'<html><body>{CLAIM % (NAME, state)}<div class="fiche"><div class="desc">'
            f'<h2>{NAME} Côtes du Jura</h2>{middle}</div></div>{OTHERS}{POPUP}</body></html>')


def stock(middle, state="InStock"):
    return hunt.read_product(page(middle, state), URL)["in_stock"]


def test_a_page_that_says_it_is_gone_outranks_its_own_claim_of_stock():
    for words in ("This reference is out of stock.",
                  "Cette référence est en rupture de stock.",
                  "Ce produit n'est plus disponible", "Dit product is uitverkocht",
                  "Dieses Produkt ist derzeit nicht verfügbar", "Dette produkt er udsolgt"):
        assert stock(f'<div class="alert alert-danger">{words}</div>') is False, words


def test_a_pop_up_and_another_wines_badge_say_nothing_about_this_bottle():
    assert stock(BUTTON) is True
    assert stock("") is True


def test_a_live_buy_button_outranks_a_badge_the_theme_hides():
    for button in (BUTTON, '<button name="add">Voeg toe aan winkelwagen</button>',
                   '<input type="submit" value="Ajouter au panier">'):
        assert stock(f'<span class="price__badge-sold-out">Sold out</span>{button}') is True


def test_a_badge_alone_only_takes_a_claim_of_stock_away():
    gone = '<span>Rupture de stock</span><button disabled>Add to cart</button>'
    assert stock(gone) is None
    assert stock(gone, state="") is False


def test_a_buy_button_that_reads_sold_out_buys_nothing():
    assert stock('<button name="add">Sold out</button>', state="") is False


def test_ordinary_words_about_stock_are_not_a_verdict():
    for words in ("Vins 100% en stock", "Prévenez-moi quand le produit sera disponible",
                  "Tous les vins proposés sont en stock", "This wine sold out in a day last year, and is back"):
        assert stock(f"<p>{words}</p>", state="") is None, words


def test_hidden_words_do_not_count():
    for hide in ("hidden", 'style="display: none"', 'class="toast fixed"'):
        assert stock(f"<div {hide}>This product is out of stock</div>") is True


def test_a_page_without_a_heading_is_judged_by_sentences_only():
    assert stockpage.says_sold_out("<body><i>Sold out</i></body>", "", URL) is None
    assert stockpage.says_sold_out("<body><i>This wine is sold out</i></body>", "", URL) == "said"
