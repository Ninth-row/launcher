"""Does a shop deliver to Denmark, in its own words.

A bottle that cannot be sent is not a find, so the answer decides what is shown
and it always carries the sentence it was read from:

  yes      the shop names Denmark
  likely   it says it delivers across Europe or the EU, and names no country
  ask      it says nothing either way, or asks to be written to
  no       it names where it delivers, and Denmark is not there

Only a delivery page is evidence. The word "Danemark" elsewhere on a shop is
usually a menu: bottleofitaly.com files Danish gin under it, which is how the
older check in discover.py would read a shop as delivering here.
"""
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import yaml
from bs4 import BeautifulSoup

import textnorm

SHOPS_PATH = Path(__file__).parent / "delivery.yaml"
VERDICTS = ("yes", "likely", "ask", "no")
QUOTE_LENGTH = 170

LINK_WORDS = ("livraison", "expedition", "shipping", "delivery", "versand",
              "lieferung", "verzend", "bezorg", "levering", "fragt", "forsendelse",
              "spedizion", "consegna", "envio", "frais-de-port", "frakt", "leverans")
# A page of terms often holds the only list of countries.
TERMS_WORDS = ("conditions-generales", "conditions generales", "cgv", "/faq",
               "terms-of-s", "agb", "handelsbetingelser")

DENMARK = r"\b(?:danmark|denmark|danemark|danimarca|dinamarca|daenemark|denemarken|danemarca)\b"
_NEGATION = (r"(?:ne livrons pas|n.expedions pas|not (?:ship|deliver|send)|cannot (?:ship|deliver)|"
             r"sauf|except|excluding|a l.exception|nicht nach|kein versand|undtagen|niet naar|escluso)")
REFUSED = re.compile(_NEGATION + r"[^.;\n]{0,60}" + DENMARK + "|"
                     + DENMARK + r"[^.;\n]{0,30}(?:not available|suspend|currently unavailable|exclu)")
_ALL_OF = (r"(?:throughout|across|all over|anywhere in|everywhere in|dans toute|toute l|partout en|"
           r"in ganz|in hele|i hele|in tutta|en toda|europaweit)")
EUROPE_WIDE = re.compile(
    _ALL_OF + r"\W{0,3}(?:the |l.)?(?:eu\b|europ|union)|eu[- ]wide|europaweit|"
    r"\b(?:all|tous les|alle|tutti i) (?:eu|pays d|european|lander|paesi|eu-l)[^.\n]{0,20}|"
    r"(?:ship|deliver|livr|expedi|send|consegn|liefer|lever)[^.\n]{0,40}(?:to |to all |in |en |nach |til |naar |vers )"
    r"(?:france,? (?:and|et|&)? ?)?europe?\b|livraison (?:domicile )?en europe|"
    r"(?:ship|deliver|livr|expedi)[^.\n]{0,60}(?:worldwide|corners of the world)|worldwide (?:shipping|deliver)|"
    r"all over the world|dans le monde entier|partout dans le monde|weltweit|verdensom|in tutto il mondo")
EUROPE = re.compile(r"\beurop|\beu\b|union europeenne|\bue\b|hors de (?:la )?france|"
                    r"autres? pays|other countr|andere lander|andre lande|andere landen|altri paesi")
WRITE_TO_US = re.compile(
    r"(?:nous consulter|nous contacter|contactez|contact us|write to us|email us|kontakt|contatta|neem contact)"
    r"[^.\n]{0,60}(?:autre|etranger|other|abroad|international|andere|andre|altri)|"
    r"(?:autre|etranger|other|abroad|international|andere|andre|altri)[^.\n]{0,60}"
    r"(?:nous consulter|nous contacter|contactez|contact us|write to us|email us|kontakt|contatta|neem contact)")
HOME_ONLY = re.compile(
    r"france metropolitaine|mainland (?:uk|france)|\buk (?:only|delivery|mainland)|united states|"
    r"\b50 states|innerhalb deutschlands|within germany|in italia\b|binnen nederland|belgique uniquement|"
    r"uniquement en france|schweiz|suisse")


def links_to(html, base_url):
    """Pages on this shop that may say where it delivers, best first."""
    host = urlparse(base_url).netloc
    first, second = [], []
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=True):
        target = urljoin(base_url, a["href"].strip()).split("#")[0]
        parts = urlparse(target)
        if parts.netloc != host or re.search(r"/(?:products?|collections?|produit|blogs?)/", parts.path):
            continue
        label = textnorm.strip_accents(f"{a.get_text(' ', strip=True)[:80]} {parts.path}")
        bucket = (first if any(w in label for w in LINK_WORDS) else
                  second if any(w in label for w in TERMS_WORDS) else None)
        if bucket is not None and target not in first + second:
            bucket.append(target)
    # Shopify serves this address whether or not the theme links it.
    if "cdn.shopify.com" in html or "/cdn/shop/" in html:
        policy = urljoin(base_url, "/policies/shipping-policy")
        if policy not in first:
            first.insert(1, policy)
    return first + second


# A menu of currencies, or of every address on earth, is not a promise.
CURRENCY = re.compile(r"\((?:DKK|EUR|kr)\b")
EVERYWHERE = re.compile(r"^(?:cuba|congo|djibouti|somalia|afghanistan)$")
ONLY_THE_NAME = re.compile(r"^\W*" + DENMARK + r"\W*$")


def _lines(html):
    soup = BeautifulSoup(html, "html.parser")
    for dead in soup(["script", "style", "noscript", "nav", "header"]):
        dead.decompose()
    for option in soup.find_all("option"):
        option.append("\n")
    # Table cells and list items belong to their row; everything else that
    # starts a line in the browser starts one here.
    for block in soup.find_all(["p", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "div"]):
        block.append("\n")
        block.insert(0, "\n")
    for line in soup.get_text(" ").split("\n"):
        line = re.sub(r"\s+", " ", line).strip(" |*")
        if line:
            yield line


def _quote(line, plain, match):
    if len(line) <= QUOTE_LENGTH:
        return line
    # `plain` can differ in length from `line` by a ligature at most.
    start = max(0, match.start() - QUOTE_LENGTH // 2)
    end = min(len(line), start + QUOTE_LENGTH)
    cut = line[start:end]
    if start:
        cut = "… " + cut.split(" ", 1)[-1]
    if end < len(line):
        cut = cut.rsplit(" ", 1)[0] + " …"
    return cut


def judge(html):
    """(verdict, the shop's own words) from one delivery page."""
    lines = [(line, textnorm.strip_accents(line)) for line in _lines(html)
             if not CURRENCY.search(line)]
    menu = any(EVERYWHERE.match(plain) for _, plain in lines)
    for verdict, pattern in (("no", REFUSED), ("yes", re.compile(DENMARK)),
                             ("likely", EUROPE_WIDE), ("ask", WRITE_TO_US),
                             ("ask", EUROPE), ("no", HOME_ONLY)):
        for line, plain in lines:
            found = pattern.search(plain)
            if not found:
                continue
            if verdict == "yes" and ONLY_THE_NAME.match(plain):
                return (("likely", "Denmark is in a menu of countries") if menu else
                        ("yes", "Denmark is on its delivery list"))
            return verdict, _quote(line, plain, found)
    return "ask", None


MAIL = re.compile(r"\b[a-z0-9][\w.+-]*@[a-z0-9-]+(?:\.[a-z0-9-]+)+\b", re.I)


def contact_on(html):
    """An address the shop publishes for customers, or None."""
    for found in MAIL.findall(html):
        if not re.search(r"\.(?:png|jpe?g|webp|svg|gif|js|css)$|sentry|example|wixpress|shopify|@\d"
                         r"|^(?:your|votre|deine|tu|mail|name|nom|user)[\w.-]*@|@(?:e?mail|domain|test)\.",
                         found, re.I):
            return found
    return None


def look_up(html, base_url, fetch, pages=4):
    """Read a shop's delivery pages until one settles it.

    `fetch(url)` returns html or None. "ask" is also what an unreadable page
    earns: not knowing must never pass for a yes, or silently for a no.
    """
    out = {"verdict": "ask", "quote": None, "page": None,
           "contact": contact_on(html)}
    for link in links_to(html, base_url)[:pages]:
        page = fetch(link)
        if not page:
            continue
        out["contact"] = out["contact"] or contact_on(page)
        verdict, quote = judge(page)
        if quote and (out["quote"] is None or verdict in ("yes", "likely")):
            out.update(verdict=verdict, quote=quote, page=link)
        if verdict == "yes":
            break
    return out


def load_shops(path=None):
    """delivery.yaml: what was read, by a person, about the shops we crawl."""
    try:
        doc = yaml.safe_load(Path(path or SHOPS_PATH).read_text()) or {}
    except OSError:
        return {}
    out = {}
    for name, e in doc.items():
        # YAML reads a bare yes or no as true or false. Left alone, every shop
        # known to deliver turns into "not confirmed", and the one that does
        # not stops being left out.
        verdict = {True: "yes", False: "no"}.get(e.get("verdict"), e.get("verdict"))
        if verdict not in VERDICTS:
            raise ValueError(f"delivery.yaml: {name} has no usable verdict")
        out[name] = {"verdict": verdict, "quote": e.get("says"), "page": e.get("page"),
                     "contact": e.get("contact"), "checked": str(e.get("checked") or "")}
    return out
