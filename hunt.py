"""The search beyond the shops we already read.

scraper.py reads the listed shops. This asks a web search index who else has
the wine, opens what it finds, and keeps a result only when all of this holds:

  the page is a product page, and the product's own name carries the producer
  it can be bought today
  the shop delivers to Denmark, or at least does not say it doesn't

Every find is opened again on each run, so "in stock" has a time on it.

It also asks the index for recent public Instagram captions naming a producer
(drops.py judges those), and, for shops the owner follows, Meta's own API.

State is finds.json. scraper.py reads it and treats the finds as ordinary
hits, so prices, sell-outs, premiums and the single email work the same way.
What was searched and found goes to no log: this repository's logs are public.
Counts do.
"""
import calendar
import datetime as dt
import json
import os
import re
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

import autoselect
import crawler
import delivery
import drops
import finds
import scraper
import stockpage
import textnorm

SEARCH_URL = "https://api.firecrawl.dev/v2/search"
GRAPH_URL = "https://graph.facebook.com/v27.0"

# Two credits per ten results. A look at one producer is twenty web results
# and ten captions.
WEB_RESULTS, POST_RESULTS = 20, 10
LOOK_CREDITS = 6
DEFAULT_CREDITS = 1000          # the free allowance, per month
MAX_LOOKS_PER_RUN = 10

MAX_REQUESTS = 110
MAX_SECONDS = 660

HOST_DAYS = 30                  # how long a shop's delivery terms are believed
PAGE_DAYS = 30                  # a page that is not a shop's stays that way
LISTING_PAGE_DAYS = 2           # a grower's page at a new shop may fill again
POST_DAYS = 45
FORGET_SOLD_DAYS = 180
DKK_PER_EUR = 7.46              # pegged

# How a producer is asked for. The key alone is ambiguous for some of them.
SEARCH_NAMES = {
    "Overnoy/Houillon": "Pierre Overnoy Houillon Arbois Pupillin",
    "Ganevat": "Domaine Ganevat Jura",
    "Labet": "Domaine Labet Jura",
    "Domaine des Miroirs/Kagami": "Domaine des Miroirs Kagami",
    "Domaine Calice": "Domaine du Calice vin",
    "Thomas Popy": "Thomas Popy Jura",
    "Roumier": "Georges Roumier Chambolle-Musigny",
    "Alice Fahrenkrug": "Alice Fahrenkrug Jura",
    "Jules Brochet": "Jules Brochet Champagne",
    "Bruyere Houillon": "Bruyère Houillon Arbois Pupillin",
    "Allante et Boulanger": "Allante Boulanger Jura",
    "Domaine des Murmures": "Domaine des Murmures Jura",
    "Tom Gauditiabois": "Tom Gauditiabois Champagne",
    "Richard Leroy": "Richard Leroy Noëls de Montbenault",
    "Lattard": "Domaine Lattard vin",
    "Romain Lawson": "Romain Lowson vin",
    "Antoine Robles": "Antoine Robles vin",
    "William Kelley": "William Kelley Bourgogne domaine",
    "Bernard Bonin": "Bernard-Bonin Meursault",
}
# Shops describe themselves in their own language, so one language finds one
# country's shops. Rotated per producer.
WEB_QUERIES = ("{} acheter en stock", "{} køb vin på lager", "{} kaufen auf Lager",
               "{} buy in stock Europe", "{} acquista disponibile")
POST_QUERIES = ("{} arrivage disponible", "{} new arrival available shop",
                "{} nyhed på lager vinhandel")

# Never a shop for us: aggregators we may not read, auctions, critics, social.
NOT_SHOPS = ("wine-searcher.com", "vivino.com", "cellartracker.com", "idealwine.com",
             "idealwine.net", "reddit.com", "youtube.com", "wikipedia.org", "instagram.com",
             "facebook.com", "tiktok.com", "pinterest.com", "robertparker.com", "x.com",
             "wineadvocate.com", "winedecider.com", "amazon.com", "ebay.com", "ebay.fr",
             "leboncoin.fr", "sothebys.com", "christies.com", "zachys.com", "raisin.digital",
             "larvf.com", "jancisrobinson.com", "decanter.com", "vinous.com", "linkedin.com",
             "viniou.fr", "vinsnaturels.fr", "lapassionduvin.com",
             "wineberserkers.com", "starwinelist.com", "allocine.fr", "blog.naver.com",
             "scribd.com", "yumpu.com", "tripadvisor.com", "tripadvisor.fr",
             "threads.net", "medium.com", "substack.com")
TRACKING = re.compile(r"^(?:utm_\w+|srsltid|gclid|fbclid|hl|__d|_pos|_sid|_ss|pr_\w+|country|currency)$")

GROWER_WORDS = {"domaine", "jean", "francois", "anne", "champagne", "maison", "vins", "wines", "wine",
                "julien", "pierre", "emmanuel", "tom", "richard", "jules", "alice", "jura", "vin"}
# A price filter is a link with a price on it, exactly like a wine.
NOT_A_WINE = re.compile(r"\?|(?:less|more)-than-\d|between-\d|/tag/|/blog|/content/|/cart|#", re.I)
LISTING_FOLLOWS = 6
# Things sold under a grower's name that nobody can drink.
NOT_A_BOTTLE = re.compile(r"\b(?:posters?|affiches?|plakat|t-?shirts?|raffle|tombola|documentar\w+|interview|"
                          r"books?|livres?|magazine|carafes?|verres?|glasses|gift cards?|carte cadeau|"
                          r"tastings?|degustation|ticket)\b", re.I)
EU = set("AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE".split())
VISITOR = re.compile(r'"country":\{[^}]{0,300}?"iso_code":"([A-Z]{2})"')
VAT = 1.2


def host_of(url):
    return urlparse(url).netloc.lower().removeprefix("www.")


def clean_url(url):
    """The same page under one address, however the index spelled it."""
    parts = urlparse(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if not TRACKING.match(k)]
    return urlunparse((parts.scheme, parts.netloc.lower(), parts.path, "",
                       urlencode(query), ""))


def _is(host, listed):
    return any(host == h or host.endswith("." + h) for h in listed)


def own_hosts():
    return {host_of(s["url"]) for s in scraper.SHOPS
            if s.get("url") and "example.com" not in s["url"]}


# --- search -------------------------------------------------------------------

class SearchStopped(Exception):
    """The index will not answer again this run."""


def search(client, key, query, limit, **options):
    body = {"query": query, "limit": limit, "sources": [{"type": "web"}],
            "lane": "instant", "domainTools": False, **options}
    try:
        reply = json.loads(client.api(SEARCH_URL, key, body).text)
    except crawler.UpstreamError as e:
        reasons = {401: "the search key was refused", 402: "the search credits are used up",
                   403: "the search key was refused", 429: "the search index is limiting us"}
        if e.status_code in reasons:
            raise SearchStopped(reasons[e.status_code]) from None
        raise
    rows = (reply.get("data") or {}).get("web") or []
    return [r for r in rows if r.get("url")], int(reply.get("creditsUsed") or limit // 5)


def allowance(spent, per_month, now):
    """Credits this run may use. Spread over the month, a day ahead, so a
    burst on the first cannot leave the last week blind."""
    days = calendar.monthrange(now.year, now.month)[1]
    earned = per_month * min(1.0, (now.day + now.hour / 24) / days)
    return max(0, int(earned - spent))


def look(client, key, producer, turn, doc, now):
    """One producer, asked of the web and of recent captions."""
    name = SEARCH_NAMES.get(producer, producer)
    # The index takes fifty at most; whatever is cut is dropped after the fact
    # by candidates() anyway.
    exclude = [*finds.DEAR_SHOPS, *sorted(own_hosts()), *NOT_SHOPS][:50]
    month = f"{now:%Y-%m}"
    rows, cost = search(client, key, WEB_QUERIES[turn % len(WEB_QUERIES)].format(name),
                        WEB_RESULTS, excludeDomains=exclude, country="DK")
    doc["spent"][month] = doc["spent"].get(month, 0) + cost
    found = [(clean_url(r["url"]), r.get("title") or "") for r in rows]
    posts, cost = search(
        client, key, "site:instagram.com " + POST_QUERIES[turn % len(POST_QUERIES)].format(name),
        POST_RESULTS, tbs="qdr:m")
    doc["spent"][month] += cost
    return found, posts


def candidates(found, doc, now):
    """Pages worth opening: a watched producer named, not read lately."""
    own = own_hosts()
    out = []
    for url, title in found:
        host = host_of(url)
        path = textnorm.match_key(urlparse(url).path)
        if (_is(host, NOT_SHOPS) or _is(host, finds.DEAR_SHOPS) or _is(host, own) or url in doc["wines"]
                or urlparse(url).path.lower().endswith((".pdf", ".jpg", ".png"))
                or (doc["hosts"].get(host) or {}).get("verdict") == "no"
                or not (scraper.matched_aliases(title) or scraper.matched_aliases(path))):
            continue
        known = doc["pages"].get(url)
        if known:
            wait = PAGE_DAYS if known["what"] in ("other", "delivery", "gone") else LISTING_PAGE_DAYS
            if finds.age_days(known["at"], now) < wait:
                continue
        if url not in out:
            out.append(url)
    return out


# --- reading a page nobody has seen before ------------------------------------

def _objects(node):
    """Every object in a JSON-LD document, however it is nested."""
    if isinstance(node, list):
        for item in node:
            yield from _objects(item)
    elif isinstance(node, dict):
        yield node
        for value in node.values():
            if isinstance(value, (dict, list)):
                yield from _objects(value)


def _typed(node, name):
    kind = node.get("@type")
    return name in (kind if isinstance(kind, list) else [kind])


def _number(value):
    text = re.sub(r"[^\d.,]", "", str(value or ""))
    if "," in text and "." in text:
        text = text.replace("," if text.rfind(".") > text.rfind(",") else ".", "")
    try:
        number = float(text.replace(",", "."))
    except ValueError:
        return None
    return number if number > 0 else None


def _meta(soup, *names):
    for name in names:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"itemprop": name})
        if tag and tag.get("content"):
            return tag["content"].strip()
    return None


def _own_price(soup):
    """The price a page marks up for the bottle it is about.

    prestige-cellar's "similar wines" strip marks its cards up as products as
    well, and reshuffles them on every visit. The first tagged price on the
    page was therefore a different neighbour's each time: a EUR 990 magnum
    read as 90, "down 50%". So a price belongs to the nearest thing around it
    that says it is a product, and counts only when that holds the heading."""
    heads = [id(p) for h in soup.find_all("h1") for p in h.parents]
    loose = set()
    for tag in soup.find_all(attrs={"itemprop": "price"}):
        price = _number(tag.get("content") or tag.get_text(" ", strip=True))
        home = tag.find_parent(attrs={"itemtype": re.compile(r"schema\.org/Product\b")})
        if price and home is not None and id(home) in heads:
            return price
        if price and home is None:
            loose.add(price)
    # Marked up without saying whose: believable only when there is just one.
    return loose.pop() if len(loose) == 1 else None


def _offers(product):
    offers = product.get("offers")
    for offer in offers if isinstance(offers, list) else [offers]:
        if isinstance(offer, dict):
            inner = offer.get("offers")
            yield from (o for o in inner if isinstance(o, dict)) if isinstance(inner, list) else [offer]


def read_product(html, url=""):
    """{"name", "brand", "price", "currency", "in_stock"} of a product page, or
    None when it is not one. `in_stock` is None when the page does not say."""
    soup = BeautifulSoup(html, "html.parser")
    best = None
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            tree = json.loads(script.string or "", strict=False)
        except ValueError:
            continue
        for node in _objects(tree):
            if not (_typed(node, "Product") or _typed(node, "ProductGroup")) or not node.get("name"):
                continue
            offers = list(_offers(node))
            for variant in node.get("hasVariant") or []:
                if isinstance(variant, dict):
                    offers += _offers(variant)
            priced = []
            for offer in offers:
                price = _number(offer.get("price") or offer.get("lowPrice"))
                state = str(offer.get("availability") or "").rsplit("/", 1)[-1].lower()
                if price:
                    priced.append((state not in ("instock", "limitedavailability", "preorder",
                                                 "presale", "backorder"),
                                   price, offer.get("priceCurrency"),
                                   None if not state else state not in autoselect.SOLD_OUT_AVAILABILITY))
            if not priced:
                continue
            _, price, currency, stock = min(priced, key=lambda o: o[:2])
            brand = node.get("brand")
            brand = brand.get("name") if isinstance(brand, dict) else brand
            best = {"name": str(node["name"]), "brand": brand if isinstance(brand, str) else "",
                    "price": price, "currency": currency, "in_stock": stock}
            break
        if best:
            break

    # The page's own machinery outranks its claim: a theme can stamp InStock
    # on everything (see autoselect), and only a real quantity says otherwise.
    price, stock = scraper.detail_price(html)
    said = _meta(soup, "product:availability", "og:availability")
    if stock is None and said:
        stock = not re.search(r"out ?of|oos|sold", said, re.I)
    if best is None:
        price = (price or _number(_meta(soup, "product:price:amount", "og:price:amount"))
                 or _own_price(soup))
        heading = soup.find("h1")
        name = heading.get_text(" ", strip=True) if heading else _meta(soup, "og:title")
        if not price or not name or _only_a_grower(name):
            return None
        best = {"name": name, "brand": "", "price": price, "currency": None, "in_stock": stock}
    elif stock is False:
        best["in_stock"] = False
    if best["in_stock"] is not False:
        # And what a visitor reads outranks both. A sentence settles it. A lone
        # badge against a claim of stock may be hidden by CSS, so it only takes
        # the claim away: the board then says that stock is not stated.
        gone = stockpage.says_sold_out(html, best["name"], url)
        if gone:
            best["in_stock"] = None if gone == "label" and best["in_stock"] else False
    best["currency"] = (best["currency"] or _meta(
        soup, "product:price:currency", "og:price:currency", "priceCurrency") or "").upper() or None
    best["name"] = re.sub(r"\s+", " ", BeautifulSoup(best["name"], "html.parser").get_text())[:160]
    return best


def _only_a_grower(name):
    """"Jean-François Ganevat" over a price is a grower's page, not a bottle."""
    left = f" {textnorm.match_key(name)} "
    for alias in scraper.matched_aliases(name).values():
        left = left.replace(textnorm.match_key(alias), " ")
    return bool(scraper.matched_aliases(name)) and not [
        w for w in left.split() if len(w) > 2 and w not in GROWER_WORDS]


def _names(text, whose):
    """Does this link name one of ours -- this grower, on a grower's page,
    where the menu names everyone else's too -- and more than just the name?"""
    found = scraper.matched_aliases(text)
    return bool(found) and not _only_a_grower(text) and (not whose or bool(set(found) & set(whose)))


def in_euro(price, currency):
    if currency == "EUR":
        return price
    return round(price / DKK_PER_EUR, 2) if currency == "DKK" else None


def without_vat(html):
    """Did the shop take VAT off because it thinks we are abroad?

    PrestaShop can place a visitor by address and drops the tax for a country
    outside the EU, saying so only in a script. The runner is in America, so a
    EUR 200 bottle read as 166.67 -- and as a bargain. The page names the
    country it priced for; that is the only thing believed here."""
    # PrestaShop 1.6 names no country. It says that this bottle carries no tax,
    # which is also true of a second-hand one sold in France -- but that one is
    # still labelled "TTC", and a price for abroad is labelled nothing.
    if re.search(r"\bnoTaxForThisProduct\s*=\s*true", html) and re.search(r"\btaxRate\s*=\s*0\b", html):
        box = BeautifulSoup(html, "html.parser").select_one("#buy_block, .content_prices")
        if box and not re.search(r"\b(?:TTC|TVA|VAT|tax)\b", box.get_text(" "), re.I):
            return True
    if not re.search(r'"display_taxes_label":\s*false', html):
        return False
    found = VISITOR.search(html) or VISITOR.search(html.replace("&quot;", '"'))
    return bool(found) and found.group(1) not in EU


class Reader:
    """Opens pages within one run's budget and clock."""

    def __init__(self, client, doc, now):
        self.client, self.doc, self.now = client, doc, now
        self.stop_at = time.monotonic() + MAX_SECONDS
        self.left_out = {"delivery": 0, "sold": 0, "other": 0}

    def spent(self):
        return (time.monotonic() > self.stop_at
                or self.client.request_count >= self.client.max_requests - 4)

    def fetch(self, url):
        """(html, gone). `gone` is a page the shop has taken away."""
        # Shopify prices by country, and guesses it from where the request
        # comes from. The runner is in America; the bottle is going to Denmark.
        addresses = [url]
        if "/products/" in url:
            addresses.insert(0, url + ("&" if "?" in url else "?") + "country=DK")
        for address in addresses:
            try:
                return self.client.get(address, max_age=crawler.FRESH_PAGE_TTL_SECONDS).text, False
            except crawler.Disallowed:
                continue  # robots.txt may forbid only the address with a query
            except crawler.FetchError as e:
                return None, getattr(e, "status_code", None) in (404, 410)
        return None, False

    def note(self, url, what, **more):
        """Remember what a page turned out to be, so it is not opened again soon."""
        self.doc["pages"][url] = {"at": self.now.isoformat(), "what": what, **more}

    def delivers(self, url, html, currency):
        host = host_of(url)
        known = self.doc["hosts"].get(host)
        if known and finds.age_days(known.get("checked"), self.now) < HOST_DAYS:
            return known["verdict"]
        out = delivery.look_up(html, url, lambda u: self.fetch(u)[0])
        if out["verdict"] == "ask":
            picker = re.search(r"""(?:name=["']country_code["']|data-(?:country|value)=["']DK["'])""", html)
            if picker and re.search(r"""(?:value|data-country|data-value)=["']DK["']""", html):
                out.update(verdict="likely", page=url,
                           quote="Denmark is in the shop's own country menu")
            elif currency not in ("EUR", "DKK", None):
                # Priced in pounds, francs or dollars and silent about Denmark.
                out["verdict"] = "no"
        if host.endswith(".dk") and out["verdict"] != "yes":
            out.update(verdict="yes", page=None, quote="It is a Danish shop")
        out["checked"] = self.now.isoformat()
        self.doc["hosts"][host] = out
        return out["verdict"]

    def page(self, url, follow=True):
        """Read one page into the store. These are pages nobody has seen, on
        shops nobody chose, so a page that breaks the reader costs that page."""
        try:
            self._page(url, follow)
        except Exception as e:  # noqa: BLE001
            print(f"Hunt: a page could not be read ({type(e).__name__}).")
            if url not in self.doc["wines"]:
                self.note(url, "unreadable")

    def _page(self, url, follow):
        html, gone = self.fetch(url)
        known = self.doc["wines"].get(url)
        if html is None:
            if gone and known:
                known.update(state="gone", checked=self.now.isoformat())
            elif not known:
                self.note(url, "gone" if gone else "unreadable")
            return
        product = read_product(html, url)
        if product:
            text = f"{product['brand']} {product['name']}"
            producers = scraper.matched_aliases(product["name"]) or scraper.matched_aliases(text)
            if producers and not NOT_A_BOTTLE.search(textnorm.strip_accents(product["name"])):
                return self.keep(url, html, product, producers)
            if known:
                known.update(state="gone", checked=self.now.isoformat())
                return
        if follow and self.listing(url, html):
            return
        if (self.doc["pages"].get(url) or {}).get("at") == self.now.isoformat():
            return  # a shelf that is ours and empty, already written down
        self.left_out["other"] += 1
        self.note(url, "other")

    def keep(self, url, html, product, producers):
        verdict = self.delivers(url, html, product["currency"])
        if verdict == "no":
            self.left_out["delivery"] += 1
            self.doc["wines"].pop(url, None)
            self.note(url, "delivery")
            return
        stock = product["in_stock"]
        stamp = self.now.isoformat()
        entry = self.doc["wines"].setdefault(url, {"first_seen": stamp, "reader": finds.READER})
        entry["corrected"] = entry.get("reader") != finds.READER
        entry["reader"] = finds.READER
        if stock is False:
            self.left_out["sold"] += entry.get("state") != "sold"
        euro = in_euro(product["price"], product["currency"])
        asked = f"{product['currency'] or '?'} {product['price']:g}" if product["currency"] != "EUR" else None
        if euro and without_vat(html):
            asked, euro = f"EUR {euro:g} before VAT", round(euro * VAT, 2)
        title = product["name"]
        if not scraper.matched_aliases(title):
            title = f"{product['brand']} {title}"
        entry.update(
            producers=producers, title=title, shop=host_of(url), checked=stamp,
            price=euro, asked=asked,
            state="sold" if stock is False else "in",
            stock_stated=stock is not None)

    def listing(self, url, html):
        """A grower's page at a shop: follow the wines that are ours."""
        soup = BeautifulSoup(html, "html.parser")
        heading = soup.find("h1")
        whose = scraper.matched_aliases(heading.get_text(" ", strip=True)) if heading else {}
        targets = self.collection(url, html)
        if targets is None:
            items = autoselect.find_products(html, url, scraper.PRICE_PATTERN, scraper.parse_price)
            named = [i for i in items if scraper.matched_aliases(i.get("title") or "")]
            ours = named or ([i for i in items if not NOT_A_WINE.search(i.get("url") or "")]
                             if whose and len(items) <= 40 else [])
            targets = [i.get("url") or "" for i in ours if i.get("in_stock") is not False]
            # No grid the reader can see. The links still say what they are.
            targets = targets or [
                a["href"] for a in soup.find_all("a", href=True)
                if _names(a.get_text(" ", strip=True) or a.get("title") or "", whose)
                and not NOT_A_WINE.search(a["href"])
                and re.search(r"\d|/prod|/vin|/wine", urlparse(urljoin(url, a["href"])).path)]
        wanted = []
        for target in targets:
            target = clean_url(urljoin(url, target))
            if host_of(target) == host_of(url) and target != url and target not in wanted:
                wanted.append(target)
        if not wanted:
            return False
        self.note(url, "listing")
        fresh = [t for t in wanted if t not in self.doc["wines"]
                 and finds.age_days((self.doc["pages"].get(t) or {}).get("at"), self.now) > PAGE_DAYS]
        for target in fresh[:LISTING_FOLLOWS]:
            if self.spent():
                break
            self.page(target, follow=False)
        return True

    def sold_shelf(self, url, html, producers):
        """A shop that carries one of ours and has none left. Worth knowing:
        it is where the next allocation lands, and somebody to write to."""
        self.delivers(url, html, None)
        self.note(url, "soldout", producers=sorted(producers))

    def collection(self, url, html):
        """Shopify states a collection as data beside the page, so a shop's
        grower page costs one request however its theme draws it. None when
        this is not one."""
        found = re.match(r"(https?://[^/]+)(?:/[a-z]{2}(?:-[a-z]{2})?)?(/collections/[^/?#]+)/?$", url)
        if not found or "cdn.shopify" not in html:
            return None

        def label(p):
            return f"{p.get('vendor') or ''} {p.get('title') or ''}"

        text, _ = self.fetch(f"{found.group(1)}{found.group(2)}/products.json?limit=250")
        try:
            products = json.loads(text or "")["products"]
            ours = [p for p in products
                    if scraper.matched_aliases(label(p))
                    and not NOT_A_BOTTLE.search(textnorm.strip_accents(p.get("title") or ""))]
            buyable = [f"{found.group(1)}/products/{p['handle']}" for p in ours
                       if any(v.get("available") is not False for v in p.get("variants") or [])]
            if ours and not buyable:
                self.sold_shelf(url, html, set().union(
                    *(scraper.matched_aliases(label(p)) for p in ours)))
            return buyable
        except (ValueError, KeyError, TypeError, AttributeError):
            return None


# --- posts --------------------------------------------------------------------

def keep_posts(rows, doc, now):
    for row in rows:
        post = drops.post(row, scraper.match_producers, now)
        if post and finds.age_days(post["posted"], now) <= POST_DAYS and post["code"] not in doc["posts"]:
            doc["posts"][post["code"]] = {**post, "first_seen": now.isoformat()}


def followed_posts(client, doc, now):
    """Shops the owner follows, through Meta's Business Discovery. Official,
    and it answers only for professional accounts. Returns how many answered."""
    token = os.environ.get("INSTAGRAM_TOKEN", "").strip()
    account = os.environ.get("INSTAGRAM_USER_ID", "").strip()
    handles = [h.strip().lstrip("@").lower() for h in
               re.split(r"[\s,]+", os.environ.get("INSTAGRAM_SHOPS", "")) if h.strip()]
    if not (token and account.isdigit() and handles):
        return None
    answered = 0
    for handle in handles[:40]:
        if not re.fullmatch(r"[a-z0-9._]{1,30}", handle):
            continue
        fields = (f"business_discovery.username({handle})"
                  "{name,media.limit(12){caption,permalink,timestamp}}")
        try:
            reply = json.loads(client.api(
                f"{GRAPH_URL}/{account}?{urlencode({'fields': fields})}", token).text)
        except crawler.FetchError:
            continue
        shop = reply.get("business_discovery") or {}
        answered += 1
        for media in (shop.get("media") or {}).get("data") or []:
            caption = re.sub(r"\s+", " ", media.get("caption") or "")
            producers = scraper.match_producers(caption)
            code = drops.SHORTCODE.search(media.get("permalink") or "")
            if not producers or not code:
                continue
            code = code.group(1)[:11]
            posted = drops.posted_at(code)
            if finds.age_days(posted.isoformat(), now) > POST_DAYS:
                continue
            judged = drops.read(caption[:300], caption[300:], handle=handle, followed=True)
            before = doc["posts"].get(code) or {}
            doc["posts"][code] = {
                "first_seen": now.isoformat(), "mailed": before.get("mailed", False),
                "code": code, "url": f"{drops.HOST}/p/{code}/", "producers": sorted(producers),
                "posted": posted.isoformat(timespec="minutes"), "caption": caption[:400],
                "excerpt": "", "secondhand": False, "via": "followed",
                "language": drops.language(caption), **judged,
                "account": shop.get("name") or judged["account"]}
    return answered


# --- the run ------------------------------------------------------------------

def prune(doc, now):
    doc["wines"] = {u: w for u, w in doc["wines"].items()
                    if w["state"] == "in" or finds.age_days(w["checked"], now) < 2
                    or (w["state"] == "sold" and finds.age_days(w["first_seen"], now) < FORGET_SOLD_DAYS)}
    doc["posts"] = {c: p for c, p in doc["posts"].items() if finds.age_days(p["posted"], now) <= POST_DAYS}
    doc["pages"] = {u: p for u, p in doc["pages"].items() if finds.age_days(p["at"], now) < 60}
    doc["spent"] = dict(sorted(doc["spent"].items())[-3:])


def search_all(client, key, doc, per_month, now):
    """Search the producers looked at longest ago, as far as the credits go.
    Returns how many were searched and the pages worth opening."""
    looked, queue = 0, []
    left = allowance(doc["spent"].get(f"{now:%Y-%m}", 0), per_month, now)
    turns = sorted(scraper.PRODUCERS,
                   key=lambda p: (doc["looks"].get(p) or {}).get("at") or "")
    for producer in turns[:min(MAX_LOOKS_PER_RUN, left // LOOK_CREDITS)]:
        turn = (doc["looks"].get(producer) or {}).get("turn", 0)
        try:
            found, posts = look(client, key, producer, turn, doc, now)
        except SearchStopped as e:
            doc["problem"] = str(e)
            break
        except (crawler.FetchError, ValueError):
            continue
        looked += 1
        doc["looks"][producer] = {"at": now.isoformat(), "turn": turn + 1}
        keep_posts(posts, doc, now)
        queue += candidates(found, doc, now)
    return looked, queue


def run(doc, client, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    key = os.environ.get("FIRECRAWL_API_KEY", "").strip()
    try:
        per_month = int(os.environ.get("SEARCH_CREDITS_PER_MONTH") or DEFAULT_CREDITS)
    except ValueError:
        per_month = DEFAULT_CREDITS
    reader = Reader(client, doc, now)
    doc["problem"] = None

    followed = followed_posts(client, doc, now)

    # What is already on the board comes first, sold-out bottles included:
    # they may be back.
    due = sorted((w["checked"], u) for u, w in doc["wines"].items()
                 if w["state"] == "in" or finds.age_days(w["checked"], now) >= 1)
    for _, url in due[:60]:
        if reader.spent():
            break
        reader.page(url)

    looked, queue = 0, []
    if key:
        looked, queue = search_all(client, key, doc, per_month, now)
    else:
        doc["problem"] = "no search key is set, so nothing beyond the listed shops was searched"

    waiting = [u for u in doc.get("waiting") or [] if u not in doc["wines"]]
    stale = [u for u, p in doc["pages"].items()
             if p["what"] in ("listing", "soldout") and finds.age_days(p["at"], now) >= LISTING_PAGE_DAYS]
    queue = list(dict.fromkeys(waiting + queue + stale))
    opened = 0
    while queue and not reader.spent():
        reader.page(queue.pop(0))
        opened += 1
    doc["waiting"] = queue[:80]

    doc["ran_at"] = now.isoformat()
    doc["left_out"] = reader.left_out
    prune(doc, now)
    in_stock = sum(w["state"] == "in" for w in doc["wines"].values())
    shops = sum(p["verdict"] == "shop" for p in doc["posts"].values())
    print(f"Hunt: {looked} producer(s) searched, {len(due[:60])} known page(s) re-read, "
          f"{opened} new page(s) opened, {len(queue)} waiting.")
    print(f"Hunt: {in_stock} bottle(s) in stock beyond our shops; left out "
          f"{reader.left_out['delivery']} for delivery, {reader.left_out['sold']} sold out, "
          f"{reader.left_out['other']} not a product of ours.")
    print(f"Hunt: {len(doc['posts'])} recent post(s) kept, {shops} read as a shop's."
          + ("" if followed is None else f" {followed} followed shop(s) answered."))
    print(f"Hunt: {client.request_count} request(s), "
          f"{doc['spent'].get(f'{now:%Y-%m}', 0)} of {per_month} search credits this month.")
    if doc["problem"]:
        print(f"Hunt: {doc['problem']}.")
    return doc


def main():
    if os.environ.get("DRY_RUN") == "1":
        print("Hunt: a dry run spends no search credits and keeps nothing, so it was skipped.")
        return
    client = crawler.Crawler(max_requests=MAX_REQUESTS)
    doc = finds.load()
    try:
        run(doc, client)
    finally:
        # A crash half way must not lose what was already read and paid for.
        finds.save(doc)


if __name__ == "__main__":
    main()
