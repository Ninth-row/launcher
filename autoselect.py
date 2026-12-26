#!/usr/bin/env python3
"""Find the product listings on a page nobody has written selectors for.

Nine of the shops serve ordinary HTML and match none of the generic
`div.product` / `h2.product-title` guesses in SHOPS, because their markup
is their own: leszinzinsduvin is hand-rolled PHP serving
`/vin-2669-alsace_Rouge_..._Pierre_Andrey.html`, and nothing about that
resembles WooCommerce. Writing nine bespoke selector sets is nine things
to maintain, and each one breaks silently the next time a shop restyles.

So the structure is derived instead of declared, from the one thing every
shop listing has in common: a repeated block containing a price and a link
to the product. Concretely --

  1. find every element whose own text carries a currency-adjacent price
     (the same rule as scraper.PRICE_PATTERN -- a bare 4-digit number is a
     vintage, not a price),
  2. climb from each until the ancestor also holds a product link, and stop
     before it swallows a second price, which would mean the whole grid,
  3. group those blocks by their shared parent: items in a listing are
     siblings,
  4. the parent holding the most of them is the catalogue.

This gives a shop adapter for free when it works, and nothing at all when
it doesn't -- `find_products` returns an empty list rather than guessing,
which the caller reports as a shop needing real selectors.
"""
import copy
import re
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup
import textnorm

# Fewer repeats than this is a "featured wine" box or a related-items
# strip, not a catalogue.
MIN_BLOCKS = 3
# How far to climb from a price before giving up on finding a link.
MAX_CLIMB = 6
# How far the *grouping* may climb to find the level where cards are
# siblings. Separate from MAX_CLIMB, which widens a single block.
GROUP_CLIMB = 4

# schema.org is vocabulary, not navigation: PrestaShop marks every card's
# stock with <link itemprop="availability" href="https://schema.org/InStock">,
# and reading that as a product link made each card look like two products.
# The climb then stopped below the card, so vinnaturel's twelve products
# formed six two-member groups -- one short of MIN_BLOCKS -- and the whole
# grid was invisible. Microdata identifies a thing; it does not link to one.
NON_PRODUCT_HREF = re.compile(
    r"^(#|javascript:|mailto:|tel:|https?://schema\.org/)", re.I)
# Faceted navigation is not merchandise. lacaveduchateau's champagne page
# offers "Moins de 50 EUR", "51-100 EUR" and "Plus de 100 EUR" as links, and
# each one is a short element whose whole text is a currency-adjacent number
# -- a perfect price cell. They parsed as three products priced 50, 100 and
# 100, which is worse than reading nothing: a filter label carries no bottle,
# but its number still went into observations.json and moved the reference
# pool that every DEAL and HIGH verdict is scored against.
NON_PRODUCT_QUERY = re.compile(r"[?&](price|filter|order|sort)[=\[]", re.I)
# Links every shop has that are never a product.
NON_PRODUCT_PATH = re.compile(
    r"/(cart|panier|basket|checkout|account|compte|login|connexion|register|"
    r"search|recherche|contact|cgv|mentions|privacy|blog|news|actualites)\b", re.I
)


def _own_text(element):
    """Text belonging to this element rather than its descendants, so a
    <body> is not reported as 'containing a price'."""
    return " ".join(t for t in element.find_all(string=True, recursive=False)).strip()


# A price cell is short. 80 characters is roomy for "Prix habituel 21,50 €
# Prix soldé" and far too tight for a paragraph that merely mentions a
# number -- purovino's "In heel België vanaf 190 Euro" free-shipping line is
# exactly the prose this keeps out of the grid.
MAX_PRICE_CELL_CHARS = 80


def _price_nodes(soup, price_pattern):
    """Elements holding one price and nothing else.

    `_own_text` alone -- direct-child strings only -- misses every theme that
    wraps the currency marker in its own tag:

        <span class="amount">12.50<span class="currencySymbol">€</span></span>

    The digits and the marker then live in different elements, so no element's
    own text is currency-adjacent and the entire grid is invisible. That is
    WooCommerce's default markup and it is why vinovivo read as a shop with
    315 products and no prices.

    So: the innermost element whose *full* text carries a price. Innermost,
    because every ancestor up to <body> also contains that text and the widest
    of them would drag the whole page in as one product -- finding the right
    ancestor is _block_for's job, and it needs to start from the cell.
    """
    nodes = []
    for el in soup.find_all(True):
        text = el.get_text(" ", strip=True)
        if not price_pattern.search(text):
            continue
        # An element with a link inside it is a card, not a price cell.
        # Without this the "innermost" element can still be the whole tile,
        # and a producer named in a sidebar attaches to the wrong bottle.
        if el.find("a") is not None:
            continue
        if len(text) > MAX_PRICE_CELL_CHARS:
            continue
        if any(price_pattern.search(child.get_text(" ", strip=True) or "")
               for child in el.find_all(True)):
            continue
        nodes.append(el)
    return nodes


# Card layouts often carry the destination in an attribute and let script
# do the navigating -- leszinzinsduvin's grower list is 395
# `<div class="domaines__card" data-url="domaine-6-193-Ganevat...html">`
# and not one <a> among them. Reading only href finds nothing there.
LINK_ATTRS = ("href", "data-url", "data-href", "data-link")


def _link_target(element):
    for attr in LINK_ATTRS:
        value = (element.get(attr) or "").strip()
        if (value and not NON_PRODUCT_HREF.match(value)
                and not NON_PRODUCT_PATH.search(value)
                and not NON_PRODUCT_QUERY.search(value)):
            return value
    return None


def _linked_elements(root):
    for element in root.find_all(True):
        target = _link_target(element)
        if target:
            yield element, target



def _distinct_products(blocks):
    """How many different wines a group of priced blocks actually holds.

    A carousel that renders the same three bottles twice is three bottles,
    not six, and counting the blocks let such a strip outscore a real grid.
    """
    targets = set()
    for block in blocks:
        anchor = _product_link(block)
        target = _link_target(anchor) if anchor is not None else None
        if target:
            targets.add(target)
    return len(targets)


def _product_links_under(element):
    """How many distinct product pages this subtree points at.

    Used only to break a tie between two equally priced groups, so it asks
    the loose question on purpose: any link out of the element, deduplicated
    by target. A grid of cards points at one page per card; a cross-sell
    strip of the same size points at no more, and usually fewer once its
    priceless neighbours are counted in.

    Through _linked_elements rather than its own walk: that generator plus
    _link_target's filter set is this module's single definition of "a link
    out of here", and a private copy beside it is the shape that drifts.
    """
    return len({target for _, target in _linked_elements(element)})


def _product_link(element):
    # The element may *be* the link rather than contain one: a data-url
    # card carries the destination on itself, and looking only at
    # descendants made the whole card invisible to block detection.
    if _link_target(element):
        return element
    for candidate, _ in _linked_elements(element):
        return candidate
    return None


def _describes_one_product(element):
    """True while this element still covers at most one product.

    Counted in distinct product links, not in prices. A card that shows a
    struck-through price beside the current one holds *two* prices and one
    product, and counting prices stopped the climb below the level where the
    link lives -- so the card never became a block and the whole grid was
    invisible. Every PrestaShop shop in the list is built that way:
    cavescarriere parsed 10 prices into 0 products, and vinnaturel's cards
    each formed their own two-member group, one short of MIN_BLOCKS.

    Stops counting at two, so this stays cheap on a 500KB catalogue.
    """
    seen = set()
    for _, target in _linked_elements(element):
        seen.add(target)
        if len(seen) > 1:
            return False
    return True


def _block_for(node, price_pattern):
    """The widest ancestor that still describes exactly one product.

    Climbing only as far as the first ancestor holding a link is not
    enough. A table-based catalogue puts the link and the price in the same
    <td>, so that rule stops at the cell and every product's "parent" is
    its own <tr> -- each group has one member and the grid is never found.
    Climbing on while the ancestor still covers one product stops at the
    <tr> instead, and all the rows then share the <table> as their parent.
    """
    current, widest = node, None
    for _ in range(MAX_CLIMB):
        if current.parent is None:
            break
        current = current.parent
        # Both must be true to stop. Prices alone was wrong -- a card showing
        # a struck-through price beside the current one holds two prices and
        # one product, and stopping there left the climb below the level where
        # the link lives. Links alone was wrong too: a card legitimately links
        # the product, its image and its grower, and requiring one distinct
        # target took cavepurjus from 48 products to none. A grid has both.
        if (len(price_pattern.findall(current.get_text(" ", strip=True))) > 1
                and not _describes_one_product(current)):
            break
        if _product_link(current) is not None:
            widest = current
    return widest


# The price you would pay, not the one crossed out beside it. PrestaShop
# renders a discounted card as "Prix de base 13,50 € -10% Prix 12,15 €" --
# old price first -- so taking the first currency-adjacent number in the card
# recorded 13,50. Measured on the committed fixtures: 9 of pangee's 36 cards
# and every card on both shops' /promotions pages, always over-stated.
#
# The cost is doubled by what a discount *is*: it is precisely the news this
# scraper exists to send, so a real DEAL was reported FAIR and never alerted,
# while the inflated figure went into observations.json as the reference
# other shops are judged against.
STRUCK_THROUGH = ("regular-price", "regular_price", "old-price", "old_price",
                  "base-price", "price-base", "prix-base", "was-price",
                  "compare-at", "compare_at", "barre", "habituel",
                  "discount-percentage", "discount-amount", "product-discount")

# Nothing resembling "shipping" may be added to the list above, and the reason
# is worth keeping: PrestaShop names the element that *holds the price*
# `product-price-and-shipping`. A marker of "shipping" therefore matched the
# price container itself on cavepurjus, cavescarriere, mesbourgognes and
# oenovinia, decomposing the price and taking four verified shops to zero
# products. Every marker here must be matched against the committed fixtures
# before it is added: a class name nobody has captured is a guess, and a guess
# in this tuple deletes prices rather than preserving them.
#
# A per-unit rate is excluded by its *text* instead, which needs no class name
# at all. EU law requires a unit price beside the retail price, so
# "16,67 EUR / Litre" sits in a great many cards -- and it is the one
# non-payable figure whose wording is fixed by regulation rather than by a
# theme author, which is exactly why text is the reliable signal here and
# guessing at classes is not.
PER_UNIT_RE = re.compile(
    r"(?:€|eur|\$|£)\s*[\d .,\u00a0\u202f]+\s*(?:/|par|per)\s*"
    r"(?:l\b|litre|liter|cl\b|ml\b|kg\b|bouteille|bottle)", re.I)


# How far a price node may be from its card. A price cell sits a tag or two
# inside the element that holds it; past that the climb is leaving the card
# rather than reading it.
PAYABLE_CLIMB = 6


def _is_payable_node(node, block):
    """Is this price node the figure a buyer would pay?

    Walks from the node up to its card, rejecting anything struck through or
    carrying a marker above. The node itself is checked too: a theme puts the
    class on the element holding the number as often as on a wrapper.
    """
    # Bounded, and reading `attrs` rather than calling `.get`: the chain does
    # not always contain `block` -- `_block_for` picks the widest ancestor
    # still describing one product, and a node can sit outside it -- so an
    # unbounded climb walked on to the BeautifulSoup document object, whose
    # `attrs` is None, and six shops' fixtures died with an AttributeError
    # inside bs4 rather than a parse failure anyone could read.
    current = node
    for _ in range(PAYABLE_CLIMB):
        if current is None:
            break
        if getattr(current, "name", None) in ("del", "s", "strike"):
            return False
        classes = (getattr(current, "attrs", None) or {}).get("class") or []
        classes = [classes] if isinstance(classes, str) else classes
        if any(m in " ".join(classes).lower() for m in STRUCK_THROUGH):
            return False
        if current is block:
            break
        current = current.parent
    return True


def _price_from_nodes(block, nodes, parse_price):
    """The card's price, read from the price cell rather than the whole card.

    `find_products` finds a card *by* its price node and then used to throw
    that node away, re-parsing from the card's concatenated text -- so every
    number anywhere in the card competed for the title of "price", and the
    first one won. A card titled "PACK LABET 1" priced 151,00 EUR therefore
    read **1151.00**: the title's trailing digit and the price formed a
    perfectly well-shaped thousands group, and no regex can tell that from a
    genuine "1 250,00 EUR" -- the committed fixture at test_scraper.py pins the
    second spelling, and the two are identical text. Only the markup separates
    them, and the markup was already in hand.

    Returns None when no node yields a price, so the caller keeps its
    whole-card fallback: this narrows where a price is read from, and never
    removes a reading that used to work.
    """
    for node in nodes:
        if not _is_payable_node(node, block):
            continue
        node_text = node.get_text(" ", strip=True)
        if PER_UNIT_RE.search(node_text):
            continue
        price = parse_price(node_text)
        if price is not None:
            return price
    return None


def _payable_text(block, fallback):
    """`block`'s text with any struck-through or "base" price removed.

    Falls back to the whole text when that leaves nothing priced: a theme
    that calls its *current* price something like `price--base` must not lose
    its price entirely. Never "the smallest number in the card" -- a card
    reading "729,90 € -40,00 € 689,90 €" would then be priced at the
    discount, which is a worse lie than the one being fixed.
    """
    # Copying the subtree is by far the most expensive thing done per listing
    # -- 0.6ms against the 0.09ms the whole producer match costs -- and on a
    # measured sample not one card in forty had anything to strip, because a
    # discounted card is the exception. So look before copying: the answer is
    # identical, and a cold pass stops spending about ten seconds duplicating
    # markup in order to delete nothing from it.
    struck = [el for el in block.find_all(["del", "s", "strike"])]
    if not struck:
        for el in block.find_all(attrs={"class": True}):
            classes = el.get("class") or []
            classes = [classes] if isinstance(classes, str) else classes
            if any(m in " ".join(classes).lower() for m in STRUCK_THROUGH):
                struck.append(el)
                break
    if not struck:
        return block.get_text(" ", strip=True) or fallback

    trimmed = copy.copy(block)
    for el in trimmed.find_all(["del", "s", "strike"]):
        if el.attrs is not None:
            el.decompose()
    # `find_all` materialises the list before any of it is removed, and
    # `decompose` destroys a whole subtree -- so once one marked element
    # contains another, the inner one is already dead when its turn comes and
    # `el.get(...)` raises inside bs4. That reads as an AttributeError from a
    # library rather than a parse failure anyone can act on, and it took six
    # shops' fixtures to zero the first time a marker matched a *wrapper*.
    # A destroyed element has `attrs` of None, which is the one reliable way to
    # recognise it.
    for el in trimmed.find_all(attrs={"class": True}):
        if el.attrs is None:
            continue
        classes = el.get("class") or []
        classes = [classes] if isinstance(classes, str) else classes
        joined = " ".join(classes).lower()
        if any(marker in joined for marker in STRUCK_THROUGH):
            el.decompose()
    return trimmed.get_text(" ", strip=True) or fallback


def _title_from_url(url):
    """The product slug as a last-resort name.

    A shop whose cards carry only an image and a price leaves nothing to
    read, but its product URL almost always spells the wine out --
    /vin-3120-jura_Blanc__Poulprix_2024_Ganevat.html. An untitled hit is
    useless in a digest, so this beats returning nothing.
    """
    slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    slug = re.sub(r"\.(?:html?|php|aspx)$", "", slug, flags=re.I)
    slug = re.sub(r"[-_+]+", " ", slug)
    return re.sub(r"\s{2,}", " ", slug).strip()


def _title_for(block, anchor):
    """The wine's name, preferring a candidate that reads like one.

    Order alone is not enough. lacaveduchateau puts a region badge inside
    the product link -- the anchor's text is "Corse", "Loire", "Bourgogne" --
    while the img alt spells the bottle out as "Clos Canarelli, Tara Di Sognu
    2024 Rouge 75cl". Seventeen rows a run were named after a region, which
    in a digest is not a wine at all.

    So a one-word candidate is taken only when nothing longer is offered: a
    bottle is at least a grower and a cuvee, a badge is one word.
    """
    candidates = [
        anchor.get("title"),
        anchor.get("aria-label"),
        block.find(["h1", "h2", "h3", "h4"]).get_text(" ", strip=True)
        if block.find(["h1", "h2", "h3", "h4"]) else None,
        anchor.get_text(" ", strip=True),
        (block.find("img") or {}).get("alt") if block.find("img") else None,
    ]
    candidates = [re.sub(r"\s{2,}", " ", c.strip())
                  for c in candidates if c and c.strip()]
    for candidate in candidates:
        if len(candidate.split()) > 1:
            return candidate
    return candidates[0] if candidates else ""


# A grower's page legitimately lists one or two bottles -- Labet's has two,
# Ganevat's currently none. Requiring three there returned nothing for a
# page that parses perfectly well; the three-block rule is for deciding
# whether an *unknown* page is a catalogue, and on a page reached through
# the producer index that question is already answered.
# A price *filter* is priced and linked and is not a bottle. caves-carriere
# renders PrestaShop's faceted slider as "Prix 22 € 550 €" linking /prix, and
# on a grower page read at min_blocks=1 that widget was the only group, so
# every row the shop contributed to the digest was the slider: a dead link,
# the grower's name attached by the producer-index reader, and the slider's
# minimum read as the price -- EUR 22 against a Ganevat reference is a
# permanent DEAL. Recognised by what is left once the prices are removed,
# because the label is all the widget has: a real card names a wine.
FILTER_LABELS = frozenset((
    "prix", "price", "prijs", "preis", "prezzo", "precio",
    "tarif", "budget", "filtrer", "filter", "filters", "filtres",
))


def _is_price_filter(block, price_pattern):
    text = block.get_text(" ", strip=True)
    rest = price_pattern.sub(" ", text)
    words = [w for w in textnorm.strip_accents(rest).split() if w.isalpha()]
    # Prices and nothing else is *not* enough to condemn a block: a card can
    # be an image and a price with the wine named only in its href, which is
    # how vinovivo's grid read, and tests/test_autoselect.py keeps that
    # markup. The label is the evidence, so require one.
    return bool(words) and all(word in FILTER_LABELS for word in words)


def find_products(html, base_url, price_pattern, parse_price, min_blocks=None,
                  stock_from_markup=False):
    """Return [{text, title, price, url, variant_title}], or [] if the page
    has no repeated priced structure to read."""
    min_blocks = MIN_BLOCKS if min_blocks is None else min_blocks
    soup = BeautifulSoup(html, "html.parser")

    blocks = []
    # The price node each card was found by, kept rather than discarded: it is
    # the only thing that distinguishes a title's trailing digit from a
    # thousands separator. A card can own several (a discounted one owns its
    # base price too), so they are collected in document order and filtered for
    # payability when the price is read.
    nodes_for_block = {}
    for node in _price_nodes(soup, price_pattern):
        block = _block_for(node, price_pattern)
        if block is not None and not _is_price_filter(block, price_pattern):
            # Appended once per price node, duplicates included: the grouping
            # below weighs a parent by how many priced blocks it holds, and
            # collapsing a card's several price nodes into one entry changes
            # which group wins. Six shops' fixtures parse to zero if this
            # deduplicates, so the mapping is kept beside the list, not in it.
            blocks.append(block)
            nodes_for_block.setdefault(id(block), []).append(node)

    # Siblings in a listing share a parent; the busiest parent is the grid.
    # Some themes wrap every card in a column or carousel-slide div of its
    # own, and then no two cards are siblings at all: lacaveduchateau's 25
    # Magento cards each produced a group of one, so the grid was never
    # found. Climb the grouping level -- not the block -- until the cards
    # meet, and stop the moment a level is busy enough. Only ever reached
    # when the level below returned too little, so it can add a grid where
    # there was none but cannot replace one that was already found.
    best, best_distinct = [], 0
    for level in range(GROUP_CLIMB):
        by_parent = {}
        for block in blocks:
            ancestor = block
            for _ in range(level + 1):
                ancestor = ancestor.parent if ancestor is not None else None
            if ancestor is None:
                continue
            by_parent.setdefault(id(ancestor), (ancestor, []))[1].append(block)
        if not by_parent:
            break
        # A group is worth what it holds in *distinct* wines, and ties are
        # broken by how many products the parent describes, priced or not.
        # Counting priced blocks alone read winenot's /nouveaux-produits
        # wrong in both halves: its real grid is
        # `#js-product-list > .products.row` -- four cards, three of them the
        # packs that no catalogue of that shop lists -- and beside it sits a
        # cross-sell carousel that renders the same three Cortons twice. Six
        # priced blocks beat three, so the carousel won every run, the three
        # packs were never read, and the walk reported success; PACK LABET LA
        # REINE and PACK OVERNOY SAVAGNIN were in stock throughout. Six blocks
        # for three wines is three wines, which makes that 3 against 3, and
        # then the parent decides: the carousel points at 3 pages, the grid at
        # 4, because its priceless fourth card is still a card. Asking the
        # markup "which of you is the grid" beats asking which came first in
        # the document, which is all `max` over equal counts was doing.
        #
        # Scored once per group and kept, rather than re-derived: the count
        # decided four things in six lines, and a rule read from four places
        # is a rule that gets changed in three. The tie-break is asked only of
        # the groups actually tied at the top, because it walks a whole
        # subtree -- on one fixture that was 3133 of 6277 nodes scanned to
        # break a tie between a single group and itself.
        scored = [(_distinct_products(blocks), (ancestor, blocks))
                  for ancestor, blocks in by_parent.values()]
        most = max(count for count, _ in scored)
        tied = [group for count, group in scored if count == most]
        if len(tied) > 1:
            winner = max(tied, key=lambda g: _product_links_under(g[0]))[1]
        else:
            winner = tied[0][1]
        if most > best_distinct:
            best, best_distinct = winner, most
        if best_distinct >= min_blocks:
            break

    if len(best) < min_blocks:
        return []

    items, seen = [], set()
    read_stock = _stock_reader(best, stock_from_markup=stock_from_markup)
    for block in best:
        anchor = _product_link(block)
        if anchor is None:
            continue
        # Not anchor["href"]: since link detection learned to read data-url,
        # this element may be a <div> with no href at all, and indexing it
        # raised KeyError -- which the probe reported as "responded but
        # parse failed" on the very grower index it was meant to read.
        target = _link_target(anchor)
        if not target:
            continue
        url = urljoin(base_url, target)
        if url in seen:
            continue
        seen.add(url)
        text = block.get_text(" ", strip=True)
        # The block was chosen for holding a currency-adjacent number, so a
        # None here means the caller rejected the value itself -- a zero,
        # which is a cart total or a placeholder, not a bottle.
        # The price cell first, the whole card only if that yields nothing.
        price = _price_from_nodes(block, nodes_for_block.get(id(block), ()),
                                  parse_price)
        if price is None:
            price = parse_price(_payable_text(block, text))
        if price is None:
            continue
        items.append({
            "text": text,
            "title": _title_for(block, anchor) or _title_from_url(url),
            "price": price,
            "url": url,
            "variant_title": "",
            # Marked rather than dropped: the probe counts parsed products
            # to decide whether an adapter works, and a shop whose stock
            # happens to be sold out today must not read as broken.
            **dict(zip(("in_stock", "stock_basis"), read_stock(block))),
        })
    return items


# A shop whose catalogue is a document. The link text says what it is in the
# shop's own language, and the filename usually repeats it.
PDF_LIST_WORDS = ("wijnlijst", "wijnkaart", "wine list", "winelist", "carte",
                  "tarif", "prijslijst", "catalogue", "lijst", "kaart", "liste")
# ...and documents that say outright they are something else. "Catalogue" is
# the word a French shop uses for its range and also for its Christmas gift
# boxes: lacaveduchateau links
# `La_Cave_du_Chateau_Catalogue_cadeaux_2025.pdf`, which is hampers, not the
# cellar. Reading it would report gift sets as wines at gift-set prices.
PDF_NOT_A_LIST_WORDS = ("cadeau", "gift", "geschenk")


def find_pdf_link(html, base_url):
    """The wine-list PDF on this page, or None.

    Discovered rather than recorded, every run: purewijnen's list is a Drupal
    attachment whose URL carries a file id and a mangled slug
    (`wijnlijst_winkel-lpt-desktop-78jpikp-desktop-78jpikp_257.pdf`), so a
    stored URL would 404 the moment they upload a new edition -- silently,
    which is the failure mode this project exists to avoid. The page that
    links it is stable; the file's name is not.
    """
    soup = BeautifulSoup(html, "html.parser")
    candidates = []
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if ".pdf" not in href.lower():
            continue
        label = _strip_accents(
            f"{anchor.get_text(' ', strip=True)} {anchor.get('title') or ''} {href}")
        if any(word in label for word in PDF_NOT_A_LIST_WORDS):
            continue
        named = any(word in label for word in PDF_LIST_WORDS)
        candidates.append((named, urljoin(base_url, href)))
    if not candidates:
        return None
    # A shop with several PDFs (a list, a menu, terms) -- prefer one that says
    # it is a list, and otherwise take the first, which is document order.
    candidates.sort(key=lambda c: not c[0])
    return candidates[0][1]


# --- finding the catalogue --------------------------------------------------

# A landing page is usually a shop window: a few featured bottles, or none.
# winenot.fr's home page yields 6 products against a catalogue of far more,
# and leszinzinsduvin's yields nothing at all. Rather than hand-record a
# path per shop, the probe walks this list once and records what worked.
CATALOGUE_PATHS = [
    "", "boutique", "shop", "vins", "vins.php", "nos-vins", "les-vins",
    "catalogue", "produits", "collections/all", "vin", "cave", "tous-nos-vins",
    # Hand-rolled PHP shops keep their catalogue behind a script name, and
    # a "promos" page is where a deal-hunting scraper most wants to look.
    "vins.php", "promos.php", "boutique.php", "catalogue.php", "promotions",
    # Grower indexes: for a scraper watching named producers these are
    # often a better way in than the catalogue, and sometimes the only one.
    "domaines.php", "domaines", "producteurs", "vignerons", "nos-vignerons",
]


def looks_like_catalogue(items):
    return len(items) >= MIN_BLOCKS


# --- producer indexes ------------------------------------------------------

# Some shops have no browsable catalogue at all. leszinzinsduvin's /vins.php
# is a POST search form -- 132 filter options and no listing to fetch -- but
# it also publishes /domaines.php, an index of growers linking to
# /domaine-14-58-Rhone_DOMAINE_GRAMENON.html. Since this scraper watches a
# named list of producers rather than whole catalogues, following only the
# growers we care about is both the data we actually want and far politer
# than walking a thousand-wine catalogue to find sixteen of them.
# leszinzinsduvin alone stocks 16 of the producers we watch. Each is a
# request with the usual 3s+jitter politeness delay, so this is the most
# expensive path in the run -- but it is aimed at exactly the bottles we
# care about, where the alternative is a thousand-wine catalogue walk.
MAX_INDEX_LINKS = 20


def _identity_text(element):
    """The grower's name, not the blurb about them.

    An index card carries a heading and a paragraph of prose, and that
    prose name-drops: leszinzinsduvin's entry for Thomas Batardiere
    mentions Richard Leroy, and Alexandre Plassat's mentions Ganevat.
    Matching the whole card reported both as those producers' pages.
    """
    heading = element.find(["h1", "h2", "h3", "h4"])
    if heading:
        return heading.get_text(" ", strip=True)
    return element.get_text(" ", strip=True)


def find_producer_links(html, base_url, match_fn):
    """[(producer, url)] for index entries naming a producer we watch.

    Takes the matcher rather than the producer dict so the longest-alias
    -wins rule lives in one place: matching aliases here independently made
    "Bruyeere_houillon" report as Overnoy/Houillon, because "houillon" hits
    first and both estates share the surname.
    """
    soup = BeautifulSoup(html, "html.parser")
    found, seen = [], set()
    for element, target in _linked_elements(soup):
        url = urljoin(base_url, target)
        for canonical in match_fn(target + " " + _identity_text(element)):
            if (canonical, url) not in seen:
                seen.add((canonical, url))
                found.append((canonical, url))
    return found


# --- how big is this catalogue -----------------------------------------------
#
# Every paginating shop says so on page one, which we have already fetched, so
# this costs nothing. Two idioms cover all of them:
#
#   PrestaShop:   "Affichage 1-24 de 2827 article(s)"   -> 24/page, 2827 total
#   WooCommerce:  "1-10 de 315 resultats"               -> 10/page, 315 total
#
# and the shop's own last-page link agrees with ceil(total/per_page) on every
# real page checked. Without this the walk stops at a fixed cap and reports
# 480 of vinnouveau's 2827 wines as though 480 were the catalogue.
COUNTED = (
    re.compile(r"affichage\s+\d+\s*[-–]\s*(\d+)\s+de\s+(\d+)", re.I),
    re.compile(r"\b\d+\s*[-–]\s*(\d+)\s+(?:de|of|van)\s+(\d+)\s+r[eé]sultat", re.I),
)
# A third idiom states the total and says nothing about the page size:
# PrestaShop 1.6's category heading, "Il y a 2200 produits." oenovinia reads
# 2149 over 44 pages and printed a bare `44` with no total beside it, so the
# one cell that says whether a row can be compared with the shop's real
# selection said nothing at all, and a 51-wine shortfall was invisible.
#
# The negative lookahead is the whole of it, because the *same page* says
# "Il y a 0 produits dans votre panier." and "Il y a 1 produit dans votre
# panier." -- the cart widget, twice, and both before the real counter in
# document order. Unanchored, this pattern reads the cart and calls a
# 2200-wine catalogue zero or one page long. A cart total is not a catalogue
# total, the same way a cart's "0,00 EUR" is not a price.
COUNTED_TOTAL = re.compile(
    r"il\s+y\s+a\s+(\d+)\s+produits?\b(?!\s+dans\s+votre\s+panier)", re.I)
LAST_PAGE_LINK = (re.compile(r"[?&]page=(\d+)"), re.compile(r"/page/(\d+)"))
# Three distinct page numbers means the pager is listing a range rather than
# just pointing at the next one.
MIN_PAGER_LINKS = 3


def catalogue_size(html):
    """(total items, per page, pages) as the shop itself reports them, or None.

    The page count is the larger of what the counter implies and what the
    pager links, because a shop that filters server-side sometimes lists more
    pages than its own total divided by its page size.
    """
    text = " ".join(BeautifulSoup(html, "html.parser").stripped_strings)
    per_page = total = None
    for pattern in COUNTED:
        match = pattern.search(text)
        if match:
            per_page, total = int(match.group(1)), int(match.group(2))
            break
    if total is None:
        # A total with no page size. Reported, never used to bound the walk:
        # see the `pages` return below.
        match = COUNTED_TOTAL.search(text)
        if match and int(match.group(1)):
            total = int(match.group(1))

    # The highest page a pager links is only the *last* page when the pager
    # lists a range. A minimal pager links "next" and nothing else, so its
    # single ?page=2 says nothing about where the catalogue ends -- reading it
    # as the length stopped a walk at page two and called that complete.
    linked = 0
    for pattern in LAST_PAGE_LINK:
        found = {int(n) for n in pattern.findall(html)}
        if len(found) >= MIN_PAGER_LINKS:
            linked = max(linked, max(found))

    if total and per_page:
        pages = -(-total // per_page)          # ceil
        return total, per_page, max(pages, linked)
    if total:
        # The shop stated how much it holds but not how much fits on a page,
        # so there is no page count to give -- and the caller must not invent
        # one from the size of the page it happens to have, because that
        # number bounds the walk and reading it low cuts a catalogue in half.
        # The total alone still turns "2149 products" into "2149 of 2200".
        return total, None, linked or None
    if linked:
        return None, None, linked
    # Unknown, which is not the same as one page: the walk goes on following
    # "next" until the shop stops offering one, bounded only by the net.
    return None


# --- pagination -------------------------------------------------------------

# A listing that says it is sold out is not a find. Alerting on a bottle
# nobody can buy is the same noise as alerting on a coffret.
OUT_OF_STOCK = re.compile(
    r"\b(epuise|epuisee|rupture(?:\s+de\s+stock)?|sold\s*out|uitverkocht|"
    r"ausverkauft|non\s+disponible|indisponible)\b", re.I)


_strip_accents = textnorm.strip_accents


def is_out_of_stock(text, normalize_fn=None):
    return bool(OUT_OF_STOCK.search(_strip_accents(text)))


# Some shops say it in the markup and nowhere else. A WooCommerce card is
# `<li class="product ... outofstock">` whose visible text is identical to an
# in-stock card's except for the button ("Lire la suite" instead of "Ajouter
# au panier"), so reading text alone marks every sold-out bottle as buyable --
# and an alerted bottle is written to seen.json, which is what silences the
# restock alert for thirty days.
#
# Only the block's own class list, never a descendant's: themes ship hidden
# "sold out" badges inside every card, and believing one would quietly mark a
# whole catalogue sold out -- a failure that suppresses finds instead of
# adding noise, so nothing would ever report it.
OUT_OF_STOCK_CLASSES = {"outofstock", "out-of-stock", "out_of_stock",
                        "sold-out", "soldout", "epuise",
                        # PrestaShop 1.7's own token. demainlesvins marks a
                        # gone bottle with this and nothing else -- the card's
                        # text reads exactly like an available one, no
                        # "epuise", no "rupture" -- so without it a sold-out
                        # wine is a find, and writing it to seen.json is what
                        # silences the restock.
                        "product-oos"}
OUT_OF_STOCK_SCHEMA = "schema.org/outofstock"
OUT_OF_STOCK_TOKENS = {re.sub(r"[^a-z0-9]", "", c) for c in OUT_OF_STOCK_CLASSES}
# schema.org availability values that mean "you cannot buy this". InStock is
# deliberately absent: it is a *claim*, and winenot's theme makes it on every
# card it serves, including bottles whose own buy button is disabled.
#
# The vocabulary is wider than the three obvious values, and the rest of it
# splits on one question: can the reader put the bottle in a basket? Only
# where the answer is no does a value belong here, because this set can only
# ever *add* a sold-out verdict, and a wrong addition is a bottle that never
# reaches the inbox -- the one failure this project cannot recover from.
#   InStoreOnly  -- no. A Burgundy shop's counter is not reachable from here,
#                   and a listing that reads as buyable gets alerted once and
#                   then written to seen.json, which silences the restock.
#   PreOrder, PreSale -- yes. For a grower allocated in dozens of bottles a
#                   pre-order is often the only chance to buy at all, so
#                   filing it as sold out would suppress the best find there
#                   is.
#   BackOrder    -- usually yes: PrestaShop's own allow_oosp sells bottles it
#                   does not hold. Left out for that reason, and it is the
#                   one judgement call here worth revisiting if a shop turns
#                   out to use it for "gone".
#   OnlineOnly, LimitedAvailability -- buyable, and not our business.
SOLD_OUT_AVAILABILITY = {"outofstock", "soldout", "discontinued", "instoreonly"}


def markup_says_sold_out(block):
    """Whether the listing's own markup states it is out of stock.

    Only ever used to *add* an out-of-stock verdict, never to overturn one:
    silence from a theme is not a promise that a bottle is on the shelf.
    """
    classes = block.get("class") or []
    classes = [classes] if isinstance(classes, str) else classes
    # Stripped of separators, so `-outOfStock`, `out_of_stock` and
    # `outofstock` are one rule rather than three near-misses.
    if any(re.sub(r"[^a-z0-9]", "", c.lower()) in OUT_OF_STOCK_TOKENS
           for c in classes):
        return True
    # An explicit machine-readable statement, wherever it sits in the card.
    # Read as a value, not as a substring: PrestaShop 1.6 writes it as
    # <link itemprop="availability" href="...schema.org/OutOfStock"> and 1.7
    # as <meta itemprop="availability" content="OutOfStock">, so scanning for
    # the full schema.org URL missed every 1.7 shop -- vinnouveau's sold-out
    # cards were caught only by the French words beside them, and a restyle
    # that dropped the label would have taken that shop silently to zero.
    for el in block.find_all(attrs={"itemprop": True}):
        if (el.get("itemprop") or "").strip().lower() != "availability":
            continue
        value = (el.get("href") or el.get("content") or "").strip().lower()
        if value.rsplit("/", 1)[-1] in SOLD_OUT_AVAILABILITY:
            return True
    for el in block.find_all(True):
        for attr in ("href", "content", "itemtype"):
            if OUT_OF_STOCK_SCHEMA in (el.get(attr) or "").lower():
                return True
    return False


# The buy control, named the way each platform names it. Matched narrowly on
# purpose: a card can carry other disabled inputs -- cavepurjus ships
# `<input type="hidden" name="orderby" disabled>` in a filter form, and
# Magento themes carry Tailwind `disabled:` class names -- and reading one of
# those as "sold out" would suppress a real bottle silently.
CART_CONTROL_CLASSES = {"add-to-cart", "add_to_cart", "add-to-cart-button",
                        "single_add_to_cart_button", "ajax_add_to_cart_button",
                        "tocart", "btn-cart", "cart-button"}
CART_CONTROL_WORDS = ("add-to-cart", "add_to_cart", "panier", "cart", "basket",
                      "warenkorb", "winkelwagen")


def _is_cart_control(el):
    if el.get("type") == "hidden":
        return False
    if (el.get("data-button-action") or "").strip().lower() == "add-to-cart":
        return True
    classes = el.get("class") or []
    classes = [classes] if isinstance(classes, str) else classes
    if any(c.lower() in CART_CONTROL_CLASSES for c in classes):
        return True
    haystack = " ".join(filter(None, [
        el.get("name"), el.get("id"), el.get("onclick"), el.get("title"),
    ])).lower()
    return any(word in haystack for word in CART_CONTROL_WORDS)


# A buy control the shop has disabled is the shop saying "not this one".
def _has_disabled_control(block):
    return any(el.has_attr("disabled") and _is_cart_control(el)
               for el in block.find_all(["button", "input"]))


# schema.org availability is only ever believed when it says *out* of stock.
# winenot's PrestaShop theme stamps `<link itemprop="availability"
# href="https://schema.org/InStock">` into every card and every product page
# -- including https://winenot.fr/jura/3676-ploussard.html, whose own
# data-product island says `quantity: 0` and whose buy button is disabled.
# A field that reads InStock for a bottle nobody can buy is not evidence.
IN_STOCK_SCHEMA = "schema.org/instock"


def _claims_in_stock(block):
    for el in block.find_all(True):
        for attr in ("href", "content", "itemtype"):
            if IN_STOCK_SCHEMA in (el.get(attr) or "").lower():
                return True
    return False


def _marked_sold_out(block, deep=False):
    """markup_says_sold_out, optionally reading a *descendant's* class too.

    markup_says_sold_out judges the card's own class list, which is right
    everywhere it is used by default. leszinzinsduvin states stock one level
    in: the card is always `novelties__card`, and the sold-out one holds
    `<div class="novelties__cart -outOfStock">` with an empty quantity select
    and a disabled button. Reading descendants is confined to shops carrying
    `stock_from_markup`, because a theme that ships a hidden sold-out badge in
    *every* card would otherwise go silently to zero -- which is the failure
    this whole path exists to undo, and it must not be reintroduced one level
    down.
    """
    if markup_says_sold_out(block):
        return True
    if not deep:
        return False
    for el in block.find_all(True):
        classes = el.get("class") or []
        classes = [classes] if isinstance(classes, str) else classes
        if any(re.sub(r"[^a-z0-9]", "", c.lower()) in OUT_OF_STOCK_TOKENS
               for c in classes):
            return True
    return False


def _stock_reader(blocks, stock_from_markup=False):
    """Return in_stock(block), deciding how this page states stock.

    Normally the text decides: "epuise", "rupture de stock", "sold out".
    leszinzinsduvin breaks that. Its theme ships "Produit épuisé" inside
    *every* card and reveals it with CSS, so the text condemned the whole
    shop -- 12 products, 0 in stock, every run -- while three of the four
    cards in tests/fixtures/leszinzinsduvin-landing.html carry an enabled buy
    button and only one is really gone. A sold-out match is never persisted,
    so this failure suppresses finds instead of adding noise, which is to say
    nothing would ever have reported it.

    The buttons are believed only when the text has disqualified itself by
    condemning every card *and* the markup distinguishes some cards from
    others. Both halves matter: a category page really can be sold out from
    top to bottom, and calling that page available would alert on bottles
    nobody can buy and then write them to seen.json, silencing the restock
    that is the point of watching them.

    `stock_from_markup` is the shop saying that its card text never states
    stock at all, so the text is not read here. "Some and not others" cannot
    rescue a *small* page: a grower we watch is allocated two or three
    cuvees, so their page holds two or three cards, and when every one of
    them is buyable nothing is disabled and the guard cannot fire -- the
    decoration then condemns the page. That is not hypothetical.
    tests/fixtures/leszinzinsduvin-grower-labet.html is a captured grower
    page whose two cards each carry an enabled button and `<option> 1
    </option>` in the quantity select, and both read sold out: a Labet
    Chercheurs d'or at EUR 110 and a Cuvee du hasard at EUR 130, on the
    shelf, reported gone. The flag is per shop and set from captured bytes
    because the thing it asserts -- that a sold-out word in a card is
    furniture -- is a fact about one theme, and asserting it wrongly
    elsewhere would alert on bottles nobody can buy.
    """
    text_says, disabled, claims = {}, {}, {}
    for block in blocks:
        text_says[id(block)] = bool(
            OUT_OF_STOCK.search(_strip_accents(block.get_text(" ", strip=True))))
        disabled[id(block)] = _has_disabled_control(block)
        claims[id(block)] = _claims_in_stock(block)

    # A buy button the shop has disabled on some cards and not others is the
    # shop saying which bottles are gone -- whatever the text does or does not
    # say. That "some and not others" is the whole guard: a control disabled
    # on every card is furniture, and one disabled on none tells us nothing.
    #
    # This used to also require the text to have condemned every card, which
    # was written for leszinzinsduvin (it ships "Produit épuisé" in all of
    # them and reveals it with CSS). winenot says nothing in its text at all,
    # so the clause meant its disabled buttons were ignored and all 1228 of
    # its listings read as buyable -- including
    # https://winenot.fr/jura/3676-ploussard.html, sold out for days, whose
    # card carries a disabled add-to-cart and whose product page says
    # `quantity: 0` while its schema.org markup still claims InStock.
    trust_buttons = bool(blocks) and 0 < sum(disabled.values()) < len(blocks)

    # Does this page state stock at all? A page where nothing is ever marked
    # gone -- no out-of-stock class, no "epuise", no disabled control -- has
    # told us nothing, and saying "in stock" from that silence is what put a
    # sold-out bottle in a digest. A constant schema.org/InStock across every
    # card is silence too, and reads like a statement, which is worse.
    states_stock = any(
        markup_says_sold_out(b) or text_says[id(b)] or disabled[id(b)]
        for b in blocks)

    def read(block):
        """(in_stock, basis). basis is how we know, or "none" if we do not."""
        if stock_from_markup:
            # Per card, and with no cross-card comparison: at such a shop the
            # marked class and the disabled control are the only statements
            # made, so an unmarked card with a live buy control is the shop
            # offering to sell the bottle.
            if _marked_sold_out(block, deep=True) or disabled[id(block)]:
                return False, "markup"
            return True, "buy button"
        if markup_says_sold_out(block):
            return False, "markup"
        if trust_buttons:
            return (not disabled[id(block)],
                    "buy button" if not disabled[id(block)] else "markup")
        if text_says[id(block)]:
            return False, "listing text"
        if states_stock:
            # This page does mark its sold-out cards; this one is not marked.
            return True, "not marked sold out"
        return True, "none"

    return read


NEXT_WORDS = {"next", "suivant", "suivante", "volgende", "weiter", "›", "»", "→", ">"}
# Class tokens for a pager arrow that carries no text at all.
NEXT_CLASS_TOKENS = {"next", "suivant", "next-page", "pagination-next", "page-next"}


# Words a shop uses for the page that lists its wines, in the four languages
# these shops actually use. Matched against a link's text and its href.
CATALOGUE_WORDS = (
    "vins", "vin", "wines", "wine", "wijnen", "weine", "boutique", "shop",
    "cave", "caves", "catalogue", "catalog", "produits", "products",
    "collection", "collections", "selection", "assortiment", "winkel",
    "promos", "promotions", "nos-vins", "les-vins",
    # A shop whose catalogue is a document names the page for the list, not
    # for the goods: purewijnen's whole range is a PDF behind /nl/wijnkaart,
    # and with none of these words in the menu vocabulary the ten links
    # discovery did offer were all region pages carrying no price at all.
    "wijnkaart", "wijnlijst", "prijslijst", "kaart", "lijst", "carte",
    "tarif", "tarifs", "bestellen", "commander", "order",
    # French wine regions. winenot.fr and vinnouveau.fr split their
    # catalogues across these with no "all wines" page, so without them the
    # menu offers no catalogue at all -- and the probe settles for whatever
    # filter page happens to parse.
    "alsace", "beaujolais", "bordeaux", "bourgogne", "bugey", "champagne",
    "corse", "jura", "languedoc", "loire", "provence", "rhone", "roussillon",
    "savoie", "sud-ouest", "auvergne", "gascogne", "cotes", "vallee",
)
# Pages that are never a catalogue however they are worded. A cart link is
# the reason "0,00 EUR" once reached a digest as a permanent DEAL.
NOT_CATALOGUE_WORDS = (
    "panier", "cart", "winkelwagen", "compte", "account", "login", "connexion",
    "blog", "actualite", "actualites", "news", "journal", "contact", "cgv",
    "mentions", "legal", "livraison", "shipping", "faq", "about", "apropos",
    "a-propos", "newsletter", "checkout", "commande", "wishlist", "search",
    "recherche", "gift", "cadeau",
)
MAX_CATALOGUE_LINKS = 10
# French shops number their categories -- /12-alsace, /19-jura, /25-vins --
# which is the strongest available signal that a link is a category rather
# than a promo strip or a filter.
NUMBERED_CATEGORY = re.compile(r"/\d+-[a-z]")
# Real pages, but slices of the catalogue rather than the catalogue: a "new
# arrivals" strip, a promo list, a CMS page, a colour/type filter. Ranked
# last, never excluded -- for a shop with nothing better they are what there
# is.
SECOND_CHOICE = ("nouveaux-produits", "nouveautes", "promotions", "promos",
                 "/content/", "/s/")


def find_catalogue_links(html, base_url, exclude=()):
    """Candidate catalogue URLs taken from the page's own navigation.

    A fixed list of guessed paths cannot know that a shop calls its
    catalogue `/la-cave` or `/notre-selection`, but the shop's own menu says
    so in its links. Same-host only, cart/account/blog/legal pages excluded,
    Anything already read as a product on this page is excluded, and
    shallower paths come first: a category lives near the root
    (`/12-vins-francais`) while a bottle lives under one
    (`/accueil/4437-zulu-vin-de-france-rouge-magnum.html`), and both contain
    "vin". At 3s a request the bottles would crowd out the categories.
    """
    soup = BeautifulSoup(html, "html.parser")
    base_host = urlparse(base_url).netloc
    landing = {base_url.rstrip("/"), base_url.rstrip("/") + "/"}

    excluded = {u.rstrip("/") for u in exclude}
    found = []
    for anchor in soup.find_all("a", href=True):
        url = urljoin(base_url, anchor["href"])
        parsed = urlparse(url)
        if parsed.netloc != base_host or parsed.scheme not in ("http", "https"):
            continue
        if url in landing or url.rstrip("/") in landing:
            continue
        haystack = _strip_accents(f"{anchor.get_text(' ', strip=True)} {parsed.path}")
        haystack = re.sub(r"[^a-z0-9]+", " ", haystack)
        words = set(haystack.split())
        if words & set(NOT_CATALOGUE_WORDS):
            continue
        if not words & set(CATALOGUE_WORDS):
            continue
        if url.rstrip("/") in excluded:
            continue
        if url not in found:
            found.append(url)

    # A page named for the list itself. When a shop keeps its range in a
    # document, this is the only page that leads anywhere, and it must outrank
    # the region pages that merely look like catalogues.
    LIST_PAGE = ("wijnkaart", "wijnlijst", "prijslijst", "tarif", "carte",
                 "bestellen", "commander")

    # A facet is the catalogue with most of it hidden. lacaveduchateau's menu
    # links ten of them -- /vins.html?couleur=Rouge, ?region=Bourgogne, ... --
    # and the bare /vins.html that holds the whole range. All eleven share a
    # path, so they ranked identically, the ten facets filled MAX_CATALOGUE_LINKS
    # in document order, and the one URL that is the catalogue was cut off the
    # end of the list. The probe seeds its queue from here, so that shop's
    # range had never once been requested: it was read as the 17 bottles on its
    # home page. Demoted rather than dropped -- a shop whose only catalogue is
    # a query URL must keep it -- and dropped only when its own bare path is
    # also on offer, which is the same URL with more of the shop in it.
    bare_paths = {urlparse(u).path for u in found if not urlparse(u).query}
    found = [u for u in found
             if not (urlparse(u).query and urlparse(u).path in bare_paths)]

    def rank(url):
        parsed = urlparse(url)
        path = parsed.path
        return (
            # A slice of the catalogue is a last resort, but a list page is a
            # first one -- ahead of even a numbered category.
            not any(marker in path for marker in LIST_PAGE),
            # A slice of the catalogue is a last resort, not a first guess.
            any(marker in path for marker in SECOND_CHOICE) or bool(parsed.query),
            # A numbered category is the catalogue as the shop files it.
            not NUMBERED_CATEGORY.search(path),
            # A bottle's own page sits under a category; a category sits at
            # the root.
            len([p for p in path.strip("/").split("/") if p]),
            path.endswith(".html"),
        )

    # Stable: document order breaks ties, so a shop's own menu ordering still
    # decides between two equally promising categories.
    found.sort(key=rank)

    # Sample both kinds. winenot.fr lists 17 numbered categories whose pages
    # carry no products at all, and the routes that do parse are its filters
    # -- one of which is every colour and type at once. Ranked behind the
    # categories and cut by the cap, they were never tried, so the cap turned
    # a preference into an exclusion.
    preferred = [u for u in found if not any(m in urlparse(u).path
                                             for m in SECOND_CHOICE)]
    fallback = [u for u in found if u not in preferred]
    half = MAX_CATALOGUE_LINKS // 2
    picked = preferred[:max(half, MAX_CATALOGUE_LINKS - len(fallback))]
    picked += fallback[:MAX_CATALOGUE_LINKS - len(picked)]
    # A shop with only one kind still fills the list.
    picked += [u for u in found if u not in picked][:MAX_CATALOGUE_LINKS - len(picked)]
    return picked[:MAX_CATALOGUE_LINKS]


def find_next_page(html, current_url):
    """The next catalogue page, or None.

    Catalogues are paged and reading only page one turns a real hit into a
    silent miss, which is the failure this whole project exists to avoid.
    """
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup.find_all(["a", "link"], rel=True, href=True):
        rel = tag.get("rel")
        rel = [rel] if isinstance(rel, str) else (rel or [])
        if any(r.lower() == "next" for r in rel):
            return _distinct(urljoin(current_url, tag["href"].strip()), current_url)

    for anchor in soup.find_all("a", href=True):
        label = " ".join(filter(None, [
            anchor.get_text(" ", strip=True).lower(),
            (anchor.get("aria-label") or "").lower(),
            (anchor.get("title") or "").lower(),
        ]))
        if not label:
            continue
        if label in NEXT_WORDS or any(w in label.split() for w in ("next", "suivant", "suivante")):
            href = anchor["href"].strip()
            if href and not NON_PRODUCT_HREF.match(href):
                return _distinct(urljoin(current_url, href), current_url)

    # Last: the arrow with no words in it. WooCommerce's pager renders
    # <a class="next page-numbers"><span class="arrow"></span></a> -- no text,
    # no aria-label, no title, so both passes above see an empty label and
    # walk past the only link to page 2. Whole-token match on the class, so
    # "nextgen-gallery" is not a next page.
    for anchor in soup.find_all("a", href=True):
        classes = anchor.get("class") or []
        classes = [classes] if isinstance(classes, str) else classes
        if any(c.lower() in NEXT_CLASS_TOKENS for c in classes):
            href = anchor["href"].strip()
            if href and not NON_PRODUCT_HREF.match(href):
                return _distinct(urljoin(current_url, href), current_url)
    return None


# Which query parameter carries the page number. Compared by name because a
# pager that echoes itself does so in whatever parameter its platform uses.
PAGE_PARAMS = ("page", "paged", "p")


def _page_number(query):
    for key in PAGE_PARAMS:
        if query.get(key):
            return query[key][-1]
    return None


def _same_page(candidate, current):
    """Is this "next" link the page we are already on, spelled differently?

    winenot's last page links itself: on ?page=36 the rel="next" is
    ?page=36&order=product.name.asc. As strings those differ, so the walk
    fetched page 36 twice -- once per catalogue, every run -- and only stopped
    because the second copy held nothing new. The page number is what says
    which page this is; a sort the site was already applying does not.
    """
    a, b = urlparse(candidate), urlparse(current)
    if (a.scheme, a.netloc, a.path.rstrip("/")) != (b.scheme, b.netloc,
                                                    b.path.rstrip("/")):
        return False
    qa, qb = parse_qs(a.query), parse_qs(b.query)
    here, there = _page_number(qb), _page_number(qa)
    if here is not None and there is not None:
        return here == there
    if here is None and there is None:
        # Neither numbers itself, so only the rest of the query can differ --
        # and a link to the same path with the same query is the page we are on.
        return qa == qb
    # Only one side numbers itself. An unnumbered URL is page one, so
    # /s/1/blanc -> ?page=1&order=... is still page one; anything else is a
    # page we have not read.
    return (here if there is None else there) in ("1", "01")


def _distinct(candidate, current):
    """A "next" link that points at the page we are on is a dead end, and
    following it would loop until the page budget ran out."""
    if not urlparse(candidate).scheme.startswith("http"):
        return None
    if _same_page(candidate, current):
        return None
    return candidate
