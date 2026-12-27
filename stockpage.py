"""What a product page tells a *visitor* about stock.

The machine-readable half of a page is a claim. closdesmillesimes stamps
`"availability": "http://schema.org/InStock"` on every bottle it has ever sold,
over a red box reading "This reference is out of stock." So the words count.

The words alone are no better: that shop also ships a pop-up titled "Out of
stock !" inside every page, buyable ones included, and most Shopify themes
carry a "Sold out" badge that only CSS hides. Three questions separate them:

- can a visitor see it? Pop-ups, toasts and hidden elements do not count;
- is it about this bottle? A card linking to another product does not count;
- can this bottle still be bought? A live buy button outranks any label.
"""

import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

import autoselect
import textnorm

GONE = (r"out of stock|sold out|(?:en )?rupture(?: de stock)?|(?:stock )?epuisee?|uitverkocht|"
        r"niet (?:meer )?(?:op voorraad|leverbaar|beschikbaar)|ausverkauft|vergriffen|"
        r"nicht (?:mehr )?(?:vorratig|verfugbar|lieferbar|auf lager)|udsolgt|"
        r"ikke (?:pa lager|tilgaengelig)|esaurito|non (?:piu )?disponibile|agotado|"
        r"(?:temporairement |actuellement )?indisponible|(?:currently |temporarily )?unavailable|"
        r"no longer available|not (?:currently )?available(?: for sale)?|plus disponible|0 (?:in|en) stock")
# The whole of what an element says: a badge, a stock line.
LABEL = re.compile(rf"(?:(?:availability|disponibilite|stock|status) )?(?:{GONE})", re.I)
# A sentence with this bottle as its subject.
SENTENCE = re.compile(
    r"\b(?:this|ce|cet|cette|dit|deze|dieser?|dieses|denne|dette|questo|este)\s+"
    r"(?:\w+\s+)?(?:product|item|wine|reference|bottle|produit|article|vin|bouteille|artikel|"
    r"wijn|produkt|wein|vare|prodotto|articolo|vino|producto)\s+"
    # Now, and not "this wine sold out in a day last year, and is back".
    r"(?:\w+\s+){0,2}?(?:is|est|nest|ist|er|e|esta)\s+(?:\w+\s+){0,2}?"
    rf"(?:{GONE})(?:\s+\w+){{0,3}}$", re.I)
BUY = re.compile(
    r"\b(?:add to (?:cart|basket|bag)|buy (?:it )?now|(?:ajouter|mettre) (?:au|dans le) panier|"
    r"acheter|(?:voeg toe|toevoegen) aan (?:de |het )?wink\w+|in (?:den|de|het) (?:warenkorb|winkelwagen|winkelmand)|in winkelwagen|"
    r"(?:laeg|tilfoj|kob).{0,8}kurv|aggiungi al carrello|anadir al carrito)\b", re.I)

# Matched against whole words of a class or id, never as a loose substring.
OVERLAY = {"modal", "popup", "toast", "dialog", "offcanvas", "drawer", "tooltip",
           "minicart", "hidden", "fixed", "sr"}
INVISIBLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)
FURNITURE = {"nav", "footer", "dialog", "select"}
ROOT = {None, "[document]", "html", "body"}
NOT_A_PAGE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif|pdf)$", re.I)


def _plain(text):
    text = textnorm.strip_accents(text).replace("æ", "ae").replace("ø", "o").replace("å", "a")
    return re.sub(r"[^a-z0-9]+", " ", text.replace("'", "").replace("’", "")).strip()


def _unseen(el):
    if el.name in FURNITURE or el.has_attr("hidden") or INVISIBLE.search(el.get("style") or ""):
        return True
    classes = el.get("class") or []
    names = [classes] if isinstance(classes, str) else list(classes)
    words = re.split(r"[^a-z0-9]+", " ".join([*names, el.get("id") or ""]).lower())
    # `md:hidden` hides at one width only, so a prefixed class is not hidden.
    if "hidden" in words and "hidden" not in [n.lower() for n in names]:
        words = [w for w in words if w != "hidden"]
    return bool(OVERLAY.intersection(words)) or any(
        w.endswith(("modal", "popup")) or w.startswith("modal") for w in words)


class _Page:
    def __init__(self, html, name, url):
        self.soup = BeautifulSoup(html, "html.parser")
        for tag in self.soup(["script", "style", "template", "noscript", "head"]):
            tag.decompose()
        self.url = url
        wanted = _plain(name or "")
        # A subtitle often shares the heading. Pop-ups repeat the name as well.
        heads = [(h, _plain(h.get_text(" "))) for h in self.soup.find_all(["h1", "h2", "h3"])
                 if not any(_unseen(p) for p in [h, *h.parents] if p.name not in ROOT)]
        self.names = ([h for h, says in heads if wanted and wanted in says]
                      or [h for h, _ in heads if h.name == "h1"])
        self.around = {id(p) for h in self.names for p in [h, *h.parents]}

    def _elsewhere(self, el):
        """Does this element lead to another product's page?"""
        here = urlparse(self.url).path.rstrip("/")
        for link in ([el] if el.name == "a" else []) + el.find_all("a", href=True):
            href = (link.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            path = urlparse(urljoin(self.url, href)).path.rstrip("/")
            if path != here and not NOT_A_PAGE.search(path) and (
                    link.find("img") or link.find(["h2", "h3", "h4", "h5"])
                    or link.find_parent(["h2", "h3", "h4", "h5"])):
                return True
        return False

    def about_this(self, el):
        """Visible, and about the bottle the page is for."""
        for node in [el, *el.parents]:
            if node.name in ROOT:
                break
            if _unseen(node):
                return False
            if self.names and id(node) not in self.around and self._elsewhere(node):
                return False
        return True

    def can_buy(self):
        for el in self.soup.find_all(["button", "input", "a"]):
            classes = " ".join(el.get("class") or []).lower()
            if (el.has_attr("disabled") or el.get("aria-disabled") == "true"
                    or re.search(r"(?:^|[\s_-])disabled(?:$|\s)", classes)):
                continue
            says = _plain(" ".join([el.get_text(" "), el.get("value") or "", el.get("title") or ""]))
            if LABEL.fullmatch(says):
                continue
            short = el.name == "button" and says in ("add", "ajouter", "buy", "kob", "kaufen")
            named = el.name != "a" and autoselect._is_cart_control(el) and el.get("type") != "number"
            if (BUY.search(says) or named or short) and self.about_this(el):
                return True
        return False


def says_sold_out(html, name="", url=""):
    """"said" when a sentence states it, "label" when only a badge does, or
    None. Never says a bottle *is* there: silence is not a promise."""
    page = _Page(html, name, url)
    found = None
    for text in page.soup.find_all(string=True):
        words = _plain(text)
        if not words or len(words) > 300:
            continue
        said = any(SENTENCE.search(_plain(part)) for part in re.split(r"[.!?;,\n]", text))
        kind = "said" if said else "label" if LABEL.fullmatch(words) else None
        if kind == "label" and not page.names:
            continue  # nothing to say which bottle the badge is on
        if kind and kind != found and found != "said" and page.about_this(text.parent):
            found = kind
    return found if found and not page.can_buy() else None
