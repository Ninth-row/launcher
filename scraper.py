#!/usr/bin/env python3
"""Hourly scraper: checks configured wine shops for named producers, prices
each hit against prices.yaml, and sends a digest email on anything alert-worthy.

Run modes:
  python scraper.py            normal run, sends a digest email via Gmail SMTP
  DRY_RUN=1 python scraper.py  skips SMTP, prints the would-be digest to stdout

Env vars consumed by the crawl layer (see crawler.py): CONTACT_URL,
MAX_REQUESTS_PER_RUN, FRESH.
"""
import datetime as dt
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

import autoselect
import board
import crawler
import cutoffs
import evaluate
import finds
import ledger
import market
import notify
import pdflist
import textnorm
import worth

DRY_RUN = os.environ.get("DRY_RUN") == "1"
# Set by the workflow when a human dispatched the run rather than the hourly
# schedule. A scheduled run with no news is right to stay quiet; a run
# somebody pressed a button for has to answer, or the button looks broken.
FORCE_REPORT = os.environ.get("FORCE_REPORT") == "1"

# A hot pass: read only the pages where a release shows up first, and read
# them fresh. The full pass is ~410 requests and 11-32 minutes against a 450
# budget, so it cannot run often enough to win a race for an allocated
# bottle -- and every catalogue page it reads is served from a 6h cache, so
# even a run that fires can read a page that predates the release. A hot pass
# is ~24 requests and under two minutes, which can.
#
# It is deliberately not a smaller version of the full run. It reads one
# surface per shop, so almost every conclusion main() draws from a complete
# crawl is unavailable to it, and saying any of them anyway would be a lie
# told hourly: see the HOT guards below, each of which turns off a note or a
# file whose validity depends on having read every shop to the end.
HOT = os.environ.get("HOT") == "1"

# Politeness is the cost of this crawl: 3s plus jitter per host, per request.
# Reading all 23 shops to the end of their catalogues is 311 requests, ~28
# minutes cold. A job killed at the runner's ceiling loses everything -- no
# hits.json, no email, a red run and no explanation -- so the run stops itself
# first and says which shops it did not reach, exactly as it does when the
# request budget binds. 0 disables it.
MAX_RUN_SECONDS = float(os.environ.get("MAX_RUN_SECONDS", "2700"))
# How many different shops may be read at the same moment. Never more than one
# request at a time to any one of them: Crawler holds a lock and the 3-second
# pause per host whatever this says.
SHOPS_AT_ONCE = int(os.environ.get("SHOPS_AT_ONCE") or 1)

# One row per live shop: what we read, what was buyable, and who we matched.
# "Does this match the shop's real selection?" is the question that decides
# whether a shop is worth keeping, and until this table it could only be
# answered by reading a run log line by line.
COVERAGE_PATH = Path(os.environ.get(
    "COVERAGE_OUTPUT_PATH", Path(__file__).parent / "coverage.json"))
COVERAGE_COLUMNS = ["SHOP", "PLATFORM", "STATUS", "PAGES", "PRODUCTS",
                    "IN STOCK", "SOLD OUT", "HITS", "PRODUCERS"]


def coverage_row(shop, result=None, status="ok"):
    """One shop's line in the table. `result` is None when the fetch failed,
    which still gets a row -- a shop missing from the table entirely is how
    "we never looked" hides."""
    products = result.products_parsed if result is not None else 0
    # The same comparison the pages cell makes, for a shop that states a
    # total and no page size: "2149" cannot be held against the shop's real
    # selection, "2149/2200" can, and says plainly that 51 went unread.
    products_total = (getattr(result, "products_total", None)
                      if result is not None else None)
    sold_out = result.out_of_stock if result is not None else 0
    hits = list(result) if result is not None else []
    producers = sorted({h["producer"] for h in hits}
                       | {h["producer"] for h in (result.sold_out if result else [])})
    if result is not None and result.truncated:
        status = "TRUNCATED"
    # "480 products" cannot be compared with a shop's real selection; "20/118
    # pages" can, and says plainly that the other 98 went unread.
    read = getattr(result, "pages_read", 0) if result is not None else 0
    total = getattr(result, "pages_total", None) if result is not None else None
    pages = f"{read}/{total}" if total else (str(read) if read else "-")
    return {
        "shop": shop["name"],
        "platform": shop["platform"],
        "status": status,
        "pages": pages,
        # Numeric, always: main() sorts the table by this and
        # tests/test_coverage.py holds `in_stock + sold_out == products`.
        # The fraction is composed when the row is rendered.
        "products": products,
        "products_total": products_total,
        "in_stock": products - sold_out,
        "sold_out": sold_out,
        "hits": len(hits),
        "producers": producers,
    }


def write_step_summary(table, notes, evaluated):
    """The run's own result, on the run's own page.

    hits.json and coverage.json go out as an artifact zip that expires in 30
    days and that nothing can open from a phone -- answering "is this bottle
    in the results?" cost a twelve-minute live re-crawl and a log read. A step
    summary is markdown on the Actions run page: no permissions, no state, no
    extra request, and it renders for a run that failed, where the artifact is
    least useful.

    Display only. It marks nothing as alerted and touches no state.
    """
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    out = ["## Coverage", "```", *table, "```"]
    for heading, names in (notes or {}).items():
        if names:
            out += ["", f"**{heading}** ({len(names)}): {', '.join(names)}"]
    # A run page on a public repo is public. Once there is a sealed board to
    # read the finds on, they are not also printed here in the clear.
    sealed = bool(os.environ.get("SITE_PASSPHRASE"))
    shown = [] if sealed else evaluated[:SUMMARY_ROW_CAP]
    if shown:
        out += ["", "## Hits", "",
                "| | producer | wine | price | ref | shop | link |",
                "|-|-|-|-|-|-|-|"]
        for h in shown:
            price = f"EUR {h['price']:.0f}" if h.get("price") is not None else "?"
            ref = (f"EUR {h['expected_price']:.0f}"
                   if h.get("expected_price") is not None else "?")
            wine = (h.get("cuvee") or h.get("title") or "").replace("|", "/")[:60]
            out.append(
                f"| {h.get('classification', 'NOREF')} | {h.get('producer', '')} "
                f"| {wine} | {price} | {ref} | {h.get('shop', '')} "
                f"| {h.get('url', '')} |")
    if sealed:
        out += ["", f"{len(evaluated)} hit(s), on the sealed board."]
    elif len(evaluated) > len(shown):
        out += ["", f"...and {len(evaluated) - len(shown)} more in hits.json."]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")


def _products_cell(row):
    """"2149" or "2149/2200" -- the same comparison the pages cell makes.

    A shop stating a total but no page size (PrestaShop 1.6's "Il y a 2200
    produits.") gets no page fraction, so without this its row carries two
    bare counts and nothing to hold them against.
    """
    total = row.get("products_total")
    return f"{row['products']}/{total}" if total else str(row["products"])


def coverage_table(rows):
    """The table as lines of text, aligned, for the log and the email."""
    if not rows:
        return []
    cells = [[r["shop"], r["platform"], r["status"], r.get("pages", "-"),
              _products_cell(r), str(r["in_stock"]), str(r["sold_out"]),
              str(r["hits"]), ", ".join(r["producers"]) or "-"] for r in rows]
    widths = [max(len(c[i]) for c in [COVERAGE_COLUMNS] + cells)
              for i in range(len(COVERAGE_COLUMNS))]
    # Numbers right, names left: a column of counts is read by comparing them.
    align = [False, False, False, True, True, True, True, True, False]

    def line(values):
        return " | ".join(
            v.rjust(w) if right else v.ljust(w)
            for v, w, right in zip(values, widths, align)
        ).rstrip()

    out = [line(COVERAGE_COLUMNS), "-" * len(line(COVERAGE_COLUMNS))]
    out += [line(c) for c in cells]
    totals = (f"{len(rows)} live shop(s), {sum(r['products'] for r in rows)} "
              f"product(s) read, {sum(r['hits'] for r in rows)} hit(s)")
    truncated = [r["shop"] for r in rows if r["status"] == "TRUNCATED"]
    if truncated:
        totals += (f". TRUNCATED at {', '.join(truncated)} -- their catalogue is "
                   f"bigger than what was read")
    out += ["", totals]
    return out

# Catalogues are paged. Without walking the pages we only ever see the
# newest ~250 products, so a producer sitting deeper in the catalogue
# reads as "not in stock" -- a silent false negative that looks like a
# clean run. MAX_PAGES_PER_SHOP bounds the cost; the crawler's own
# MAX_REQUESTS_PER_RUN budget still applies on top.
SHOPIFY_PAGE_SIZE = 250
WOO_PAGE_SIZE = 100
# A safety net, not the operating limit. What a catalogue actually costs is
# derived from the size it states on its own page one (autoselect.catalogue_size,
# free -- that page is already in hand), so vinnouveau's 118 pages are walked as
# 118 rather than clipped to a round number that reported 480 of its 2827 wines
# as though 480 were the catalogue. This only stops a runaway pager.
MAX_PAGES_PER_SHOP = 150
# A new-arrivals strip is a handful of pages by construction -- it is the
# newest N products, not a catalogue -- so it gets its own small cap rather
# than the net above. Walking it further would be walking the catalogue again
# by a different route, at a page a time.
NEW_ARRIVALS_PAGES = 3
# A shop that answered nothing on the first pass gets exactly one more try,
# after every other shop has been read. The two failures worth retrying are
# transient by definition -- a connection that dropped, or a host the circuit
# breaker gave up on three requests in -- and by the end of a sweep that host
# has been left alone for twenty quiet minutes, which is the pause a rate
# limiter is asking for. Nothing else is retried: a bot challenge, a robots
# refusal, an empty JS storefront and a parse error all say the same thing
# twice. The clock reserve is what keeps the second pass honest: a retry that
# starts four minutes before MAX_RUN_SECONDS cannot finish a catalogue, and an
# unfinished retry is a TRUNCATED row where an accurate failure row was.
RETRY_CLOCK_RESERVE_SECONDS = 240.0
# A shop that *answers* is not a shop that failed, and a refusal deserves its
# own word in the coverage table: reported as "unreachable" it reads as a
# network problem someone could fix, which is how a shop that has closed its
# door to us stays on the list looking like an outage. mesbourgognes answered
# HTTP 403 to every request of a run, which is the sentence demainlesvins said
# before it was removed, and this project answers it by not going there.
REFUSAL_STATUSES = frozenset({401, 403, 405, 407, 451})
# A door that is not there. Nobody closed it, so it is not a refusal and gets
# no refusal note -- but it is just as settled, and a second ask gets the same
# 404.
NOT_THERE_STATUSES = frozenset({404, 410})
# So only a connection that broke (no status at all), a 5xx and a 429 are
# worth another attempt. Derived rather than written out a second time: the
# two sets are read three lines apart in main(), and a status added to one
# literal and not the other is either retried while being printed as "refused
# us" or refused-labelled while being retried.
NO_RETRY_STATUSES = REFUSAL_STATUSES | NOT_THERE_STATUSES
# Rows in the Actions step summary. The page has a 1MB ceiling and this is a
# glance, not the record -- hits.json is still the whole of it.
SUMMARY_ROW_CAP = 300

# ---------------------------------------------------------------------------
# Estates that share a surname with a producer above and are NOT wanted.
# Matched exactly like PRODUCERS and then discarded: a namesake's only job is
# to be the longer alias, so `matched_aliases`' existing rule -- an alias
# contained in another producer's matching alias loses -- routes the bottle
# away from the estate we watch and then drops it entirely.
#
# Defined above PRODUCERS, not below: apply_issue.py locates the end of the
# PRODUCERS dict by the "Shops to check" banner that follows it, so a dict
# sitting in between silently collects every producer the issue form adds --
# as a namesake, which is to say into a list of names that never report.
# tests/test_apply_issue.py caught exactly that on the first run.
#
# This is what a bare surname needs when the surname is genuinely needed.
# "Labet" cannot become "domaine labet": mareehaute writes real Jura cuvees
# as "Chercheurs d'or 2009 Labet". But caves-carriere carries LABET PIERRE
# and LABET FRANCOIS (Beaune and Clos de Vougeot, another family entirely)
# and a "Clos-Vougeot Grand Cru ROUMIER LAURENT 2021" -- Laurent Roumier is
# not Christophe's Domaine Georges Roumier. Every one of those was being
# reported under the wrong producer, and a Bourgogne at EUR 20 scored against
# a Jura reference is a false DEAL, not merely a wrong label.
NAMESAKES = {
    # The Overnoy namesakes earn their place the moment a bare "overnoy" is
    # allowed anywhere (see SHOP_ALIASES). Without a *longer* alias competing
    # for the bottle, the drop rule below has nothing to drop with, and
    # Pupillin's Overnoy-Crinquand would be reported as Pierre Overnoy.
    # "Domaine Overnoy" is deliberately absent: shops write Pierre Overnoy's
    # estate that way too, so a namesake there would silence the real bottle,
    # and a false negative is the one failure this project cannot recover.
    "not-ours: Overnoy-Crinquand": ["overnoy-crinquand", "crinquand"],
    "not-ours: Jean-Louis Overnoy": [
        "jean-louis overnoy", "overnoy jean-louis", "guillaume overnoy",
    ],
    "not-ours: Pierre Labet": ["labet pierre", "pierre labet"],
    "not-ours: Francois Labet": ["labet francois", "francois labet"],
    "not-ours: Laurent Roumier": ["roumier laurent", "laurent roumier"],
    "not-ours: Herve Roumier": ["roumier herve", "herve roumier"],
}

# Aliases trusted at one named shop and nowhere else.
#
# A bare surname is banned from PRODUCERS because it is shared: "overnoy"
# also matches Overnoy-Crinquand and Jean-Louis et Guillaume Overnoy, and the
# bare name once reported all of their bottles as Pupillin's. But a shop can
# make the namesake implausible on its own. winenot lists
# "PACK OVERNOY SAVAGNIN 2018" at EUR 580, in stock, and that title is the
# whole of what the shop says -- no "Pierre", no "Houillon" -- so the estate
# we watch was invisible there while its bottle sat on the shelf.
#
# This is a deliberate trade, not a loosening: the surname is admitted only
# where a human has judged the range, the namesakes above still take a bottle
# away when they match, and the digest row names the alias that fired, which
# is how a misattribution is caught. It is scoped by shop *name*, so it
# cannot leak into probe.py or discover.py, which pass no shop at all --
# neither of them should be deciding a shop is readable on the strength of a
# surname.
#
# Adding to this is a watchlist decision. Weigh the shop's own range first:
# at a Burgundy shop "overnoy" would be a guess, not an inference.
SHOP_ALIASES = {
    "winenot": {
        "Overnoy/Houillon": ["overnoy"],
    },
}

# ---------------------------------------------------------------------------
# Producers to watch for. Each canonical name maps to alias substrings that
# are matched accent- and case-insensitively (see normalize()). A domaine
# known by more than one name (e.g. Overnoy is run by Houillon) lists both.
# ---------------------------------------------------------------------------
PRODUCERS = {
    # Never a bare "overnoy" or "houillon". Both surnames are shared by
    # several unrelated Jura and Savoie estates -- Domaine Overnoy,
    # Overnoy-Crinquand, Overnoy Jean-Louis et Guillaume, Corentin
    # Houillon, Charlotte et Aurelien Houillon, Fimbel-Houillon -- and the
    # bare names reported all of their bottles as Pupillin's. This is the
    # Pierre Overnoy / Emmanuel Houillon estate and nothing else.
    "Overnoy/Houillon": [
        "overnoy-houillon", "overnoy houillon", "houillon-overnoy",
        "pierre overnoy", "overnoy pierre", "emmanuel houillon", "houillon emmanuel",
    ],
    "Ganevat": ["ganevat"],
    "Labet": ["labet"],
    "Domaine des Miroirs/Kagami": ["miroirs", "kagami"],
    "Domaine Calice": ["domaine du calice", "du calice", "loic calice", "calice"],
    "Thomas Popy": ["thomas popy", "popy"],
    "Roumier": ["roumier"],
    # Both orders. leszinzinsduvin's grower index files her as "Fahrenkrug
    # Alice", and a two-word alias is matched as a phrase, so the reversed
    # form matched nothing and she was reported "found nowhere" while the
    # shop had a page for her all along. Not a bare "fahrenkrug": the same
    # index carries 395 growers and a surname alone is how a namesake gets
    # reported as the wrong estate.
    "Alice Fahrenkrug": ["alice fahrenkrug", "fahrenkrug alice"],
    # Not a bare "brochet": Emmanuel Brochet is a different
    # Champagne grower, and mareehaute stocks him -- the bare
    # surname reported his bottles as this producer.
    "Jules Brochet": ["jules brochet"],
    "Bruyere Houillon": ["bruyere houillon", "bruyere-houillon"],
    "Allante et Boulanger": ["allante et boulanger", "allante boulanger", "allante"],
    "Domaine des Murmures": ["domaine des murmures", "murmures"],
    "Tom Gauditiabois": ["tom gauditiabois", "gauditiabois"],
    "Richard Leroy": ["richard leroy", "leroy richard"],
    "Lattard": ["lattard"],
    # Both spellings. leszinzinsduvin's own grower page writes "Romain Lowson
    # et Ariane Stern", so watching only the "Lawson" spelling matched
    # nothing anywhere and reported him missing from every shop -- which
    # reads as an alias typo and was one, just not ours.
    "Romain Lawson": ["romain lawson", "romain lowson"],
    "Antoine Robles": ["robles"],
    "William Kelley": ["william kelley"],
    "Gilbert Gillet": ["gilbert gillet"],
    "Bernard Bonin": ["bernard bonin"],
}

# ---------------------------------------------------------------------------
# Shops to check. platform is one of "shopify", "woocommerce", "html".
# Shopify shops are queried via /products.json, WooCommerce via the Store
# API, and only shops that support neither fall back to "html" with CSS
# selectors. See CLAUDE.md and the shop-adapter agent before adding a shop.
#
# Every entry needs "verified": True before main() will actually query it.
# A shop with "verified": False is skipped at run time with a log line --
# this is the case for a fixture built from a guess (platform assumed, or
# selectors invented) rather than a real saved response. Flip it to True
# only after shop-adapter has confirmed real markup/JSON and replaced the
# fixture with an actual saved response. Never flip it by hand without that.
# ---------------------------------------------------------------------------
SHOPS = [
    # Worked examples (fixtures in tests/fixtures/) showing each adapter
    # shape. Placeholder domains -- not real shops, not meant to run live.
    {
        "name": "example-shopify-shop",
        "platform": "shopify",
        "url": "https://example-shopify-shop.example.com",
        "verified": False,
    },
    {
        "name": "example-woo-shop",
        "platform": "woocommerce",
        "url": "https://example-woo-shop.example.com",
        "verified": False,
    },
    {
        "name": "example-html-shop",
        "platform": "html",
        "url": "https://example-html-shop.example.com/catalog",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": False,
    },

    # --- Real shops ----------------------------------------------------
    # verified: True means probe.py --apply fetched and parsed this shop's
    # real catalogue, saved it as the fixture, and set the platform from
    # what was actually observed. Those shops are fetched on every run.
    #
    # verified: False means the opposite -- the entry came from research,
    # its platform/selectors are guesses, and main() skips it entirely.
    # Re-run Probe Shops with apply to promote one; see its fixture and the
    # probe report for why it hasn't been promoted yet.
    {
        # Hand-rolled PHP: no products.json, no Store API. Product pages are
        # /vin-<id>-<region>_<colour>__<cuvee>_<vintage>_<producer>.html, and
        # two pages are needed to reach them. The landing page lists the
        # newest arrivals and is the only crawlable listing the shop has --
        # /vins.php was recorded as the catalogue but is a nav shell with no
        # wine link on it at all -- while /domaines.php is the grower index
        # the watched producers are reached through. Reading either alone
        # loses the other half, so the landing page is the catalogue and the
        # index is declared separately. Selectors below are the generic
        # placeholders and are expected to miss; autoselect reads the listing.
        #
        # Its card text never states stock. "Produit epuise" ships inside
        # every card and is revealed with CSS -- 4 cards, 4 of those
        # messages, 2 buyable, in one captured page -- so stock is read from
        # the markup alone (`stock_from_markup`): `novelties__cart
        # -outOfStock` with an empty quantity select and a disabled button.
        #
        # The landing page is also where a release appears (its cards are
        # literally `novelties__card`), and it is the catalogue, so
        # `new_arrivals` is the empty path: the same page, re-read fresh.
        # That is the point rather than a duplicate -- a 6h cached copy of
        # this shop's one listing is how a drop goes unseen -- and it is what
        # gives the shop a hot surface, which it had none of.
        "name": "leszinzinsduvin",
        "platform": "html",
        "url": "https://www.leszinzinsduvin.com",
        "producer_index": "domaines.php",
        "new_arrivals": "",
        "stock_from_markup": True,
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
    {
        # Its region categories (/12-alsace, /19-jura, ...) carry no products:
        # 456KB of HTML with 21 prices and five product links, so the grid is
        # rendered client-side. The routes that do parse are its colour and
        # type filters (pm_advancedsearch4 SEO pages), and its own menu
        # publishes the *union* of the six as one filter -- 1236 wines over
        # 103 pages, where walking the six separately read 1229 over 105:
        # seven wines carry two colours and the URL dedupe dropped them, and
        # the count could only ever be compared against a sum we computed
        # ourselves, so the coverage row could state no fraction. One
        # catalogue states its own size, so it can. Spirits, whiskies and BIB
        # sit outside it, which is what we want.
        "name": "winenot",
        "platform": "html",
        "url": "https://winenot.fr",
        "catalog_path": "s/35/blanc-rouge-rose-vin-effervescent-vin-moelleux-vin-mute",
        # That catalogue is a union of six values of the shop's own
        # "Couleur / Type" facet, and a pack of six bottles has no colour, so
        # every pack winenot sells sits outside the 1215 products it states.
        # Captured 2026-09-15 in one probe run: 0 occurrences of "pack" in the
        # catalogue, 15 on /nouveaux-produits. PACK LABET LA REINE (quantity 1,
        # add-to-cart enabled) and PACK OVERNOY SAVAGNIN 2018 at EUR 580 were
        # both in stock, both matched their producer, and neither was ever
        # fetched.
        "new_arrivals": "nouveaux-produits",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
    {
        # Marée Haute, Saint-Pierre d'Oléron. Indexed URLs are
        # /fr-eu/pages/..., /en/collections/tous-nos-vins -- locale prefix
        # plus /collections/, which is Shopify's own shape. Still a guess
        # until the probe fetches it.
                # /products.json in full: 16 page(s) at SHOPIFY_PAGE_SIZE, measured 2026-11-13.
        "hot_pages": 16,
        "name": "mareehaute",
        "platform": "shopify",
        "url": "https://www.mareehaute.vin",
        "verified": True,
    },
    {
        "name": "vinnouveau",
        "platform": "html",
        "url": "https://vinnouveau.fr",
        "catalog_path": "12-vins-francais",
        # Its /nouveaux-produits is linked from every page and is empty: the
        # shop serves "Sorry for the inconvenience" there, so sweeping it read
        # nothing under a clean row. Its catalogue states its own size, which
        # is the sweep instead. Checked by hand 2026-12-27.
        "hot": "stated_total",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
    {
        # Platform guess is more confident here: indexed URLs follow
        # Shopify conventions (/en/collections, /en/products/<handle>,
        # /en/cart, /password). Still unverified -- see fixture notes.
                # /products.json in full: 1 page(s) at SHOPIFY_PAGE_SIZE, measured 2026-11-13.
        "hot_pages": 1,
        "name": "levinnaturel",
        "platform": "shopify",
        "url": "https://levinnaturel.com",
        "verified": True,
    },
    {
                # /products.json in full: 6 page(s) at SHOPIFY_PAGE_SIZE, measured 2026-11-13.
        "hot_pages": 6,
        "name": "lacavedespapilles",
        "platform": "shopify",
        "url": "https://www.lacavedespapilles.com",
        "verified": True,
    },
    {
                # Swept whole: 8 pages, 374 products.
        "hot": "catalogue",
        "hot_pages": 8,
        "name": "cavepurjus",
        "platform": "html",
        "url": "https://www.cavepurjus.com",
        "catalog_path": "tous-nos-vins",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
    {
                # Swept whole: its catalogue is one PDF holding 875 wines, so the
        # sweep costs the index page plus the document.
        "hot": "catalogue",
        "hot_pages": 2,
        "name": "purewijnen",
        "platform": "html",
        "url": "https://www.purewijnen.be",
        "catalog_path": "nl/wijnkaart",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
    {
                # /products.json in full: 3 page(s) at SHOPIFY_PAGE_SIZE, measured 2026-11-13.
        "hot_pages": 3,
        "name": "zuiverwijnen",
        "platform": "shopify",
        "url": "https://zuiverwijnen.nl",
        "verified": True,
    },
    {
                # /products.json in full: 4 page(s) at SHOPIFY_PAGE_SIZE, measured 2026-11-13.
        "hot_pages": 4,
        "name": "lavinoterie",
        "platform": "shopify",
        "url": "https://lavinoterie.fr",
        "verified": True,
    },
    {
        "name": "pangee",
        "platform": "html",
        "url": "https://la-pangee.com/fr",
        # One catalogue, and the strip read separately. The list carried
        # /nouveaux-produits twice -- once absolute, once relative, both
        # resolving to the same 111 products over 4 pages, so every run spent
        # 8 pages reading it twice -- and 28-beaujolais, which all four paths
        # together showed to be a subset: 25-vins states 801 on its own and
        # the union of the four deduplicated to 805, where a disjoint
        # beaujolais would have made it 844. The strip belongs on
        # `new_arrivals`, where it is walked once, read fresh rather than from
        # the 6h cache, and counted when it holds a wine the catalogue misses.
        "catalog_paths": ["25-vins"],
        "new_arrivals": "nouveaux-produits",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
    # Private sales of artisan-grower wines, Issy-les-Moulineaux. Its own
    # URLs (/content/5-notre-concept) are PrestaShop-shaped, but the
    # platform is the probe's to determine, not mine.
    # PrestaShop 1.7, and the one shop here that shows a guest the wine but
    # not the price: 33 of 34 cards carry "Vous devez etre connecte pour voir
    # le prix" instead of a figure. autoselect cannot read it -- it finds a
    # card *by* its price -- so this is the documented exception where
    # hand-written selectors are earned. The price is public one click away,
    # on the product page, which `_price_from_detail_pages` opens only for
    # producers we watch.
    # Nuits-Saint-Georges, 4000+ references, Burgundy-led -- the first shop
    # on this list where Roumier is a plausible find rather than a hope.
    # Its landing page and its category pages both parse to nothing --
    # 487KB, 20 currency-adjacent prices, 10 price cells, no repeated priced
    # structure autoselect can see, because the markup nests (99 <article>
    # opens against 10 closes, and lxml nests them exactly as the HTML5 spec
    # says to). So the shop is read through its producer index instead. That
    # is a real index: the grower pages state real catalogues (Ganevat's says
    # 68 wines over 4 pages) but the grid on them is as unreadable as the
    # rest, and until the facet filter existed the one "product" each page
    # yielded was PrestaShop's price slider. Expect DRIFT here, and a note in
    # the digest, until someone writes selectors for it -- that is the honest
    # state, and it is better than the eight false DEALs it replaced.
    {
                # Swept whole: its entire catalogue is one page (12 products as of
        # 2026-11-13), so a sweep and a full pass read the same thing and
        # there is nothing cheaper to invent.
        "hot": "catalogue",
        "hot_pages": 1,
        "name": "cavescarriere",
        "platform": "html",
        "url": "https://caves-carriere.fr",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
    # Paris 14e, natural wine since 2006, ~1000 references. Its own domain is
    # a shopfront with nothing to read -- the webshop is hosted on Hiboutik, a
    # French point-of-sale SaaS, at mifuguemiraisin.hiboutik.com/shop. Probing
    # the main domain found nothing for exactly that reason.
    {
        "name": "mifuguemiraisin",
        "platform": "html",
        "url": "https://mifuguemiraisin.hiboutik.com",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": False,
    },
    # Biarritz, ~1000 references, ships internationally. Reported to keep its
    # range in a frequently-updated document rather than a webshop -- the same
    # shape as purewijnen, which `_fetch_via_pdf_list` already reads. No path
    # is recorded here: the page that links the list is what the probe finds
    # and records, and the file's own URL changes with every new edition, so
    # `find_pdf_link` rediscovers it on each run.
    {
                # Swept whole: 12 requests for an 84-page PDF of 1546 rows.
        "hot": "catalogue",
        "hot_pages": 12,
        "name": "wineshopbiarritz",
        "platform": "html",
        "url": "https://www.wineshop-biarritz.fr",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
    # 25 years of natural and craft wine, 200+ growers, sold from its own
    # platform rather than a shop package: wines live at /en/wine/<id>, the
    # catalogue at /en/wines, and there is a /en/wineries grower index --
    # which is the way in if the catalogue turns out not to be readable. No
    # path is recorded here; the probe reads the menu and records what
    # actually parsed, because a guessed path confirms itself on every
    # re-probe.
    {
        "name": "cuvee3000",
        "platform": "html",
        "url": "https://cuvee3000.com",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": False,
    },
    {
                # Swept whole: one page, 19 products.
        "hot": "catalogue",
        "hot_pages": 1,
        "name": "lacaveduchateau",
        "platform": "html",
        "url": "https://www.lacaveduchateau.com",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
    {
        # Moved from PrestaShop to WooCommerce, which 404ed every path this
        # entry had. Read through the Store API since 2026-12-27.
        #
        # Swept whole: its feed is not in any order that puts a release
        # first, and all of it is a dozen pages.
        "hot": "catalogue",
        "hot_pages": 12,
        "name": "mesbourgognes",
        "platform": "woocommerce",
        "url": "https://mesbourgognesbeaune.com",
        # Every wine is listed twice; see _drop_mirrored.
        "mirror_path": "/en/",
        # Its loyalty club gets first call on the rarest bottles, the Roumiers
        # among them. The feed says they can be bought; only this tag differs.
        "members_tag": "club-premium",
        "verified": True,
    },
    {
                # Too big to sweep (79 pages), but its Wix island states
        # `"totalCount"` beside the twelve records it lists -- measured at
        # 894, 894, 923 across ten days while the page bytes churned on
        # every fetch.
        "hot": "stated_total",
        "name": "feralart",
        "platform": "html",
        "url": "https://www.feralartetvin.com",
        "catalog_paths": ["shop", "champagne", "auction-wines"],
        # One catalogue, not four. /shop's island states `totalCount: 923`
        # beside an `allProductsCategoryId`, so it is the union -- /things,
        # /champagne and /auction-wines are its category filters, and
        # configuring them as `catalog_paths` would read slices of a whole we
        # already have. This is the winenot lesson: look for the union before
        # configuring a list. It is recorded so the probe reaches the island
        # page rather than guessing its way to /champagne-casanova, which is
        # what left this shop reading "zero products found" on every path
        # that answered.
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
    {
        "name": "weinfurore",
        "platform": "html",
        "url": "https://www.weinfurore.de",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": False,
    },
    {
                # Too big to sweep (45 pages), but its PrestaShop 1.6 category
        # heading states `Il y a 2200 produits.`, so one request asks
        # whether anything changed at all.
        "hot": "stated_total",
        "name": "oenovinia",
        "platform": "html",
        "url": "https://www.oenovinia.com",
        "catalog_path": "205-tous-les-vins",
        "item_selector": "div.product",
        "title_selector": "h2.product-title",
        "price_selector": "span.price",
        "verified": True,
    },
]


class EmptyResponseError(Exception):
    """Raised when an HTML shop returns empty/near-empty markup, usually a JS-rendered storefront."""


class UnreadableDocumentError(Exception):
    """A shop's catalogue document arrived but could not be read.

    A scanned wine list extracts to empty pages, and "no entries" from a
    document is indistinguishable from "this shop stocks nothing" unless it is
    raised as the failure it is.
    """


# Accent-folding lives in textnorm so the four modules that compare text
# cannot drift apart; see textnorm.py for why matching needs a second rule.
normalize = textnorm.strip_accents
match_key = textnorm.match_key


def match_producers(text, shop=None):
    """Return the canonical producer names whose aliases appear in text.

    When one match's alias sits inside another's, only the longer one
    counts. Two producers legitimately share a surname -- "houillon"
    (Overnoy/Houillon) is a substring of "bruyere houillon" -- and without
    this every Bruyere-Houillon bottle would be reported twice, once under
    the wrong estate.
    """
    return list(matched_aliases(text, shop))


# match_key on an alias is a pure function of a short, fixed string, and the
# matcher asked for the same 52 answers again on every one of the 14773
# listings a cold pass reads -- three quarters of a million normalisations for
# fifty-two distinct results. Memoised per alias string rather than at import,
# so a test that patches PRODUCERS, or apply_issue adding one, needs no
# invalidation: a new string is simply a new entry.
_ALIAS_KEYS = {}


def alias_key(alias):
    key = _ALIAS_KEYS.get(alias)
    if key is None:
        key = _ALIAS_KEYS[alias] = match_key(alias)
    return key


def matched_aliases(text, shop=None):
    """{producer: the alias that matched} -- the same rule, but keeping the
    alias instead of discarding it.

    `shop` admits that shop's entries from SHOP_ALIASES and nothing else.
    Passing none is the safe default and is what probe.py and discover.py
    do: a surname trusted because of a shop's range says nothing about
    whether a *candidate* shop can be read.

    A digest row that names the alias carries its own diagnosis: three
    estates were reported under the wrong producer this month, each caught
    only by someone recognising the name and opening the shop.

    Both sides go through `match_key`, so the separator a shop happens to
    choose is not part of the comparison: one alias `bruyere houillon`
    covers "Bruyère-Houillon", "Bruyere Houillon" and "Renaud
    Bruyère–Houillon", and `allante et boulanger` covers "Allanté &
    Boulanger". The longest-alias rule still decides between estates that
    share a surname, so widening the separators does not widen who matches.
    """
    norm = match_key(text)
    pool = {**PRODUCERS, **NAMESAKES}
    for canonical, extra in (SHOP_ALIASES.get(shop) or {}).items():
        # A new list every call: PRODUCERS must not grow an alias because
        # one shop was read.
        pool[canonical] = list(pool.get(canonical, ())) + list(extra)
    matched = {}
    for canonical, aliases in pool.items():
        hits = [k for k in map(alias_key, aliases) if k in norm]
        if hits:
            matched[canonical] = max(hits, key=len)

    return {
        canonical: alias for canonical, alias in matched.items()
        # A namesake competes for the bottle and then takes it away with it:
        # it is here to be the longer alias, never to be reported.
        if canonical not in NAMESAKES
        and not any(other is not alias and alias in other for other in matched.values())
    }


# --- alias near-misses --------------------------------------------------------
#
# "Watched but found nowhere" is true and unhelpful: it cannot say whether
# the alias is wrong or the wine is simply not sold anywhere we look. A
# token one edit away from a watched alias is the cheapest available
# evidence for the first case -- and it is free, because the text was
# already in memory.
#
# Short words are one edit from everything, and French wine vocabulary is
# dense at six letters: "pierre", "calice", "kagami" each sit one edit from
# words the trade uses in earnest ("pierres", "malice", "kagame"). Seven is
# where the hint stops guessing.
NEAR_MISS_MIN_LEN = 7
NEAR_MISS_MAX_REPORTED = 5


def alias_tokens(producers=None):
    """The long, distinctive words of every watched alias."""
    tokens = set()
    for aliases in (producers if producers is not None else PRODUCERS).values():
        for alias in aliases:
            tokens |= {t for t in match_key(alias).split() if len(t) >= NEAR_MISS_MIN_LEN}
    return tokens


def alias_length_index(producers=None):
    """{first letter: lengths of alias tokens starting with it}.

    Built once per shop, not once per listing: a shop can parse thousands of
    products and this depends only on the roster.
    """
    by_first = {}
    for token in alias_tokens(producers):
        by_first.setdefault(token[0], set()).add(len(token))
    return by_first


def near_miss_candidates(text, by_first=None):
    """The words in `text` worth keeping for a later near-miss check.

    Filtered at collection rather than after the run: a token can only be
    one edit from an alias token if it starts with the same letter and its
    length is within one. That turns a shop's whole catalogue into a handful
    of words.
    """
    by_first = alias_length_index() if by_first is None else by_first
    if not by_first:
        return set()
    keep = set()
    for word in match_key(text).split():
        # One below the target floor: a single deletion from a seven-letter
        # alias token leaves six letters, and that is exactly the kind of
        # typo worth catching.
        if len(word) < NEAR_MISS_MIN_LEN - 1:
            continue
        for length in by_first.get(word[0], ()):
            if abs(length - len(word)) <= 1:
                keep.add(word)
                break
    return keep


def _one_edit_apart(a, b):
    """True when a single insertion, deletion or substitution turns a into b."""
    if a == b:
        return False
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    shorter, longer = (a, b) if len(a) < len(b) else (b, a)
    for i in range(len(longer)):
        if longer[:i] + longer[i + 1:] == shorter:
            return True
    return False


def _is_plural_of(word, target):
    return word == target + "s" or target == word + "s"


def near_misses(unseen, corpus, producers=None):
    """Suspicions, not findings: `Producer: 'spelling' at shop`.

    Only for producers that matched nothing at all -- for anyone who did
    match, a near-miss is just another wine on the same page.

    Three filters keep it from firing on ordinary words, all three learned
    from live runs that offered `Overnoy/Houillon: 'pierres'`,
    `'pierra'`, `'pierro'` and `Domaine Calice: 'malice'` -- because
    "pierre overnoy" carries a first name and "calice" is a French word
    before it is an estate. The corpus answers both ends of that:

    - a **candidate** at more than one shop is vocabulary, not a
      misspelling. A typo of a rare grower lives at the shop that made it.
    - a **target** the trade itself uses at more than one shop is not worth
      hunting typos of, however distinctive it looks in a producer's name.
    - a plural is not a typo.
    """
    catalogue = producers if producers is not None else PRODUCERS
    shops_per_word = {}
    for shop, words in corpus.items():
        for word in words:
            shops_per_word.setdefault(word, set()).add(shop)

    def common(word):
        return len(shops_per_word.get(word, ())) > 1

    reported = []
    for producer in unseen:
        targets = {t for alias in catalogue.get(producer, [])
                   for t in match_key(alias).split()
                   if len(t) >= NEAR_MISS_MIN_LEN and not common(t)}
        for shop in sorted(corpus):
            for word in sorted(corpus[shop]):
                if common(word):
                    continue
                if any(_one_edit_apart(word, t) and not _is_plural_of(word, t)
                       for t in targets):
                    reported.append(f"{producer}: '{word}' at {shop}")
                    break
    return reported[:NEAR_MISS_MAX_REPORTED]


# Matches a number only when a currency marker is directly adjacent, so a
# bare 4-digit vintage year (e.g. "2018") is never mistaken for a price.
#
# The number-then-marker branch carries three guards, all of them scars:
#
#  - `(?<![\d.,])` so the tail of a longer number is not read as a price of
#    its own. Without it, rejecting "2022 €" would just re-match "022 €".
#  - `(?!(?:19|20)\d{2}(?![.,]\d))` so a vintage immediately followed by the
#    *next* number's currency symbol is not read as that number's price.
#    "Ganevat Poulprix 2022 €45,00" parsed as 2022.0, and only French shops
#    (which write "45,00 €", number first) kept it from ever firing. A
#    price-shaped vintage with decimals -- "2018,50 €" -- is still a price,
#    which is why the guard looks past a decimal part.
#  - a lookahead rather than a consuming group for the marker, so the symbol
#    stays available to the symbol-first branch. Consuming it meant that
#    skipping "2022 €" also swallowed the € belonging to "45,00", and the
#    real price went unread.
#
# A genuine EUR 2018 bottle written "2018 €" is lost to this. That is the
# trade this codebase makes everywhere: no number beats a confident wrong one.
#
# Thousands separators are part of the number, not a boundary. Written
# `1 600,00 €` with a non-breaking space -- which is how PrestaShop renders
# every four-figure price, and pangee really does list a Selosse pack that
# way -- the old pattern started matching at the `600` and recorded a
# EUR 1600 bottle as **EUR 600**. The error only ever points downwards, which
# is to say towards DEAL, and it lands on the dearest bottles in the
# watchlist: the Roumier crus, the Overnoy magnums, Vignes de Mon Pere. Worse
# than the one wrong verdict, that number entered observations.json and was
# every other shop's reference for 180 days.
GROUPED = r"\d{1,3}(?:[\s\u00a0\u202f.,]\d{3})+(?:[.,]\d{2})?"
PLAIN = r"\d{1,4}(?:[.,]\d{2})?"
PRICE_PATTERN = re.compile(
    rf"(?:[€$£]\s?({GROUPED}|{PLAIN}))"
    rf"|(?:(?<![\d.,])(?!(?:19|20)\d{{2}}(?![.,]\d))"
    rf"({GROUPED}|{PLAIN})\s?(?=€|EUR|USD|\$))",
    re.IGNORECASE,
)
# The lowest genuine price across every committed fixture is EUR 7.20, and
# pdflist has enforced a floor for exactly this reason since it was written.
# A sub-EUR-4 "bottle" is a parse artefact -- `€1 250,00` read as 1.00 --
# and a 1.00 reference makes every honest listing of that wine a HIGH.
MIN_CREDIBLE_PRICE = 4.0


def positive_price(value):
    """A zero is not a price.

    Cart widgets ("Voir mon panier -- 0,00 EUR"), gift cards and "price on
    request" placeholders all carry a currency-adjacent zero, and zero sits
    below every reference there will ever be, so such a row scores DEAL for
    ever. One live dry run put exactly that in the digest.
    """
    return value if value and value >= MIN_CREDIBLE_PRICE else None


def parse_price(text):
    match = PRICE_PATTERN.search(text or "")
    if not match:
        return None
    raw = match.group(1) or match.group(2)
    # Strip the grouping separators, then treat the last comma as the decimal
    # point: "1 600,00" is one thousand six hundred, and "1.250,00" groups
    # with a dot the way half of Europe writes it.
    raw = re.sub(r"[\s\u00a0\u202f]", "", raw)
    # Whichever of "." and "," comes last is the decimal point and the other
    # one groups. "1.250,00" is how half of Europe writes it and "12,600.00" is
    # how the anglophone half does, and the two are mirror images -- so reading
    # the comma as the decimal point unconditionally turned EUR 12,600.00 into
    # **12.60**, three orders of magnitude low, which is below every reference
    # there will ever be and therefore a permanent DEAL. That is the same
    # direction as the thousands-separator bug above and the same cause: a
    # separator read as something it is not.
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        # A comma alone: a three-digit tail is a thousands group ("12,600"),
        # and two digits is a decimal ("12,60"). Nothing writes a price to
        # three decimal places, so the tail length settles it.
        raw = (raw.replace(",", "") if re.search(r",\d{3}$", raw)
               else raw.replace(",", "."))
    elif raw.count(".") > 1 or re.search(r"\.\d{3}$", raw):
        raw = raw.replace(".", "")
    return positive_price(float(raw))


def _paged(shop, crawler_client, url, params_for_page, page_size, extract,
           max_age=None):
    """Walk a paged catalogue until it's exhausted, a short page arrives, or
    a limit is hit. Returns whatever was collected -- a partial catalogue is
    still real data, but truncation is logged loudly because it can turn a
    genuine hit into a silent miss."""
    items, truncated, fetched = [], False, 0
    for page in range(1, MAX_PAGES_PER_SHOP + 1):
        try:
            resp = crawler_client.get(url, params=params_for_page(page),
                                      max_age=max_age)
            fetched += 1
            resp.raise_for_status()
        except crawler.BudgetExceeded:
            print(
                f"[{shop['name']}] request budget exhausted after page {page - 1}; "
                f"catalogue TRUNCATED, later pages not checked"
            )
            truncated = True
            break
        except crawler.FetchError as e:
            # The same rule the HTML walk uses, for the same reason: page 1
            # failing is the shop failing and re-raises with its own word,
            # while a later page failing keeps what was already read.
            # raise_for_status moved inside the try to get it -- it sat below
            # this block, so a 500 on page 3 of a Shopify catalogue discarded
            # pages 1 and 2 on its way out, and a breaker tripping mid-walk
            # did the same. A JSON catalogue ends by answering an empty or
            # short page (handled below), so reaching here is always the walk
            # stopping early, which is what TRUNCATED says.
            if page == 1:
                raise
            print(f"[{shop['name']}] page {page} stopped the walk "
                  f"({type(e).__name__}: {e}); keeping the {page - 1} page(s) "
                  f"already read, catalogue TRUNCATED")
            truncated = True
            break
        records = extract(resp.json())
        if not records:
            break
        items.extend(records)
        if len(records) < page_size:
            break
    else:
        print(
            f"[{shop['name']}] hit MAX_PAGES_PER_SHOP ({MAX_PAGES_PER_SHOP}); "
            f"catalogue TRUNCATED, later pages not checked"
        )
        truncated = True
    return ParsedItems(items, truncated=truncated, pages_read=fetched)


def in_stock(explicit, text):
    """Whether a listing can actually be bought.

    False only when the shop says so. An unknown stock state is not a
    reason to hide a wine -- the platform APIs are authoritative when they
    answer, and the text is a backstop for shops that only say "epuise" in
    the title.
    """
    if explicit is False:
        return False
    return not autoselect.is_out_of_stock(text)


def _checkout_link(base, variants):
    """Shopify's own link that opens checkout with one bottle in it.

    Only for the variant whose price is reported, and only when the shop says
    it can be bought: a link that opens checkout on another size, or on
    nothing, costs the minute it was meant to save.
    """
    first = variants[0] if variants else {}
    if first.get("available") is True and str(first.get("id") or "").isdigit():
        return f"{base}/cart/{first['id']}:1"
    return None


def fetch_shopify(shop, crawler_client, max_age=None):
    base = shop["url"].rstrip("/")

    def parse_page(payload):
        products = payload.get("products", [])
        parsed = []
        for product in products:
            title = product.get("title", "")
            text = f"{title} {product.get('vendor', '')} {product.get('body_html', '')}"
            price = None
            variants = product.get("variants") or []
            variant_title = ""
            if variants:
                if variants[0].get("price"):
                    price = positive_price(float(variants[0]["price"]))
                variant_title = variants[0].get("title", "") or ""
            # Shopify reports availability per variant; one buyable format
            # is enough. Absent the field entirely, assume nothing.
            stated = (any(v.get("available") for v in variants)
                      if any("available" in v for v in variants) else None)
            parsed.append({
                "text": text,
                "title": title,
                "price": price,
                "url": f"{base}/products/{product.get('handle', '')}",
                "variant_title": variant_title,
                "in_stock": in_stock(stated, f"{title} {variant_title}"),
                "buy_url": _checkout_link(base, variants),
                # The shop states when it put this on the shelf, in a payload
                # we were already fetching and already throwing away. For an
                # allocated grower that is the whole decision: a bottle listed
                # four minutes ago and one listed last month were rendered
                # byte-identically. `published_at` is when it went on sale and
                # `created_at` when the record was made, so the first is the
                # answer and the second only a fallback. No HTML shop states
                # anything comparable, so this is absent there rather than
                # guessed -- see notify._listed_age.
                "listed_at": (product.get("published_at")
                              or product.get("created_at")),
            })
        return parsed

    return _paged(
        shop, crawler_client,
        f"{base}/products.json",
        lambda page: {"limit": SHOPIFY_PAGE_SIZE, "page": page},
        SHOPIFY_PAGE_SIZE,
        parse_page,
        max_age=max_age,
    )


def _drop_mirrored(items, mirror_path):
    """One listing per bottle at a shop that publishes itself in two languages.

    mesbourgognes answers its feed with every wine twice, `/vins/...` and
    `/en/vins/...`, as consecutive ids at one price: 124 of the 127 English
    records captured on 2026-12-27 had their French original beside them, and
    the other three sat on a page boundary.

    The two copies keep *separate* stock counts -- one bottle read "1 left" in
    English and sold out in French, another the reverse -- so neither language
    can simply be ignored. The copy that can be bought is kept, the original
    when both can. A copy whose original is not found is kept as well: showing
    a wine twice is a nuisance, and losing one is not recoverable.
    """
    by_id = {i["id"]: i for i in items}
    dropped = set()
    for copy in items:
        if mirror_path not in urlparse(copy["url"]).path:
            continue
        original = by_id.get((copy["id"] or 0) - 1)
        if (original is None or original["price"] != copy["price"]
                or mirror_path in urlparse(original["url"]).path):
            continue
        keep_copy = copy["in_stock"] and not original["in_stock"]
        dropped.add(original["id"] if keep_copy else copy["id"])
    return [i for i in items if i["id"] not in dropped]


def fetch_woocommerce(shop, crawler_client, max_age=None):
    base = shop["url"].rstrip("/")

    def parse_page(payload):
        parsed = []
        for product in payload:
            # The feed escapes its names: "C&ocirc;te d&rsquo;Or".
            name = unescape(product.get("name", ""))
            brands = " ".join(unescape(b.get("name", ""))
                              for b in product.get("brands") or [])
            if brands:
                # The grower is stated in a field of its own, so read that and
                # not the blurb: a Burgundy shop's blurbs name other growers
                # all day ("trained at Roumier"), and the name alone is often
                # just "Chambolle Musigny 2024".
                title = f"{name} - {brands}"
                text = title
            else:
                title = name
                text = (f"{name} {product.get('short_description', '')} "
                        f"{product.get('description', '')}")
            # Listed, priced and stated buyable, and sold to nobody who is not
            # in the shop's club. Still worth hearing about, and said out loud
            # in the title, which is what every page and email shows.
            club = shop.get("members_tag")
            if club and any(t.get("slug", "").startswith(club)
                            for t in product.get("tags") or []):
                title += " (club members only)"
            price = None
            prices = product.get("prices") or {}
            raw_price = prices.get("price")
            if raw_price:
                minor_unit = int(prices.get("currency_minor_unit", 2))
                price = positive_price(int(raw_price) / (10 ** minor_unit))
            parsed.append({
                "id": product.get("id"),
                "text": text,
                "title": title,
                "price": price,
                "url": product.get("permalink", shop["url"]),
                "variant_title": "",
                "in_stock": in_stock(product.get("is_in_stock"), name),
            })
        return parsed

    items = _paged(
        shop, crawler_client,
        f"{base}/wp-json/wc/store/v1/products",
        lambda page: {"per_page": WOO_PAGE_SIZE, "page": page},
        WOO_PAGE_SIZE,
        parse_page,
        max_age=max_age,
    )
    if shop.get("mirror_path"):
        items[:] = _drop_mirrored(items, shop["mirror_path"])
    for item in items:
        del item["id"]
    return items


def _parse_html_page(shop, html, page_url, min_blocks=None):
    """Configured selectors first, auto-detection when they find nothing.

    The selectors in SHOPS are generic guesses for every shop that has not
    been probed, so on a real site they usually match zero elements.
    Falling back to autoselect turns that from "shop needs hand-written
    selectors" into a working adapter, and a shop whose markup later
    changes degrades to auto-detection instead of silently reporting an
    empty catalogue.
    """
    soup = BeautifulSoup(html, "html.parser")
    items = []
    for node in soup.select(shop["item_selector"]):
        title_node = node.select_one(shop["title_selector"])
        price_node = node.select_one(shop["price_selector"])
        title = title_node.get_text(strip=True) if title_node else ""
        price = parse_price(price_node.get_text(strip=True) if price_node else "")
        link_node = node.select_one("a[href]")
        url = urljoin(page_url, link_node["href"]) if link_node else page_url
        items.append({
            "text": f"{title} {node.get_text(' ', strip=True)}",
            "title": title,
            "price": price,
            "url": url,
            "variant_title": "",
            # Only ever to state "gone": silence from a theme is not a promise
            # that a bottle is on the shelf, which is why this can set False
            # and never True.
            **({"in_stock": False}
               if autoselect._marked_sold_out(
                   node, deep=shop.get("stock_from_markup", False))
               else {}),
        })
    if items:
        return items, "selectors"

    return autoselect.find_products(
        html, page_url, PRICE_PATTERN, parse_price, min_blocks=min_blocks,
        stock_from_markup=shop.get("stock_from_markup", False)), "auto"


# How many product pages one run will open to price a listing that hid its
# price. This is bounded by *matches*, not by catalogue size: across
# demainlesvins' captured pages 4 of 432 titles were producers we watch, so a
# thousand-bottle catalogue costs about ten requests. The cap is the net for a
# page that matches far more than expected.
MAX_DETAIL_FETCHES = 25

# PrestaShop 1.7 states the price on the product page twice: an Open Graph
# meta, and a JSON island on the add-to-cart form. Both are public here --
# `show_price` is "1" -- even though the *card* refuses it ("Vous devez etre
# connecte pour voir le prix", on 33 of 34 cards). The JSON is preferred
# because it also carries `quantity`, which is the only stock statement this
# shop makes on a detail page.
PRODUCT_JSON_ATTR = "data-product"
OG_PRICE = {"property": "product:price:amount"}


def detail_price(html):
    """(price, in_stock) from a product page, or (None, None).

    Note why the whole-page price regex cannot find this: the euro is
    JSON-escaped inside an HTML attribute (`"37,50\\u00a0\\u20ac"`), so the
    raw markup holds not one currency marker and `PRICE_PATTERN` reads zero
    prices on a page that plainly has one. Parsing the attribute unescapes it
    and `parse_price` then works unmodified.
    """
    soup = BeautifulSoup(html, "html.parser")
    node = soup.find(attrs={PRODUCT_JSON_ATTR: True})
    if node:
        try:
            data = json.loads(node[PRODUCT_JSON_ATTR])
        except (ValueError, TypeError):
            data = {}
        # The attribute is not PrestaShop's alone. WooCommerce themes put a
        # bare product id in it, which is valid JSON and not an object.
        if not isinstance(data, dict):
            data = {}
        price = data.get("price_amount")
        if price is None:
            price = parse_price(str(data.get("price") or ""))
        quantity = data.get("quantity")
        stock = None if quantity is None else quantity > 0
        if price:
            return float(price), stock

    meta = soup.find("meta", attrs=OG_PRICE)
    if meta and meta.get("content"):
        try:
            return float(meta["content"]), None
        except ValueError:
            pass
    return None, None


def _price_from_detail_pages(shop, items, crawler_client):
    """Open the product page for matched listings whose price the catalogue
    withheld.

    demainlesvins shows a guest the wine, the region, the vintage and a
    "connect to see the price" button. The bottle is not hidden -- only its
    price is, and only on the card. Rather than give up the shop or report a
    catalogue of NOREF, follow the ones that matter: a listing is only opened
    when it names a producer we watch and has no price yet.
    """
    wanted = [i for i in items
              if i.get("price") is None and i.get("url")
              and match_producers(i["text"], shop.get("name"))]
    if not wanted:
        return 0

    priced = 0
    for item in wanted[:MAX_DETAIL_FETCHES]:
        try:
            page = crawler_client.get(item["url"])
            page.raise_for_status()
        except (crawler.BudgetExceeded, crawler.CircuitOpen,
                crawler.Disallowed):
            # All three are the host saying "not this run" rather than "not
            # this page", so there is nothing to gain from the next one.
            break
        except (crawler.UpstreamError, crawler.Challenged):
            continue
        price, stock = detail_price(page.text or "")
        if price is None:
            continue
        item["price"] = price
        priced += 1
        # The card said nothing about stock; the detail page counts bottles.
        if stock is False:
            item["in_stock"] = False
    if priced:
        print(f"[{shop['name']}] priced {priced} matched listing(s) from their "
              f"product pages; the catalogue shows a guest no price")
    return priced


def _fetch_via_producer_index(shop, index_html, index_url, crawler_client,
                              max_age=None):
    """Last resort for a shop with no crawlable catalogue.

    leszinzinsduvin only exposes its wines through a POST search form, but
    it lists its growers, and we watch growers. Follow the index entries
    matching PRODUCERS and read those pages -- a dozen requests instead of
    a full catalogue walk, aimed at exactly the bottles we care about.
    """
    # The page is already in hand -- re-fetching it wasted a request, and
    # under the probe's replay crawler it fetched a *different* page than
    # the one just parsed, so the index was never actually read.
    targets = autoselect.find_producer_links(index_html, index_url, match_producers)
    if not targets:
        return ParsedItems()

    items, empty = [], []
    for producer, url in targets[:autoselect.MAX_INDEX_LINKS]:
        try:
            page = crawler_client.get(url, max_age=max_age)
            page.raise_for_status()
        except crawler.FetchError:
            break
        # One bottle on a grower's page is still that grower's bottle: the
        # "is this a catalogue" test does not apply once we got here from
        # the index.
        page_items, _ = _parse_html_page(shop, page.text, url, min_blocks=1)
        if not page_items:
            empty.append(producer)
        for item in page_items:
            # The grower's own page may not repeat their name on every row.
            item["text"] = f"{producer} {item['text']}"
        items.extend(page_items)
    followed = len(targets[:autoselect.MAX_INDEX_LINKS])
    in_stock = sum(1 for i in items if i.get("in_stock") is not False)
    # Name them. "3 listing nothing" cannot be acted on; knowing *which*
    # grower came back empty is the difference between a page that has no
    # wines today and a page this adapter cannot read.
    empty_note = f" ({', '.join(sorted(set(empty)))})" if empty else ""
    print(f"[{shop['name']}] no crawlable catalogue; followed {followed} producer "
          f"page(s) from the index, {len(empty)} listing nothing{empty_note}; "
          f"read {len(items)} product(s), {in_stock} in stock")
    # Carried out rather than only printed. A producer whose own page was
    # found, fetched and read to zero is a different fact from "watched but
    # found nowhere" -- it names the page to go and look at -- and this line
    # sat in every run's log for days naming Alice Fahrenkrug while the inbox
    # heard nothing at all.
    return ParsedItems(items, empty_producers=sorted(set(empty)))


def _shop_url(shop, path):
    """A shop-relative configured path, resolved against the shop's own root.

    The trailing slash matters: urljoin against "https://x.test/fr" drops the
    "fr". Written out three times before this, once per path key.
    """
    return urljoin(shop["url"].rstrip("/") + "/", path)


def _add_unseen(items, extra, how, fallback_how):
    """Add what a supplementary source found that the catalogue did not.

    Both supplementary readers -- the producer index and the new-arrivals
    strip -- dedupe against the catalogue's URLs, append, and count what was
    left over. The two copies had already drifted on what a missing url key
    means, which is how a shared rule stops being shared. Returns the items,
    the (possibly adopted) `how`, and how many were added.
    """
    known = {i["url"] for i in items if i.get("url")}
    fresh = [i for i in extra if i.get("url") and i["url"] not in known]
    if fresh:
        items = list(items) + fresh
        how = how or fallback_how
    return items, how, len(fresh)


# The bottles we have actually found, remembered by URL.
#
# A catalogue walk is how a *new* bottle is discovered, and it is the first
# thing the request budget and the run clock cut: a TRUNCATED row means some
# of that shop's pages went unread, and the wines we watch are a few dozen
# URLs that were on them last time. Nothing persisted those URLs --
# observations.json keeps (producer, seg, shop) and no URL at all, seen.json
# keeps only a sha256 of one, and hits.json is not carried between runs -- so
# a watched bottle went unchecked whenever its shop's walk was cut short, and
# nothing said so.
WATCHLIST_PATH = Path(os.environ.get(
    "WATCHLIST_PATH", Path(__file__).parent / "watchlist.json"))
# The same window market.py keeps an observation for. Past it a URL is likelier
# to 404 than to sell anything, and re-checking it spends a request to learn
# that.
WATCHLIST_MAX_AGE_DAYS = 180
# Bounded by matches rather than by catalogue size, exactly like
# MAX_DETAIL_FETCHES: the watchlist only ever holds bottles that matched a
# producer we watch, and this is the net for the day one shop holds far more
# of them than expected.
MAX_WATCHLIST_FETCHES = 25


def load_watchlist():
    """{url: entry}, and {} for a missing or unreadable file.

    Empty on loss, like market.load_observations -- and like it, main() states
    the carried-in count so a list that stopped surviving between runs is
    visible rather than silently indistinguishable from a quiet week.
    """
    try:
        store = json.loads(WATCHLIST_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return store if isinstance(store, dict) else {}


def merge_watchlist(store, hits, today=None):
    """Remember each hit's URL, and forget what nobody has confirmed lately."""
    today = today or dt.date.today()
    cutoff = today - dt.timedelta(days=WATCHLIST_MAX_AGE_DAYS)
    out = {}
    for url, entry in (store or {}).items():
        try:
            confirmed = dt.date.fromisoformat(entry.get("last_confirmed", ""))
        except (AttributeError, TypeError, ValueError):
            continue
        if confirmed >= cutoff:
            out[url] = entry
    for hit in hits:
        url = hit.get("url")
        if not url:
            continue
        out[url] = {
            "shop": hit.get("shop"),
            "producer": hit.get("producer"),
            "title": hit.get("title"),
            "last_confirmed": today.isoformat(),
        }
    return out


def save_watchlist(store):
    WATCHLIST_PATH.write_text(
        json.dumps(store, indent=1, sort_keys=True) + "\n")


def recheck_watchlist(shop, entries, crawler_client):
    """Open the watched bottles a cut-short walk did not reach.

    `entries` is an iterable of (url, watchlist entry) pairs. Returns
    (hits, sold_out), split the way check_shop splits them, because a listing
    nobody can buy is not a find: it must stay out of hits.json, out of the
    price pool and above all out of seen.json, which is what lets its restock
    read as new.

    Read through `detail_price`, the same product-page reader
    `_price_from_detail_pages` uses: a product page states its price and, on
    PrestaShop, its `quantity`.

    The producer is **re-derived** from the stored title rather than trusted
    from the entry. Attribution in this project comes from matching and
    nowhere else -- a remembered producer would outlive an alias being
    corrected, which is the bug NAMESAKES exists to prevent. A title that no
    longer matches anything is skipped rather than reported under the name it
    had last week.
    """
    hits, sold_out = [], []
    for url, entry in list(entries)[:MAX_WATCHLIST_FETCHES]:
        try:
            page = crawler_client.get(url)
            page.raise_for_status()
        except (crawler.BudgetExceeded, crawler.CircuitOpen,
                crawler.Disallowed):
            # The host saying "not this run" rather than "not this page".
            break
        except crawler.FetchError:
            continue
        price, stock = detail_price(page.text or "")
        if price is None:
            continue
        title = (entry or {}).get("title") or ""
        for producer, alias in matched_aliases(title, shop.get("name")).items():
            row = {
                "shop": shop["name"],
                "producer": producer,
                "title": title,
                "price": price,
                "url": url,
                "variant_title": "",
                "matched_alias": alias,
                # A product page states no publication time on any platform
                # this reads, so the digest shows none rather than guessing.
                "listed_at": None,
            }
            (sold_out if stock is False else hits).append(row)
    return hits, sold_out


def catalogue_starts(shop, now=None):
    """Where to begin reading this shop's catalogue, and in what order.

    `catalog_paths` (a list) exists because a shop can keep its wines under
    categories with no "all wines" page, so one path can only ever read one
    of them -- that is how winenot came to be configured to read its
    sparkling-wine filter and nothing else. Check for the union first: winenot
    was read as six colour filters for months and its own menu links the six
    at once (/s/35/blanc-rouge-rose-...), which is one catalogue that states
    its own size instead of six whose sum we compute. pangee still needs
    the list. Each entry may be a path or an absolute URL; urljoin
    passes an absolute URL through untouched.

    The list is rotated by the hour for the same reason `shop_order` rotates
    SHOPS. One page budget is shared across every category, so a fixed order
    spends all of it on the first few: winenot read 233 products over 20
    pages and never once reached its rosé, sparkling, moelleux or muté
    categories -- not at this budget, and not at any budget, because the
    order never changed. Rotating costs nothing and makes the rest reachable.
    """
    paths = shop.get("catalog_paths") or (
        [shop["catalog_path"]] if shop.get("catalog_path") else [])
    if not paths:
        return [shop["url"]]

    # The probe can record a path and its absolute form as two entries
    # ("shop" and "http://host/shop"), which is one catalogue and two
    # requests. vinovivo carried exactly that pair before it was removed.
    starts, seen = [], set()
    for path in paths:
        url = _shop_url(shop, path)
        key = url.replace("http://", "https://").rstrip("/")
        if key not in seen:
            seen.add(key)
            starts.append(url)

    # The first entry is the catalogue the probe measured as best, and it is
    # read every run: page 1 is where new arrivals land, and that is the news
    # this scraper exists for. Only the rest rotate -- the probe also records
    # pages that merely parsed (pangee's "28-beaujolais", and vinovivo's
    # portfolio pages before that shop was removed), and rotating those into
    # first place would spend the shared page budget on a slice of the shop
    # instead of the whole of it.
    if len(starts) > 2:
        at = now or dt.datetime.now(dt.timezone.utc)
        rest = starts[1:]
        offset = int(at.timestamp() // 3600) % len(rest)
        starts = starts[:1] + rest[offset:] + rest[:offset]
    return starts


def _walk_pages(shop, crawler_client, start, pages_left, seen_urls, max_age=None):
    """Follow one catalogue's own "next page" links.

    Returns (pages fetched, truncated, items, first page's html). `seen_urls`
    is shared across catalogues so a bottle listed in two categories is read
    once. `max_age` overrides the crawler's cache TTL for this walk, which is
    how a new-arrivals strip is read fresh while a catalogue is not.
    """
    items, visited, page_url, how = [], {start}, start, None
    # Product URLs seen by *this* walk. Separate from the shared seen_urls on
    # purpose: see the two-question comment below.
    walk_seen = set()
    first_html, truncated, fetched = "", False, 0
    stated_pages = None
    # What the catalogue says it holds, when it states a total but no page
    # size. PrestaShop 1.6 writes "Il y a 2200 produits." and nothing about
    # pages, so there is no page count to bound the walk with -- but the
    # number still turns "2149 products" into "2149 of 2200", which is the
    # difference between a row that can be compared with the shop's real
    # selection and one that cannot.
    stated_products = None

    page = 0
    while page < pages_left:
        page += 1
        try:
            resp = crawler_client.get(page_url, max_age=max_age)
            fetched += 1
            resp.raise_for_status()
        except crawler.BudgetExceeded:
            print(f"[{shop['name']}] request budget exhausted after page {page - 1}; "
                  f"catalogue TRUNCATED, later pages not checked")
            truncated = True
            break
        except crawler.UpstreamError as e:
            # Page 1 failing is the shop failing, and must surface as such.
            # A later page failing is how several platforms say "that was the
            # last one" -- WordPress 404s a paged URL past the end. Raising
            # here threw away every page already read and reported a shop
            # that answered every request as unreachable.
            #
            # No `truncated` here on purpose: a 404 past the end *is* the end
            # of the catalogue, and flagging it would leave every such shop
            # permanently TRUNCATED.
            if page == 1:
                raise
            print(f"[{shop['name']}] page {page} returned {e}; treating page "
                  f"{page - 1} as the last one")
            break
        except crawler.FetchError as e:
            # Everything else the crawler can raise: Disallowed, CircuitOpen,
            # Challenged. This branch is the whole reason the base class is
            # named rather than a tuple of subclasses -- it was
            # `crawler.UpstreamError` alone, so Disallowed and CircuitOpen
            # walked straight past every handler in this module and out of
            # fetch_html, where main() turned them into a 0-product row.
            # Every page already parsed went with them: a breaker tripping on
            # page 40 of vinnouveau's 118 threw away all 40, along with that
            # shop's hits, its contribution to the price pool and its
            # sold-out rows, and the digest then blamed the aliases with a
            # "found nowhere" line the shop had not earned.
            #
            # Page 1 still re-raises, and re-raises *itself* rather than
            # something generic: main() has a handler per FetchError and they
            # write different coverage rows -- robots.txt, blocked, circuit
            # open -- and a challenge in particular must keep saying
            # "blocked", because it is a shop saying no.
            #
            # Unlike the UpstreamError case above this one does set
            # `truncated`: we stopped before the catalogue did, which is
            # exactly what that flag means.
            if page == 1:
                raise
            print(f"[{shop['name']}] page {page} stopped the walk "
                  f"({type(e).__name__}: {e}); keeping the {page - 1} page(s) "
                  f"already read, catalogue TRUNCATED")
            truncated = True
            break
        if not resp.text.strip():
            if page == 1 and start == shop["url"]:
                raise EmptyResponseError(shop["name"])
            break

        if page == 1:
            first_html = resp.text
            # What this catalogue says it holds. Costs nothing: the page is
            # already here. A shop that overstates its pager cannot make the
            # walk longer than the net above.
            size = autoselect.catalogue_size(resp.text)
            if size and size[0]:
                stated_products = size[0]
            if size and size[2]:
                stated_pages = min(size[2], pages_left)
                if size[0]:
                    print(f"[{shop['name']}] {start} states {size[0]} product(s) "
                          f"over {size[2]} page(s)")
            elif stated_products:
                # Said out loud on its own, because this is the case with no
                # page count: without the line, a shop stating a total we
                # cannot turn into pages reports exactly as one that stated
                # nothing.
                print(f"[{shop['name']}] {start} states {stated_products} "
                      f"product(s) and no page size")
        page_items, how = _parse_html_page(shop, resp.text, page_url)
        # Two different questions, and conflating them abandoned catalogues
        # half-read. "Is there anything new on this page" was asked against
        # the set shared by every catalogue, so it answered no whenever two
        # categories overlap -- and winenot's six overlap by construction, a
        # moelleux white being in `blanc` as well. One such page ended the
        # walk with 20-odd pages unread, and because this break sets no
        # truncated flag the coverage row still said ok. `catalogue_starts`
        # rotates the categories hourly, so which one got cut moved with the
        # clock and a wine could be found one run and gone the next.
        #
        # Stopping is for a pager that has looped, which repeats URLs *this*
        # walk already read. Cross-category overlap means only that there is
        # nothing here to add.
        if not page_items:
            break
        if all(i["url"] in walk_seen for i in page_items):
            break
        walk_seen.update(i["url"] for i in page_items)
        fresh = [i for i in page_items if i["url"] not in seen_urls]
        seen_urls.update(i["url"] for i in fresh)
        items.extend(fresh)

        if stated_pages is not None and page >= stated_pages:
            break

        next_url = autoselect.find_next_page(resp.text, page_url)
        if not next_url or next_url in visited:
            break
        visited.add(next_url)
        page_url = next_url
    else:
        # Only reachable when the pager kept offering pages past the limit.
        print(f"[{shop['name']}] stopped at {pages_left} page(s) of {start}; "
              f"catalogue TRUNCATED")
        truncated = True

    return (fetched, truncated, items, first_html, how, stated_pages,
            stated_products)


def fetch_html(shop, crawler_client, max_age=None, max_pages=None):
    """Walk an HTML catalogue -- or several, when a shop splits its wines
    across region categories -- following each one's "next page" link.

    A shop may list nothing on its landing page, so `catalog_path` /
    `catalog_paths` point at the catalogue when the two differ
    (leszinzinsduvin serves its wines from /vins.php).
    """
    starts = catalogue_starts(shop)
    items, seen_urls, how = [], set(), None
    first_html, first_url, truncated = "", starts[0], False
    pages_total = None
    products_total = None
    # A budget per catalogue rather than one shared across all of them. Sharing
    # it meant winenot spent every page on its first categories and never once
    # read its rose, sparkling, moelleux or mute; each category states its own
    # size, so each is walked to the end of itself.
    pages_read = 0

    # The newest listings, fetched before the catalogue and merged after it.
    #
    # A configured catalogue can be a *subset* of a shop's range and say
    # nothing about it: winenot's is the union of six values of its own
    # "Couleur / Type" facet, and a pack of six bottles carries no colour, so
    # every pack it sells is outside the 1215 products that catalogue states.
    # PACK LABET LA REINE and PACK OVERNOY SAVAGNIN 2018 were both in stock,
    # both matched their producer, and neither was ever fetched.
    #
    # Fetched *first* because it was fetched last, and so was the first thing
    # the request budget and the run clock took away -- which is precisely
    # backwards. A catalogue cut short is a TRUNCATED row that says so; a
    # strip never read is a bottle nobody hears about, on the one page where
    # an allocated bottle appears first. The strip is three pages at most
    # (NEW_ARRIVALS_PAGES) and read at FRESH_PAGE_TTL_SECONDS rather than the
    # 6h catalogue TTL, so putting it first costs the catalogue almost
    # nothing and can no longer be starved by it.
    #
    # It is still added *beside* the catalogue, never instead of it -- the
    # probe choosing a strip over a catalogue is a separate documented
    # failure, and a strip rotates, so anything that ages off it must still
    # be found the usual way.
    #
    # Said out loud on every outcome, including the boring ones. The first
    # live run of this read winenot's strip, added nothing, and printed not
    # one line about it -- so "the path is wrong", "the page is unreadable"
    # and "the catalogue really does hold everything" were indistinguishable
    # from the log, which is the exact silence this project exists to remove.
    new_items, new_how, new_url, new_read = [], None, None, False
    new_path = shop.get("new_arrivals")
    if new_path is not None:
        new_url = _shop_url(shop, new_path)
        try:
            _, _, new_items, _, new_how, _, _ = _walk_pages(
                shop, crawler_client, new_url, NEW_ARRIVALS_PAGES, set(),
                max_age=crawler.FRESH_PAGE_TTL_SECONDS)
        except (crawler.FetchError, EmptyResponseError) as e:
            print(f"[{shop['name']}] new arrivals {new_url} could not be read "
                  f"({type(e).__name__}: {e}); the catalogue alone was used")
        else:
            new_read = True

    # One dead category must not black out a shop. A configured catalog_paths
    # list is a set of categories, and a category gets renamed or retired on
    # its own schedule -- _walk_pages raises when *page one* fails, which is
    # right for a shop with one catalogue and wrong for a shop with six: the
    # whole range would go dark because one URL moved. So a failure is only
    # the shop failing when every start failed. The first one is still the
    # measured-best catalogue (catalogue_starts pins it), so this degrades in
    # the right order, and the missing category shows up as a shortfall in
    # the coverage row's pages fraction rather than as a silent zero.
    failed_starts = 0
    for start in starts:
        try:
            (fetched, page_truncated, page_items, page_html, page_how,
             stated, stated_items) = _walk_pages(
                 shop, crawler_client, start,
                 MAX_PAGES_PER_SHOP if max_pages is None else max_pages,
                 seen_urls, max_age=max_age)
        except (crawler.FetchError, EmptyResponseError) as e:
            failed_starts += 1
            if failed_starts == len(starts):
                raise
            print(f"[{shop['name']}] catalogue {start} failed ({e}); "
                  f"reading the rest")
            truncated = True
            continue
        pages_read += fetched
        if stated:
            pages_total = (pages_total or 0) + stated
        if stated_items:
            products_total = (products_total or 0) + stated_items
        truncated = truncated or page_truncated
        items.extend(page_items)
        how = how or page_how
        if page_html and not first_html:
            first_html, first_url = page_html, start

    # Before the no-items fallbacks: this shop's catalogue parsed fine, it
    # just withholds the price from a card. That is a different failure from
    # "nothing to read", and it is only worth requests for the wines we watch.
    if items and any(i.get("price") is None for i in items):
        if _price_from_detail_pages(shop, items, crawler_client):
            how = how or "detail"

    # Before the document reader, because this one costs no request: the
    # island is already in the page the walk fetched.
    if not items and first_html:
        wix = _fetch_via_wix_island(shop, first_html, first_url, crawler_client,
                                  max_age=max_age)
        if wix:
            items, how = list(wix), "wix"
            # The island walk *is* this shop's catalogue walk, so its pages
            # and the size it states belong in the coverage row -- page one
            # was already counted by the walk that fetched the HTML, which is
            # why only the pages this reader fetched are added.
            pages_read += wix.pages_read
            pages_total = wix.pages_total
            truncated = truncated or wix.truncated

    if not items and first_html:
        items = _fetch_via_pdf_list(shop, first_html, first_url, crawler_client,
                                  max_age=max_age)
        how = "pdf" if items else how

    # Survives the merges below: `_add_unseen` returns a plain list, and the
    # one ParsedItems this function returns is built at the end.
    empty_producers = []
    if not items and first_html:
        items = _fetch_via_producer_index(shop, first_html, first_url, crawler_client,
                                          max_age=max_age)
        empty_producers = list(getattr(items, "empty_producers", ()))
        how = "index" if items else how

    # A shop can have both, and then reading only one loses half the range.
    # leszinzinsduvin puts its newest arrivals on the landing page and nothing
    # else anywhere crawlable -- its /vins.php is a nav shell with no wine link
    # on it at all -- while /domaines.php lists the growers. As a fallback the
    # index only ran when the catalogue found nothing, so pointing the shop at
    # its landing page would have silenced the growers and pointing it at the
    # index hid the new arrivals. Declared per shop rather than tried for
    # everyone: following a grower index is a request per grower, and a shop
    # that already reads its catalogue should not spend them.
    index_path = shop.get("producer_index")
    if index_path:
        index_url = _shop_url(shop, index_path)
        try:
            index = crawler_client.get(index_url, max_age=max_age)
            index.raise_for_status()
        except crawler.FetchError:
            # A supplementary reader may never cost the catalogue, so this
            # catches the base class: the catalogue is already in `items`, and
            # anything that reaches here escaping instead discards it.
            index = None
        if index is not None:
            from_index = _fetch_via_producer_index(
                shop, index.text, index_url, crawler_client, max_age=max_age)
            empty_producers = list(getattr(from_index, "empty_producers", ()))
            items, how, added = _add_unseen(items, from_index, how, "index")
            if added:
                print(f"[{shop['name']}] producer index added {added} "
                      f"listing(s) the catalogue did not have")

    # The strip was fetched at the top of this function; merge it now.
    #
    # Merged last although it was fetched first, because `off_catalogue` is
    # "listings the catalogue does not carry" and that number only means what
    # it says once the catalogue -- and the producer index above -- are
    # already in `items`. The count is the alarm: a healthy shop reads 0, and
    # anything else says the catalogue is not the whole shop. It is only news
    # when it is not zero; that it was *measured* is news every time.
    off_catalogue = 0
    if new_read:
        items, how, off_catalogue = _add_unseen(
            items, new_items, how, new_how)
        print(f"[{shop['name']}] new arrivals {new_url}: read "
              f"{len(new_items)} listing(s), {off_catalogue} not in the "
              f"catalogue")

    if items and how == "auto":
        print(f"[{shop['name']}] no configured selector matched; "
              f"read {len(items)} product(s) by auto-detection")
    # A fraction is only shown when it means what it looks like. pages_read
    # counts every page across every catalogue this shop has, while a stated
    # total can only come from the catalogues that state one -- so vinovivo
    # reported "34/32" (32 pages of /shop plus two portfolio pages that state
    # nothing) and pangee "27/31" while being complete, because its categories
    # share bottles and the URL dedupe ends a walk early. Both read as a
    # shortfall that is not there.
    # Which of these the 15-minute sweep would have seen on its own. Only
    # meaningful where the surface is a *part* of the shop -- a strip. Where
    # the sweep reads the whole catalogue the answer is "all of them" and the
    # set is left None rather than duplicated.
    surface_urls = ({i["url"] for i in new_items if i.get("url")}
                    if new_read and hot_surface(shop) == HOT_NEW_ARRIVALS
                    else None)
    if hot_surface(shop) == HOT_STATED_TOTAL:
        # Its sweep reads a number, not listings, so it would have carried
        # none of them. Zero is the honest answer and an empty set says it.
        surface_urls = set()
    return ParsedItems(items, truncated=truncated, pages_read=pages_read,
                       off_catalogue=off_catalogue,
                       empty_producers=empty_producers,
                       surface_urls=surface_urls,
                       pages_total=pages_total if len(starts) == 1 else None,
                       products_total=(products_total if len(starts) == 1
                                       else None))


# Wix renders its product grid in the browser from a JSON island, so the
# served HTML carries the product *links* and no repeated priced structure for
# autoselect to climb -- which is why feralart probed as "responded and
# parsed, but zero products found" while its page held 40 currency markers and
# 25 product links all along. The island is the catalogue, stated better than
# a grid states it: a numeric price, the currency named, and a real stock flag
# instead of a French word to guess from. This is the demainlesvins
# `data-product` lesson in a different costume -- "no grid" is not "no data".
WIX_PRODUCT_LIST = '"productsWithMetaData":{"list":'
# The island states the catalogue's size right beside its first page of
# records -- `"totalCount":923` for the twelve feralart lists -- and that is
# what says how far to walk. Wix renders its pager in the browser too, so
# there is no rel="next" for `find_next_page` to follow: a walk waiting for
# one reads twelve bottles and calls a 923-product catalogue complete. Derived
# from a fact the page states, exactly as `autoselect.catalogue_size` is,
# never from a pager URL we guessed at -- and `?page=N` is the shop's own,
# which titles itself "2/77".
WIX_TOTAL_COUNT_RE = re.compile(r'"totalCount":\s*(\d+)')
WIX_TOTAL_WINDOW = 200
WIX_PAGE_PARAM = "page"


def _json_array_at(text, start):
    """The JSON array beginning at `start`, found by matching brackets.

    A regex cannot do this: product descriptions contain brackets and escaped
    quotes. Strings are tracked so a `]` inside one does not end the array.
    """
    depth, in_string, escaped = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def _wix_list_blob(html):
    """The island's record array as raw JSON, and the offset it started at.

    Shared by the records and the stated total, because the total is metadata
    sitting immediately *after* this array and the only safe way to find it is
    to know where the array ended.
    """
    marker = html.find(WIX_PRODUCT_LIST)
    if marker < 0:
        return None, -1
    start = html.find("[", marker + len(WIX_PRODUCT_LIST) - 1)
    if start < 0:
        return None, -1
    return _json_array_at(html, start), start


def wix_products(html):
    """The products a Wix Stores page states in its own JSON island."""
    blob, _ = _wix_list_blob(html)
    if blob is None:
        return []
    try:
        records = json.loads(blob)
    except ValueError:
        return []
    return records if isinstance(records, list) else []


def wix_catalogue_size(html):
    """How many products the island says the whole catalogue holds, or None.

    Searched only in the metadata directly following the record array, never
    across the page: a Wix page carries other counted widgets, and a review
    or category count read as the catalogue's size would set the length of the
    walk from a number about something else. `None` is a real answer -- the
    caller then reads the page in hand and says so, rather than inventing a
    page count.
    """
    blob, start = _wix_list_blob(html)
    if blob is None:
        return None
    end = start + len(blob)
    match = WIX_TOTAL_COUNT_RE.search(html, end, end + WIX_TOTAL_WINDOW)
    return int(match.group(1)) if match else None


def _wix_items(records, page_url):
    """Turn island records into listings.

    `text` is the product *name* and nothing else, deliberately. feralart
    sells books and candles whose blurbs name growers -- its "A Vif - Terroirs
    en Feu" publication lists "Julie Balagny, L'Arbe Blanc, Labet, Aurelien
    Lefort" in the description, and matching that would file a book as a
    bottle of Labet at the book's price. A blog post about Overnoy is not a
    bottle of Overnoy, and neither is a book about Labet. That filter earns
    its keep here more than anywhere: 923 of these records are the whole shop,
    wine and otherwise.

    `price` is the payable figure; Wix puts the struck-through one in
    `comparePrice`, which is never read -- the price is the one you would pay.
    """
    items = []
    for record in records:
        if not isinstance(record, dict):
            continue
        name = (record.get("name") or "").strip()
        slug = (record.get("urlPart") or "").strip()
        if not name or not slug:
            continue
        price = record.get("price")
        price = positive_price(float(price)) if isinstance(
            price, (int, float)) else None
        stated = record.get("isInStock")
        items.append({
            "text": name,
            "title": name,
            "price": price,
            "url": urljoin(page_url, f"/product-page/{slug}"),
            "variant_title": "",
            # The island states stock outright, so there is nothing to infer
            # from the card's words. Silence is still not "sold out".
            "in_stock": in_stock(stated if isinstance(stated, bool) else None,
                                 name),
        })
    return items


def _fetch_via_wix_island(shop, page_html, page_url, crawler_client,
                          max_age=None):
    """Read a Wix Stores catalogue from its JSON island, and walk its pages.

    Page one costs no request -- the island is in the HTML the catalogue walk
    just fetched, which is the mistake `_fetch_via_producer_index` was
    corrected for. The rest of the catalogue does cost requests, and must:
    feralart's island holds twelve records and states `"totalCount":923`, so
    reading the page in hand alone is 1.3% of the shop reported as a clean
    coverage row. Catalogues are paged, and this one says how many pages it
    has.
    """
    records = wix_products(page_html)
    items = _wix_items(records, page_url)
    if not items:
        return ParsedItems()

    total = wix_catalogue_size(page_html)
    # The real page size, not the usable one: a record we skip for having no
    # name still occupied a slot on the page, so dividing by the filtered
    # count would overstate how many pages the catalogue has.
    per_page = len(records)
    pages_total = -(-total // per_page) if total and per_page else None
    print(f"[{shop['name']}] Wix JSON island on {page_url}: "
          f"{len(items)} listing(s)"
          + (f" of {total} stated, {pages_total} page(s)"
             if pages_total else ", no total stated"))

    if pages_total is None:
        # Not a guess at a second page: an island that states no total is a
        # page we can read and a catalogue whose size we do not know, and
        # walking on a hunch would spend requests to learn nothing certain.
        return ParsedItems(items, pages_read=0, pages_total=None)

    truncated = False
    last = pages_total
    if last > MAX_PAGES_PER_SHOP:
        last = MAX_PAGES_PER_SHOP
        truncated = True
        print(f"[{shop['name']}] states {pages_total} page(s), over "
              f"MAX_PAGES_PER_SHOP ({MAX_PAGES_PER_SHOP}); "
              f"catalogue TRUNCATED")

    seen = {item["url"] for item in items}
    fetched = 0
    # Whether the gallery ran out before the total said it would. That is not
    # truncation -- nothing stopped us, we reached the end of what the shop
    # serves -- but it is a gap between what the catalogue claims and what it
    # hands over, and a gap nobody states is a gap nobody notices.
    ended_at = None
    for page in range(2, last + 1):
        try:
            resp = crawler_client.get(page_url, params={WIX_PAGE_PARAM: page},
                                      max_age=max_age)
            resp.raise_for_status()
        except crawler.UpstreamError as e:
            # Its own branch above the base class, and deliberately *not*
            # truncation: a platform ending its catalogue by 404ing the next
            # paged URL is the catalogue ending, and folding that in would
            # mark the shop permanently TRUNCATED -- which makes the one cell
            # that says whether a row is comparable with the shop's real
            # selection useless.
            print(f"[{shop['name']}] Wix page {page} answered {e}; "
                  f"catalogue ends there")
            ended_at = page - 1
            break
        except crawler.FetchError as e:
            # Everything else that stops a walk early *is* truncation and has
            # to say so: nine hundred bottles unread must not print a clean
            # row. The base class, because `get()` raises five things and a
            # breaker tripping or robots refusing mid-walk ends it just as
            # surely as the budget does. It never re-raises -- the catalogue
            # page is already in `items`, and nothing a supplementary reader
            # does may cost it.
            print(f"[{shop['name']}] Wix page {page} stopped the walk "
                  f"({type(e).__name__}: {e}); keeping {len(items)} "
                  f"listing(s), catalogue TRUNCATED")
            truncated = True
            break
        if not resp.text.strip():
            # An empty body is not an empty catalogue: it is a page we did not
            # get. Probe run 41461210780 printed "gallery ended at page 21 of
            # 77" for feralart and that was false -- /shop?page=22 serves
            # twelve wines and titles itself "22/77". The walk had run out of
            # follow budget and was handed a blank 200, and the reader called
            # it the shop running out. So this is truncation, the same verdict
            # BudgetExceeded gets, because we were stopped.
            print(f"[{shop['name']}] Wix page {page} came back empty; the page "
                  f"was not read, so the catalogue is TRUNCATED rather than "
                  f"finished")
            truncated = True
            break
        # Counted here and not at the `get` above: a page that 404'd or came
        # back blank produced nothing, and `pages_read` means pages read. It
        # was incremented on the fetch, so a walk stopped by either of those
        # claimed one more page than arrived -- which contradicts the whole
        # point of the blank-body branch above.
        fetched += 1
        page_records = wix_products(resp.text)
        if not page_records:
            # A real page that states no products *is* the end of the gallery:
            # something was served and it held no island. Distinct from the
            # blank body above, and deliberately not truncation.
            print(f"[{shop['name']}] Wix page {page} states no products; "
                  f"catalogue ends there")
            ended_at = page - 1
            break
        fresh = [item for item in _wix_items(page_records, page_url)
                 if item["url"] not in seen]
        seen.update(item["url"] for item in fresh)
        items.extend(fresh)

    if ended_at is not None and ended_at < last:
        # Said out loud because the alternative is silence over a real
        # disagreement: either the total is stale -- Wix counts products the
        # gallery does not paginate -- or a page withheld its island and this
        # reader stopped on a shop that had more to give. Neither is visible
        # from a product count alone, and the second one is the island
        # equivalent of adapter drift.
        print(f"[{shop['name']}] gallery ended at page {ended_at} of "
              f"{pages_total} stated: read {len(items)} of {total}. Either "
              f"the stated total counts products the gallery does not page "
              f"through, or a page withheld its island -- a page we never "
              f"received says TRUNCATED above instead, which is the mistake "
              f"this note first made")
    print(f"[{shop['name']}] read {len(items)} product(s) from the Wix "
          f"island over {fetched + 1} page(s)")
    return ParsedItems(items, truncated=truncated, pages_read=fetched,
                       pages_total=pages_total)


def _fetch_via_pdf_list(shop, page_html, page_url, crawler_client, max_age=None):
    """Last resort for a shop whose catalogue is a document.

    purewijnen has no price anywhere in its HTML -- three captured pages, zero
    currency markers -- and publishes its whole range as a 41-page PDF linked
    from /nl/wijnkaart. One extra request reads 800+ wines.

    The link is rediscovered every run rather than recorded. Its URL is a
    Drupal attachment carrying a file id and a mangled slug, so it changes with
    each new edition; a stored path would 404 the day the list is updated --
    which, for a list updated often, is most days, and silently.
    """
    pdf_url = autoselect.find_pdf_link(page_html, page_url)
    if not pdf_url:
        return []

    # Guarded like every other supplementary reader. This one is reached only
    # when the HTML gave us nothing, so there is no partial catalogue to lose
    # -- but an exception escaping here skipped the producer-index fallback
    # that runs next, and a shop with both would lose the half it could still
    # read. Said out loud, because a shop whose document is refused and whose
    # index is empty would otherwise report a bare 0 products.
    try:
        document = crawler_client.get(pdf_url, max_age=max_age)
        document.raise_for_status()
    except crawler.FetchError as e:
        print(f"[{shop['name']}] the document at {pdf_url} could not be read "
              f"({type(e).__name__}: {e})")
        return []
    pages, why = pdflist.extract_text(document.content)
    if pages is None:
        raise UnreadableDocumentError(f"{pdf_url}: {why}")

    text = "\n".join(pages)
    # The pages as well as the joined text: a running header is recognised by
    # sitting at the edge of every page, which the join throws away.
    items = pdflist.parse_wine_list(text, pdf_url, pages=pages)
    # A scanned list extracts to empty pages, which would read as "this shop
    # stocks nothing" -- indistinguishable from a shop that really is empty.
    if pages and not items:
        raise UnreadableDocumentError(
            f"{pdf_url}: {len(pages)} page(s) held no readable entries")

    edition = pdflist.list_date(text)
    sold = sum(1 for i in items if i["in_stock"] is False)
    print(f"[{shop['name']}] catalogue is a document: {len(pages)} page(s)"
          f"{' of ' + edition if edition else ''}, {len(items)} entr(ies), "
          f"{sold} marked sold out")
    return items


FETCHERS = {
    "shopify": fetch_shopify,
    "woocommerce": fetch_woocommerce,
    "html": fetch_html,
}


# What a sweep reads at a shop, cheapest honest signal first. A sweep is only
# ever the one surface a release lands on -- never a partial catalogue walk,
# which is what the full pass is for.
HOT_SHOPIFY = "shopify"            # /products.json states published_at per item
HOT_NEW_ARRIVALS = "new_arrivals"  # a probe-recorded strip
HOT_CATALOGUE = "catalogue"        # small enough to read whole, read fresh
HOT_STATED_TOTAL = "stated_total"  # too big to read; poll the total it states

# A catalogue read whole by a sweep is bounded, because "small" is a measured
# fact that can stop being true. A shop that outgrows this is reported rather
# than quietly half-read: reading the first N pages of a catalogue nobody
# sorted by date is reading badly, which this file refuses everywhere else.
HOT_CATALOGUE_MAX_PAGES = 14

# How stale a page a sweep may accept. It must match the interval the sweep
# actually runs at: inheriting crawler.FRESH_PAGE_TTL_SECONDS (1800) while
# sweeping every 15 minutes serves every second sweep from the disk cache and
# silently halves the real cadence -- the leszinzinsduvin lesson one level
# down, where a page we believed we had re-read predates the release.
SWEEP_PAGE_TTL_SECONDS = float(os.environ.get("SWEEP_PAGE_TTL_SECONDS", "900"))


# What each shop last said its catalogue holds. Carried between runs by
# actions/cache beside seen.json, and tolerant of a missing or corrupt file
# the way market.load_observations is: a lost totals file costs one sweep of
# comparison, never a run.
TOTALS_PATH = Path(os.environ.get(
    "TOTALS_PATH", Path(__file__).parent / "totals.json"))

# How far into a catalogue a sweep will read once the shop's own counter says
# something changed. Deliberately modest: the two shops on this path are 45
# and 79 pages, and spending a whole sweep's budget on one of them is how the
# tail of the rotation goes unread -- the failure shop_order() exists to stop.
# A read that stops early says so rather than printing a clean line.
HOT_ESCALATION_PAGES = 25


# Stamped on every run that is not a dry run, in the one file both passes
# write. It is what makes "no email this week" distinguishable from "the
# trigger has been dead since Tuesday" -- from an inbox those look identical,
# which is the failure RECAP_DAYS exists to catch one level up.
TOTALS_META_KEY = "_meta"


def _now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _since_last_sweep(meta, now=None, dry_run=False):
    """["last sweep 12 minutes ago"], or a line saying we cannot tell.

    A list, because every other entry in `notes` is one and the renderer
    expects it. Deliberately not silent when the stamp is missing: a run that
    cannot say when it last looked has just told you something.

    A dry run writes no state at all, by design, so it can never have a
    stamp of its own -- and the missing-stamp wording accused a trigger that
    may be working perfectly, in exactly the runs a human is watching.
    """
    stamp = (meta or {}).get("last_sweep_at")
    if not stamp and dry_run:
        return ["not recorded -- this was a dry run, which writes no state"]
    if not stamp:
        return ["no sweep recorded yet -- either none has run since this "
                "state was created, or the sweep is not running at all"]
    try:
        when = dt.datetime.fromisoformat(stamp)
    except ValueError:
        return [f"unreadable timestamp {stamp!r}"]
    now = now or dt.datetime.now(dt.timezone.utc)
    minutes = (now - when).total_seconds() / 60
    if minutes < 90:
        return [f"last sweep {minutes:.0f} minutes ago"]
    return [f"last sweep {minutes / 60:.1f} hours ago"]


def load_totals(path=None):
    path = Path(path or TOTALS_PATH)
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def save_totals(totals, path=None):
    path = Path(path or TOTALS_PATH)
    try:
        path.write_text(json.dumps(totals, indent=2, sort_keys=True))
    except OSError:
        pass


def stated_catalogue_total(html):
    """The size a shop states about itself on page one, or None.

    Two idioms, both the shop's own words: a Wix island's `totalCount`, and
    the counters autoselect already reads ("Affichage 1-24 de 2827",
    "Il y a 2200 produits"). Never a hash of the page: PrestaShop stamps a
    random `?v=NNNNN` on every asset link on every response and Wix stamps
    bundle ids, so a page hash changes on 100% of fetches while the stated
    total sits still for days. A number the shop states is evidence; bytes
    that churn are not.
    """
    total = wix_catalogue_size(html)
    if total:
        return total
    counted = autoselect.catalogue_size(html)
    total = counted[0] if counted else None
    return total or None


def _fetch_via_stated_total(shop, crawler_client, totals):
    """One request to ask whether anything changed, and nothing more if not.

    For a shop too big to sweep whole -- 45 and 79 pages -- the cheapest
    honest signal is the size it states on its own page one. Unchanged means
    nothing was listed or delisted since the last sweep, so the sweep stops
    there. Changed is positive evidence that something is new, and only then
    is the catalogue worth reading.

    What this cannot see is a swap: one listed and one delisted between
    sweeps leaves the number where it was. That is the price of not walking
    124 pages every quarter of an hour, it is bounded by the next full pass,
    and it is stated here rather than discovered later.
    """
    name = shop["name"]
    url = _shop_url(shop, shop.get("catalog_path")
                    or (shop.get("catalog_paths") or [""])[0])
    page = crawler_client.get(url, max_age=SWEEP_PAGE_TTL_SECONDS)
    page.raise_for_status()

    total = stated_catalogue_total(page.text)
    if total is None:
        # It used to state a size and has stopped, or we are reading the
        # wrong page. Either way this shop is no longer being watched by the
        # means we think, and silence here is how that would hide.
        # Printed and carried. A print was all this was, and a print is what
        # named Alice Fahrenkrug for days while the inbox heard nothing.
        print(f"[{name}] sweep: catalogue states no total on {url}; "
              f"nothing to compare, so nothing was checked")
        empty = ParsedItems()
        empty.states_no_total = True
        return empty

    before = None if totals is None else totals.get(name)
    if totals is not None:
        totals[name] = total

    if before is None:
        print(f"[{name}] sweep: catalogue states {total}; first sweep, "
              f"nothing to compare yet")
        return ParsedItems()
    if total == before:
        return ParsedItems()

    print(f"[{name}] sweep: catalogue total moved {before} -> {total}; "
          f"reading up to {HOT_ESCALATION_PAGES} page(s)")
    items = fetch_html(shop, crawler_client, max_age=SWEEP_PAGE_TTL_SECONDS,
                       max_pages=HOT_ESCALATION_PAGES)
    if getattr(items, "truncated", False):
        print(f"[{name}] sweep: stopped at {HOT_ESCALATION_PAGES} page(s) of a "
              f"{total}-product catalogue -- read incompletely, the full pass "
              f"covers the rest")
    return items


def hot_surface(shop):
    """Which surface a sweep reads at this shop, or None if it has none.

    Returns one of the HOT_* kinds, so `if hot_surface(shop)` still reads as
    "is this shop swept at all".

    Four kinds, chosen by what the shop costs rather than by what it runs:

    - Shopify states `published_at` per product and its whole catalogue is a
      request or two at 250 a page, so the catalogue *is* the recency feed.
    - An HTML shop with a probe-recorded `new_arrivals` path reads that.
    - A shop whose entire catalogue is a handful of pages is read whole. Five
      shops are in this class and their catalogues are 1, 1, 1, 8 and 12
      pages; for them a sweep and a full pass are the same read, so there is
      nothing cheaper to invent.
    - A shop too big for that, which states its own size on page one, is
      polled for that number alone -- one request to learn whether anything
      changed at all.

    A shop with none of these must say so in its own entry
    (`no_recency_signal`), and `tests/test_hot_pass.py` asserts the
    disjunction. That test is the whole point: Alice Fahrenkrug's three 2025s
    were lost at a shop that had no surface and nothing anywhere said so.
    """
    if shop["platform"] == "shopify":
        return HOT_SHOPIFY
    # Presence, not truthiness: "" is a real path -- the shop's own landing
    # page -- and leszinzinsduvin puts its newest arrivals there and nowhere
    # else crawlable. Read as falsy, that shop keeps the hourly cover it has
    # never had.
    if shop.get("new_arrivals") is not None:
        return HOT_NEW_ARRIVALS
    kind = shop.get("hot")
    if kind in (HOT_CATALOGUE, HOT_STATED_TOTAL):
        return kind
    return None


def recency_gap(shop):
    """Why this shop is not swept, or None if it is.

    A shop with no surface is a hole in the guarantee, so it may exist only
    as a declared, measured reason -- never as an omission.
    """
    if hot_surface(shop):
        return None
    return shop.get("no_recency_signal") or "undeclared"


def hot_sweep_pages(shop):
    """An upper bound on the page requests one sweep spends at this shop.

    Stated rather than measured after the fact, because the budget has to be
    sized before the run and a sweep that truncates is a sweep that silently
    stops covering a shop. robots.txt is counted separately by the caller:
    it is one per host per run and is now cached on disk across runs.
    """
    kind = hot_surface(shop)
    if kind is None:
        return 0
    if kind == HOT_SHOPIFY:
        # /products.json read in full at SHOPIFY_PAGE_SIZE. mareehaute's 3807
        # products are 16 pages and are most of the whole sweep.
        return shop.get("hot_pages", 16)
    if kind == HOT_NEW_ARRIVALS:
        return NEW_ARRIVALS_PAGES
    if kind == HOT_CATALOGUE:
        return min(shop.get("hot_pages", HOT_CATALOGUE_MAX_PAGES),
                   HOT_CATALOGUE_MAX_PAGES)
    # One page to read the number, and nothing more unless it moved.
    return 1


def hot_sweep_cost(shops=None):
    """Requests a complete sweep makes, cold: pages plus one robots.txt a host.

    Cold, because that is the case the budget must survive -- a warm run is
    cheaper and a budget sized on it truncates the first time the cache is
    evicted. Redirect hops are counted too: six configured shops sit on a
    bare domain that redirects to www, and every hop re-enters Crawler.get().
    """
    shops = SHOPS if shops is None else shops
    live = [s for s in shops if s.get("verified", True)]
    pages = sum(hot_sweep_pages(s) for s in live)
    hosts = {urlparse(s["url"]).netloc for s in live if hot_surface(s)}
    redirect_hops = sum(1 for s in live
                        if hot_surface(s) and not urlparse(s["url"]).netloc.startswith("www."))
    return pages + len(hosts) + redirect_hops


def _hot_fetcher(totals):
    """check_shop takes fetch(shop, client), so the totals store is bound
    here rather than threaded through a signature fifteen callers share."""
    def fetch(shop, crawler_client):
        return fetch_hot(shop, crawler_client, totals=totals)
    return fetch


def fetch_hot(shop, crawler_client, totals=None):
    """Only the surface a release appears on, read fresh.

    Shopify's /products.json is read in full rather than page one alone. Its
    page ordering is not documented as newest-first, and assuming it would
    quietly drop a release onto a page nobody asked for -- at 250 products a
    page these shops cost one or two requests, so there is nothing to buy by
    guessing. Recency then comes from `published_at`, which is a fact the
    payload states rather than an order we inferred.

    `totals` is the carried-over store of what each shop last said its
    catalogue holds, and only the HOT_STATED_TOTAL kind reads or writes it.
    """
    kind = hot_surface(shop)
    if kind == HOT_SHOPIFY:
        return fetch_shopify(shop, crawler_client, max_age=SWEEP_PAGE_TTL_SECONDS)
    if kind == HOT_NEW_ARRIVALS:
        new_url = _shop_url(shop, shop["new_arrivals"])
        fetched, truncated, items, _, _, _, _ = _walk_pages(
            shop, crawler_client, new_url, NEW_ARRIVALS_PAGES, set(),
            max_age=SWEEP_PAGE_TTL_SECONDS)
        return ParsedItems(items, truncated=truncated, pages_read=fetched)
    if kind == HOT_CATALOGUE:
        # The same read the full pass does, bounded and fresh. For these five
        # shops that is one to twelve pages, so a sweep sees the whole range
        # rather than a slice of it.
        if shop["platform"] == "woocommerce":
            return fetch_woocommerce(shop, crawler_client,
                                     max_age=SWEEP_PAGE_TTL_SECONDS)
        return fetch_html(shop, crawler_client, max_age=SWEEP_PAGE_TTL_SECONDS,
                          max_pages=HOT_CATALOGUE_MAX_PAGES)
    if kind == HOT_STATED_TOTAL:
        return _fetch_via_stated_total(shop, crawler_client, totals)
    return ParsedItems()


class ParsedItems(list):
    """The listings a fetcher read, plus whether the catalogue ran out or we
    did.

    A `list` subclass for the same reason `ShopResult` is one: every caller
    and every test treats this as the list of items, and "we stopped before
    the shop did" is a fact about the fetch rather than a member of the
    payload. It is also the one number that decides whether a shop's row in
    the coverage table can be compared to its real selection at all.
    """

    def __init__(self, items=(), truncated=False, pages_read=0, pages_total=None,
                 off_catalogue=0, products_total=None, empty_producers=(),
                 surface_urls=None):
        super().__init__(items)
        self.truncated = truncated
        # The URLs this shop's sweep surface would have carried, or None when
        # the surface is the whole catalogue and the question is moot.
        self.surface_urls = surface_urls
        # A stated-total shop whose catalogue has stopped stating one. Its
        # sweep then compares nothing and checks nothing, which is that
        # shop kind's version of a surface carrying no products.
        self.states_no_total = False
        # Watched producers whose own page the producer index pointed at, and
        # which parsed to nothing. Not a hit, not a sold-out row, and not an
        # alias problem -- a page to go and read.
        self.empty_producers = list(empty_producers)
        # Listings the new-arrivals strip had and the catalogue did not. A
        # configured catalogue that is a subset of the shop says nothing about
        # it, so this number is the only way that shows up.
        self.off_catalogue = off_catalogue
        # How much of the catalogue this was. "480 products" read as the whole
        # of vinnouveau for weeks while the shop's own page said 2827 over 118
        # pages -- the count alone cannot tell a complete read from a slice.
        self.pages_read = pages_read
        self.pages_total = pages_total
        # What the catalogue said it holds, when it stated a total but no page
        # size and so produced no page fraction. Same job as pages_total: turn
        # a bare count into a comparison.
        self.products_total = products_total


class ShopResult(list):
    """The hits, plus what the run learned while finding them.

    A list subclass rather than a new type on purpose: fifteen callers
    assert on this value directly (`== []`, `len(...)`, iteration), and the
    count is the drift signal, not the payload. Every verified shop has a
    real fixture that parses to more than zero products, so zero from a
    live fetch means the adapter has stopped reading that shop -- which
    until now printed exactly the same line as a shop with nothing in
    stock.

    `sold_out` carries the producers this shop had on the page but cannot
    sell today. They are not hits and never become hits -- they exist so
    "watched but found nowhere" can stop meaning "found nowhere in stock",
    which is a different and much less alarming fact.

    `near_tokens` is the raw material for the alias near-miss check: the
    words on this shop's pages that are close enough to a watched alias to
    be a misspelling of it. Filtered here rather than kept wholesale,
    because a shop like mareehaute parses 3481 products.
    """

    def __init__(self, hits=(), products_parsed=0, sold_out=(), near_tokens=(),
                 truncated=False, out_of_stock=0, pages_read=0, pages_total=None,
                 off_catalogue=0, products_total=None, empty_producers=(),
                 surface_urls=None, states_no_total=False):
        super().__init__(hits)
        self.empty_producers = list(empty_producers)
        self.surface_urls = surface_urls
        self.states_no_total = states_no_total
        self.products_parsed = products_parsed
        self.sold_out = list(sold_out)
        self.near_tokens = set(near_tokens)
        self.truncated = truncated
        # Two different questions. `sold_out` is the watched producers whose
        # bottles are gone, which is what the digest note names.
        # `out_of_stock` is how much of the whole catalogue is unbuyable,
        # which is what the coverage table needs -- reading the first number
        # into that column reported 30 of mareehaute's 3496 as sold out when
        # the true figure was 2139.
        self.out_of_stock = out_of_stock
        self.pages_read = pages_read
        self.pages_total = pages_total
        self.products_total = products_total
        self.off_catalogue = off_catalogue


def shop_order(shops, now=None):
    """SHOPS rotated by the hour.

    main() spends a global request budget walking SHOPS in list order, so
    the moment that budget binds it is always the same shops that go
    unfetched -- a systematic blind spot rather than a random one. An
    hourly offset needs no stored counter and gives every shop an early
    slot over a day. `now` is injectable so tests are not time-dependent.
    """
    if len(shops) < 2:
        return list(shops)
    # Hours since the epoch, not the hour of the day: `.hour` only ever takes
    # 24 values, so with 29 shops the offsets 24-28 never occurred and the
    # five shops sitting there could never lead a run -- a systematic blind
    # spot of exactly the kind this function exists to remove. The test that
    # claimed otherwise ran against a three-shop canned list.
    at = now or dt.datetime.now(dt.timezone.utc)
    offset = int(at.timestamp() // 3600) % len(shops)
    return list(shops[offset:]) + list(shops[:offset])


def check_shop(shop, crawler_client, fetch=None):
    """Match every parsed listing on a shop against the watchlist.

    `fetch` overrides the platform fetcher, which is how a hot pass reads one
    surface instead of a catalogue while everything downstream of the fetch --
    alias matching, the sold-out split, near-miss tokens -- stays exactly the
    same code. A hot find must reach the digest by the route a normal find
    takes, or it is a second pipeline to keep honest.
    """
    items = (fetch or FETCHERS[shop["platform"]])(shop, crawler_client)
    hits = []
    sold_out = []
    near_tokens = set()
    by_first = alias_length_index()
    skipped = 0
    for item in items:
        near_tokens |= near_miss_candidates(item["text"], by_first)
        matches = matched_aliases(item["text"], shop.get("name"))
        # A bottle nobody can buy is not a find. But it is still evidence
        # that this shop stocks the producer at all, which is the difference
        # between "your alias is broken" and "the wine is gone" -- so it is
        # matched first and set aside, not skipped before matching.
        out_of_stock = item.get("in_stock") is False
        if out_of_stock:
            skipped += 1
        for producer, alias in matches.items():
            row = {
                "shop": shop["name"],
                "producer": producer,
                "title": item["title"],
                "price": item["price"],
                "url": item["url"],
                "variant_title": item.get("variant_title", ""),
                "matched_alias": alias,
                # None for every platform that states no publication time.
                "listed_at": item.get("listed_at"),
                "buy_url": None if out_of_stock else item.get("buy_url"),
            }
            (sold_out if out_of_stock else hits).append(row)
    if skipped:
        print(f"[{shop['name']}] skipped {skipped} sold-out listing(s)")
    return ShopResult(hits, products_parsed=len(items),
                      empty_producers=getattr(items, "empty_producers", ()),
                      surface_urls=getattr(items, "surface_urls", None),
                      states_no_total=getattr(items, "states_no_total", False),
                      sold_out=sold_out, near_tokens=near_tokens,
                      truncated=getattr(items, "truncated", False),
                      out_of_stock=skipped,
                      pages_read=getattr(items, "pages_read", 0),
                      pages_total=getattr(items, "pages_total", None),
                      products_total=getattr(items, "products_total", None),
                      off_catalogue=getattr(items, "off_catalogue", 0))


class NotStarted(Exception):
    """The clock or the budget ran out before this shop's turn."""


class SideBySide:
    """Reads several shops at once, and hands each result back in turn.

    A sweep spends nearly all its time in the pause between two requests to
    one shop. That pause is owed to the shop, not to the run, so while one
    shop is being left alone another can be asked. Crawler still allows one
    request at a time per host and keeps the same distance between them, and
    everything after the read -- the rows, the notes, the retry -- stays on
    the main thread in the usual order.
    """

    def __init__(self, shops, read, may_start, workers):
        self._pool = ThreadPoolExecutor(max_workers=workers)
        self._read, self._may_start = read, may_start
        self._reads = {s["name"]: self._pool.submit(self._one, s) for s in shops}

    def _one(self, shop):
        if not self._may_start():
            raise NotStarted(shop["name"])
        return self._read(shop)

    def result(self, shop):
        """What the read returned, or the exception it raised."""
        return self._reads[shop["name"]].result()

    def close(self):
        self._pool.shutdown()


def main():
    crawler_client = crawler.Crawler()
    off_catalogue_shops = []
    retry_later = []
    recovered = []         # failed first pass, read on the second
    all_hits = []
    coverage = []
    sold_out_shops = {}      # producer -> shops that had it, out of stock
    sold_out_rows = []       # the listings themselves, for the ledger only
    near_corpus = {}         # shop -> words close to a watched alias
    error_count = 0
    skipped_count = 0
    silent_shops = []
    blocked_shops = []       # answered 200 with a bot challenge, not content
    refused_shops = []       # answered, and the answer was no
    missing_paths = []       # answered 404: a path to correct, not an outage
    barren_surfaces = []     # swept, and the surface carried no products
    unreached = []           # verified shops the run never got to
    verified_names = [s["name"] for s in SHOPS if s.get("verified", True)]
    # Rotated so a binding budget does not starve the same tail every hour.
    # Carried between runs by actions/cache, so losing it is a real state and
    # not a hypothetical one -- stated for the same reason the price pool's
    # count is stated.
    watchlist = {} if HOT else load_watchlist()
    if not HOT:
        print(f"{len(watchlist)} watched bottle URL(s) carried in from "
              f"previous runs.")

    order = shop_order(SHOPS)
    # What each shop last said its catalogue holds, for the shops swept by
    # that number alone. Loaded on both passes: a full pass refreshes it from
    # the real walk, so a sweep's first comparison after one is against a
    # total we measured rather than against nothing.
    totals = load_totals()
    # Read before this run stamps its own, or every run reports "0 minutes".
    carried_meta = dict(totals.get(TOTALS_META_KEY) or {})
    # When each shop's sweep surface last carried a product. Carried in, so a
    # surface that has been barren for days can say so rather than looking
    # like one quiet read.
    carried_surface_ok = dict(carried_meta.get("surface_ok") or {})
    surface_ok = dict(carried_surface_ok)
    if HOT:
        # Only the shops with a surface worth reading fresh. The rest are not
        # read badly, they are not read: see hot_surface().
        order = [s for s in order if hot_surface(s)]
        undeclared = [s["name"] for s in SHOPS
                      if s.get("verified", True) and recency_gap(s) == "undeclared"]
        print(f"Hot pass: {len(order)} shop(s) with a recency surface, read "
              f"at a {SWEEP_PAGE_TTL_SECONDS:.0f}s cache TTL.")
        if undeclared:
            # A shop with no surface and no stated reason is a hole in the
            # guarantee. The test suite refuses one, so this can only fire on
            # a config edited past it -- and it must be loud, because this is
            # the exact shape that lost three bottles at leszinzinsduvin.
            print(f"NO RECENCY SURFACE and no declared reason: "
                  f"{', '.join(undeclared)} -- these shops are only ever read "
                  f"by the full pass")

    started = time.monotonic()
    empty_pages = []
    surface_misses = []

    def absorb(shop, hits):
        """Everything a successful read contributes to the run.

        Shared by the first pass and the retry pass on purpose: a shop
        recovered on the second attempt has to reach the digest, the market
        pool and the sold-out note by exactly the same route, or a retry
        would quietly produce a thinner run than a first-time success.
        """
        all_hits.extend(hits)
        sold_out_rows.extend(hits.sold_out)
        for row in hits.sold_out:
            sold_out_shops.setdefault(row["producer"], set()).add(row["shop"])
        if hits.near_tokens:
            near_corpus[shop["name"]] = hits.near_tokens
        # A shop whose new-arrivals strip holds wine its catalogue does not is
        # a shop we are reading incompletely, and only this number says so. In
        # the log alone it stayed invisible for weeks while two in-stock packs
        # went unfetched, so it reaches the digest.
        # A watched producer whose own page the grower index pointed at, and
        # which parsed to nothing. "Watched but found nowhere" is true of such
        # a producer and reads as an alias defect; this says the page was
        # found and read, and names it, which is the actionable half.
        for producer in hits.empty_producers:
            empty_pages.append(f"{producer} [{shop['name']}]")
        # Would the 15-minute sweep have found what this full pass just
        # found? At a shop whose surface is a strip, or a number, the answer
        # is not "yes" by construction -- winenot's catalogue is a colour
        # facet union, so PACK OVERNOY SAVAGNIN 2018 at EUR 580 sat in stock
        # and unreported because a pack carries no colour. This turns that
        # unknown into a number instead of assuming it away. Not on a hot
        # pass: a sweep cannot audit itself.
        if hits and hits.surface_urls is not None and not HOT:
            covered = sum(1 for h in hits if h.get("url") in hits.surface_urls)
            if covered < len(hits):
                surface_misses.append(
                    f"{shop['name']}: the sweep surface carries {covered} of "
                    f"{len(hits)} of this run's hit(s)")
        if hits.off_catalogue:
            off_catalogue_shops.append(
                f"{shop['name']}: {hits.off_catalogue} listing(s) on new "
                f"arrivals that the catalogue does not carry")
        # A stated-total shop is exempt, because for it "carried no products"
        # is the designed quiet answer: its sweep reads one number and stops
        # unless that number moved. Reported as a hole it named feralart and
        # oenovinia on this note's very first live run -- 2 of its 3 entries
        # were noise, and a noisy note is an ignored note. Its own hole is a
        # shop that has stopped stating a total at all, which
        # _fetch_via_stated_total detects and `states_no_total` carries here.
        if HOT and hot_surface(shop) != HOT_STATED_TOTAL:
            # A sweep surface is a page that lists products; a new-arrivals
            # strip lists the newest N whether or not anything is new today,
            # so parsing zero from one is an adapter or a path problem, not a
            # quiet market. It is reported with the date it last carried
            # anything, because one empty read is weak evidence and a week of
            # them is conclusive.
            if hits.products_parsed:
                surface_ok[shop["name"]] = _now_iso()
            else:
                since = carried_surface_ok.get(shop["name"])
                barren_surfaces.append(
                    f"{shop['name']}: parsed 0 products "
                    + (f"(last carried anything {since[:10]})" if since
                       else "(has never carried anything)"))
        elif HOT and getattr(hits, "states_no_total", False):
            barren_surfaces.append(
                f"{shop['name']}: its catalogue no longer states a total, so "
                f"the sweep has nothing to compare and checks nothing")
        if hits.products_parsed == 0 and not HOT:
            # Its fixture parses to more than zero, so the adapter has stopped
            # reading this shop. Until now this printed the same line as a
            # shop with nothing we watch in stock.
            #
            # Not on a hot pass: it reads a new-arrivals strip, and a strip
            # with nothing on it today is the normal state of a shop that has
            # released nothing. Calling that adapter drift would cry wolf
            # every hour until nobody reads the word DRIFT at all.
            silent_shops.append(shop["name"])

    def read(shop):
        return check_shop(shop, crawler_client,
                          fetch=_hot_fetcher(totals) if HOT else None)

    def out_of_time():
        return MAX_RUN_SECONDS > 0 and time.monotonic() - started >= MAX_RUN_SECONDS

    def out_of_budget():
        return crawler_client.request_count >= crawler_client.max_requests

    ahead = None
    if SHOPS_AT_ONCE > 1:
        ahead = SideBySide([s for s in order if s.get("verified", True)], read,
                           lambda: not (out_of_time() or out_of_budget()),
                           SHOPS_AT_ONCE)

    for i, shop in enumerate(order):
        # Read side by side, a shop that was started has its own answer
        # whatever the clock says now, so these two only stop a run that
        # reads one shop after another.
        if not ahead and MAX_RUN_SECONDS > 0 and time.monotonic() - started >= MAX_RUN_SECONDS:
            unreached = [s for s in order[i:] if s.get("verified", True)]
            remaining = [s["name"] for s in unreached]
            print(
                f"Out of time after {MAX_RUN_SECONDS:.0f}s; stopping cleanly so the "
                f"run still reports. Shops not reached this run: {', '.join(remaining)}"
            )
            break

        if not shop.get("verified", True):
            skipped_count += 1
            print(f"[{shop['name']}] skipped: unverified placeholder, needs shop-adapter confirmation")
            continue

        if not ahead and out_of_budget():
            unreached = [s for s in order[i:] if s.get("verified", True)]
            remaining = [s["name"] for s in unreached]
            print(
                f"MAX_REQUESTS_PER_RUN ({crawler_client.max_requests}) reached; "
                f"not reached this run: {', '.join(remaining)}"
            )
            break

        try:
            hits = ahead.result(shop) if ahead else read(shop)
            coverage.append(coverage_row(shop, hits))
            absorb(shop, hits)
            print(f"[{shop['name']}] ok, {len(hits)} hit(s) from "
                  f"{hits.products_parsed} product(s)")
        except EmptyResponseError:
            error_count += 1
            coverage.append(coverage_row(shop, status="empty response"))
            print(f"[{shop['name']}] empty response (likely JS-rendered storefront)")
        except crawler.Disallowed as e:
            error_count += 1
            coverage.append(coverage_row(shop, status="robots.txt"))
            print(f"[{shop['name']}] robots.txt disallows this path, skipped: {e}")
        except crawler.Challenged as e:
            error_count += 1
            coverage.append(coverage_row(shop, status="blocked"))
            blocked_shops.append(shop["name"])
            print(f"[{shop['name']}] blocked by a bot challenge, not read: {e}")
        except crawler.CircuitOpen as e:
            error_count += 1
            retry_later.append((len(coverage), shop))
            coverage.append(coverage_row(shop, status="circuit open"))
            print(f"[{shop['name']}] circuit breaker open for this host, skipped: {e}")
        except NotStarted:
            unreached.append(shop)
        except crawler.BudgetExceeded:
            if ahead:
                # The shops after this one were read at the same time and may
                # well have finished. Stopping here would throw them away.
                unreached.append(shop)
                continue
            unreached = [s for s in order[i:] if s.get("verified", True)]
            remaining = [s["name"] for s in unreached]
            print(
                f"MAX_REQUESTS_PER_RUN ({crawler_client.max_requests}) reached mid-run; "
                f"not reached this run: {', '.join(remaining)}"
            )
            break
        except crawler.UpstreamError as e:
            error_count += 1
            code = getattr(e, "status_code", None)
            if code not in NO_RETRY_STATUSES:
                retry_later.append((len(coverage), shop))
            if code in REFUSAL_STATUSES:
                refused_shops.append(f"{shop['name']} (HTTP {code})")
                coverage.append(coverage_row(shop, status=f"refused {code}"))
                print(f"[{shop['name']}] refused us: HTTP {code}. Not retried -- "
                      f"a shop answering 'no' is answered by not going there")
            elif code in NOT_THERE_STATUSES:
                # Reported as `unreachable` this read as a network fault
                # someone could wait out, and mesbourgognes' configured
                # new-arrivals path answered 404 on every sweep while the
                # shop counted as covered. A door that is not there is a
                # path to correct, and nobody but a human can correct it.
                missing_paths.append(f"{shop['name']} (HTTP {code})")
                coverage.append(coverage_row(shop, status=f"missing {code}"))
                print(f"[{shop['name']}] the configured path is not there: "
                      f"HTTP {code}. Not retried, and not an outage -- this is "
                      f"a path to correct")
            else:
                coverage.append(coverage_row(shop, status="unreachable"))
                print(f"[{shop['name']}] unreachable: {e}")
        except Exception as e:
            error_count += 1
            coverage.append(coverage_row(shop, status="parse error"))
            print(f"[{shop['name']}] parse error: {e}")

    if ahead:
        ahead.close()
        if unreached:
            print(f"Out of {'time' if out_of_time() else 'requests'}; not reached "
                  f"this run: {', '.join(s['name'] for s in unreached)}")

    # Second pass. A first-pass failure is not evidence a shop is down: three
    # of the list answered a hand probe minutes after a run called them
    # unreachable, and a shop reported unreachable contributes nothing to the
    # digest, nothing to the price pool, and a "watched but found nowhere"
    # line it did not earn. Retried only once, only at the end, and only when
    # the first pass actually finished -- if the run already ran out of budget
    # or clock, spending what is left on a shop that failed instead of one
    # never opened is the wrong trade.
    if retry_later and not unreached:
        for idx, shop in retry_later:
            if (MAX_RUN_SECONDS > 0 and time.monotonic() - started
                    >= MAX_RUN_SECONDS - RETRY_CLOCK_RESERVE_SECONDS):
                print(f"[{shop['name']}] not retried: out of time for a second pass")
                continue
            if crawler_client.request_count >= crawler_client.max_requests:
                print(f"[{shop['name']}] not retried: out of request budget")
                continue
            crawler_client.reopen(shop["url"])
            try:
                hits = read(shop)
            except Exception as e:
                print(f"[{shop['name']}] retry failed too: {e}")
                continue
            # Replace the failure row in place rather than appending: two rows
            # for one shop would double-count it in every coverage total.
            coverage[idx] = coverage_row(shop, hits)
            absorb(shop, hits)
            error_count = max(0, error_count - 1)
            recovered.append(shop["name"])
            print(f"[{shop['name']}] recovered on retry, {len(hits)} hit(s) from "
                  f"{hits.products_parsed} product(s)")

    # The bottles we watch, on the shops whose walk was cut short.
    #
    # TRUNCATED means some of this shop's pages went unread -- the budget
    # bound, the pager outran MAX_PAGES_PER_SHOP, a category died -- and the
    # few dozen URLs we actually care about were on those pages last time. The
    # coverage row is left alone: it describes the catalogue walk, and this is
    # not one. What it found is reported as its own note.
    #
    # Only shops that answered, and only URLs this run has not already seen. A
    # shop that refused us, was blocked, or was never reached is not somewhere
    # to spend what little is left -- that budget belongs to a shop nobody has
    # read once, which is the same trade the retry pass makes.
    rechecked = []
    if watchlist:
        seen_now = {h.get("url") for h in all_hits}
        by_name = {s["name"]: s for s in order}
        for row in coverage:
            shop = by_name.get(row["shop"])
            if row.get("status") != "TRUNCATED" or shop is None:
                continue
            pending = [(u, e) for u, e in watchlist.items()
                       if e.get("shop") == row["shop"] and u not in seen_now]
            if not pending:
                continue
            found, missing = recheck_watchlist(shop, pending, crawler_client)
            if not (found or missing):
                continue
            absorb(shop, ShopResult(
                found, products_parsed=len(found) + len(missing),
                sold_out=missing))
            rechecked.append(
                f"{row['shop']}: {len(found)} of {len(pending)} watched "
                f"URL(s) re-read after a TRUNCATED walk")
            print(f"[{row['shop']}] re-checked {len(pending)} watched URL(s) "
                  f"the truncated walk did not reach: {len(found)} listed, "
                  f"{len(missing)} sold out")

    # A shop the run never got to needs a row of its own. Without one it
    # simply vanishes from the table -- and the table is the one place that
    # answers "did we look at all", so a missing row is the exact shape of
    # the failure it was built to expose.
    for shop in unreached:
        coverage.append(coverage_row(shop, status="not reached"))

    table = coverage_table(sorted(coverage, key=lambda r: -r["products"]))
    print()
    for line in table:
        print(line)
    print()
    # Beside the table rather than only in the digest: the budget is what
    # bounds coverage, and reading it off the PAGES column misses the
    # robots.txt fetches, the documents and the redirect hops.
    print(f"Requests spent: {crawler_client.request_count} of "
          f"{crawler_client.max_requests}.")
    # Not written by a hot pass: it would replace a 17-row table describing
    # every shop's whole catalogue with a handful of rows describing one page
    # each, and coverage.json exists to answer "does what we read match what
    # the shop actually sells". A hot pass cannot answer that and must not
    # appear to.
    if not DRY_RUN and not HOT:
        COVERAGE_PATH.write_text(json.dumps(coverage, indent=2, sort_keys=True))

    print(f"{len(all_hits)} raw producer match(es) this run.")
    if silent_shops and not HOT:
        print(f"DRIFT: {len(silent_shops)} verified shop(s) parsed no products at "
              f"all: {', '.join(silent_shops)}. Their fixtures parse fine, so the "
              f"adapter has stopped reading them.")
    # Three states, not two. A producer stocked at three shops and sold out
    # at all three used to be reported identically to one whose alias is
    # broken -- and the second is the only one worth acting on.
    found = {h["producer"] for h in all_hits}
    sold_out_only = [
        f"{p} [{', '.join(sorted(sold_out_shops[p]))}]"
        for p in PRODUCERS if p not in found and p in sold_out_shops
    ]
    unseen = [p for p in PRODUCERS if p not in found and p not in sold_out_shops]
    # "Found nowhere" means an alias that matches nothing, and it can only
    # mean that when every shop was actually read. With shops unreached the
    # same list also holds producers whose shop the run never opened, which
    # is how a budget cut-off turned into an accusation against the aliases.
    # Both surfaces must carry the qualification: the email did and the log
    # did not, so a budget-bound run printed the bare accusation to the one
    # place you actually read while bringing shops online.
    unseen_title = ("Watched but found nowhere" if not unreached else
                    f"Watched but found nowhere in the "
                    f"{len(coverage) - len(unreached)} shop(s) read")
    # A hot pass has no grounds for any of the three. "Found nowhere" means an
    # alias that matches nothing, and it can only mean that when every shop
    # was read to the end; near-misses are drawn from the same corpus; and a
    # producer absent from a new-arrivals strip is a producer who released
    # nothing today, not one who is sold out everywhere. Printed hourly off
    # one page each, they would accuse the watchlist every hour.
    if sold_out_only and not HOT:
        print(f"Matched but sold out everywhere ({len(sold_out_only)}): "
              f"{', '.join(sold_out_only)}")
    if unseen and not HOT:
        print(f"{unseen_title} ({len(unseen)}): {', '.join(unseen)}")
    if empty_pages:
        print(f"Own page found and listing nothing ({len(empty_pages)}): "
              f"{', '.join(empty_pages)}")
    misses = [] if HOT else near_misses(unseen, near_corpus)
    if misses:
        print(f"Alias near-misses ({len(misses)}): {'; '.join(misses)}")
    if error_count:
        print(f"{error_count} shop(s) had errors this run.")
    if skipped_count:
        print(f"{skipped_count} shop(s) skipped as unverified placeholders.")
    if not verified_names:
        print("No verified shops configured -- nothing to evaluate or notify on.")

    # Reference prices are read off the crawl, not typed in. Record this
    # run's listings *before* evaluating so a wine seen at three shops this
    # hour is already comparable this hour -- the store is a memory across
    # runs, not a prerequisite for one.
    pricebook = evaluate.load_pricebook()
    format_multipliers = {
        int(k): v for k, v in
        ((pricebook.get("defaults") or {}).get("format_multipliers") or {}).items()
    }
    aliases = market.aliases_by_producer(PRODUCERS)

    # What hunt.py found beyond these shops, read back as ordinary hits so the
    # prices, the sell-outs and the one email work the same way for them. Not
    # on a hot pass, which has not looked at any of them. The watchlist and
    # the notes above stay about the shops we crawl.
    crawled_hits = list(all_hits)
    found_doc = finds.load()
    says = finds.delivery_of(found_doc)
    ledger_rows = list(coverage)
    if not HOT:
        web_hits, web_sold, web_rows = finds.rows(found_doc)
        all_hits += web_hits
        sold_out_rows += web_sold
        ledger_rows += web_rows
        print(f"{len(web_hits)} hit(s) carried in from the wider search.")

    # Reference prices come from the shops we chose. A shop found by search may
    # resell above auction, and one such price makes every other dear bottle
    # look like a bargain.
    web_shops = {shop for shop, entry in says.items() if entry.get("web")}
    ours = {shop["name"] for shop in SHOPS}
    store = market.load_observations()
    store["records"] = [r for r in store.get("records") or []
                        if r.get("shop") in ours or "." not in (r.get("shop") or "")]
    # Every price verdict rests on this pool, and losing it is silent by
    # construction: load_observations returns an empty store for a missing
    # file and for a corrupt one alike, so a run that lost it is green, emails
    # on schedule, and quietly classifies everything NOREF -- which from the
    # inbox is indistinguishable from a week when no shop stocked a match.
    # It is carried between runs by actions/cache, which is best-effort and
    # evictable, so this is a real state, not a hypothetical one.
    pool_before = len(store.get("records") or [])
    sized = [evaluate.evaluate_hit(hit, pricebook) for hit in all_hits]
    fresh = [o for o in (market.observation(h, format_multipliers, aliases)
                         for h in sized if h["shop"] not in web_shops) if o]
    store = market.merge(store, fresh)
    print(f"{len(fresh)} listing(s) recorded; {len(store['records'])} in the reference pool "
          f"({pool_before} carried in from previous runs).")
    lost_pool = []
    if not pool_before and any(r.get("status") in ("ok", "TRUNCATED") for r in coverage):
        lost_pool = [
            "the observed price pool arrived empty, so every verdict this run "
            "rests on this run's own crawl alone -- expect NOREF. It is "
            "rebuilt from here; if this repeats, the run state is not "
            "surviving between runs"]
        print(f"POOL: {lost_pool[0]}")

    evaluated = evaluate.evaluate_hits(all_hits, pricebook, store, aliases)

    # What these bottles sold out at, and what they fetch at auction, decide
    # whether a premium is worth paying. Its own file and its own cache entry:
    # see ledger.py for why none of this may touch seen.json or the pool.
    def evaluate_row(row):
        return evaluate.evaluate_hit(row, pricebook, store, aliases)

    settings, auctions, auction_faults = worth.load_auctions()
    # Ahead of the public file, so the owner's own figure wins a tie.
    private, private_faults = worth.load_private()
    # The list on the board, sealed, outranks both.
    saved, saved_faults = cutoffs.load()
    typed = private + auctions
    auctions = saved + typed
    auction_faults = auction_faults + private_faults + saved_faults
    print(f"Cutoffs: {sum(e.get('max') is not None for e in saved)} on the list.")
    for fault in auction_faults:
        print(f"AUCTIONS: {fault}")
    book = ledger.load()
    book["listings"] = finds.clean_ledger(book["listings"], found_doc)
    print(f"{len(book['listings'])} listing(s) carried in the ledger.")
    book = ledger.record_run(book, all_hits, sold_out_rows, ledger_rows, sweep=HOT)
    ours = finds.chosen_only(book["listings"], {s["name"] for s in SHOPS})
    worth.attach(evaluated, ours, auctions, aliases,
                 format_multipliers, evaluate_row, settings["edge"])
    rows = {k: evaluate_row(e) for k, e in book["listings"].items()}
    worth.attach(rows.values(), ours, auctions, aliases,
                 format_multipliers, evaluate_row, settings["edge"])
    for batch in (evaluated, [r for k, r in rows.items() if book["listings"][k]["state"] == "in"]):
        finds.judge_prices(batch, rows.values(), web_shops, format_multipliers)
    finds.explain(evaluated, found_doc, says)
    dear = sum(bool(h.get("dear")) for h in evaluated)
    unpriced = sum(bool(h.get("unpriced")) for h in evaluated)
    print(f"Kept out of the email: {dear} bottle(s) for their price, "
          f"{unpriced} found with nothing to compare them with.")
    board_fault = []
    if not DRY_RUN:
        ledger.save(book)
        published = board.publish(
            board.build(book, rows, PRODUCERS, settings["edge"],
                        worth.group(rows, aliases), auction_faults,
                        says, found_doc, saved=saved, sizes=format_multipliers,
                        cuvees=cutoffs.listing(rows, saved, typed, aliases,
                                               format_multipliers, web_shops)),
            os.environ.get("SITE_PASSPHRASE"))
        print(published)
        # A page that quietly stops updating looks like a quiet market.
        if published.startswith(board.NOT_PUBLISHED):
            board_fault = [published]

    # A dry run must leave no trace, exactly as it leaves seen.json alone.
    #
    # Nor does a hot pass. The pool is reference data and a new-arrivals strip
    # is a biased slice of a shop; a brand-new bottle's reference comes from
    # *other* shops anyway, so recording our own hot observation cannot help
    # classify it. Keeping the pool out of the hot path also keeps one more
    # file out of the actions/cache race between the two workflows.
    if not DRY_RUN and not HOT:
        market.save_observations(store)
        # Written from the full pass only. A hot pass reads one surface per
        # shop, so the URLs it did not see are not absent -- they were never
        # looked for, and pruning on that basis would forget the whole list.
        save_watchlist(merge_watchlist(watchlist, crawled_hits))
    # Written by both passes, unlike everything above it: the sweep's whole
    # signal at a stated-total shop is "has this number moved since last
    # time", so a sweep that read the number and did not record it would
    # compare against a stale one for ever. A full pass refreshes it from the
    # real walk. DRY_RUN writes nothing, as everywhere else.
    if not DRY_RUN:
        for row in coverage:
            total = row.get("products_total")
            if total:
                totals[row["shop"]] = total
        meta = dict(totals.get(TOTALS_META_KEY) or {})
        meta["last_sweep_at" if HOT else "last_full_at"] = _now_iso()
        if HOT:
            meta["surface_ok"] = surface_ok
        totals[TOTALS_META_KEY] = meta
        save_totals(totals)

    # Which shops we actually read, so a bottle missing from a shop we never
    # reached is not announced as a restock when the shop comes back.
    shops_read = {r["shop"] for r in ledger_rows
                  if r.get("status") in ("ok", "TRUNCATED")}
    # A cuvee the pricebook could not place sits in a band by default, and a
    # default band is a guess: it is how a negoce bottle at a negoce price
    # reads as a domaine bargain. Flipping the default the other way silences
    # real bottles instead, so the band stays and the guess is named -- which
    # is also the only mechanism by which the curated cuvee lists ever get
    # completed.
    unplaced = sorted({
        f"{h.get('producer')}: {(h.get('cuvee') or h.get('title') or '')[:60]}"
        for h in evaluated
        if h.get("line_basis") == "default for this producer"})

    if HOT:
        # A hot pass alerts on one thing: a product URL never recorded before.
        #
        # That filter is the safety mechanism as much as the policy.
        # notify._update_state stamps `last_seen_at` for every in-stock hit,
        # alerted or not, and _came_back refuses to call a bottle "back" when
        # that stamp is newer than ABSENT_DAYS. So a hot pass that merely
        # *looked at* a bottle it already knew would restamp its presence and
        # silently destroy the restock alert -- which CLAUDE.md calls the most
        # valuable alert this scraper sends, and which is the normal case for
        # a grower allocated in a few dozen bottles. Handing notify only
        # never-seen hits means nothing known is ever passed in, so nothing
        # known can be restamped. Drops, restocks and reclassifications stay
        # with the full pass, which has the whole catalogue to judge them on.
        #
        # Every note below describes a property of a complete crawl, so a hot
        # pass carries none of them.
        state = notify.load_state()
        fresh = [h for h in evaluated if notify.item_key(h) not in state]
        print(f"Hot pass: {len(fresh)} never-seen listing(s) of "
              f"{len(evaluated)} matched.")
        write_step_summary(table, {}, evaluated)
        if not fresh and not FORCE_REPORT:
            # No email, and so no state write and no recap. The weekly recap
            # is the full pass's promise that the pipeline is alive; a hot
            # pass must not reset its clock or send it.
            #
            # FORCE_REPORT is the documented exception: a run a human pressed
            # a button for always answers, because silence from a run you
            # asked for reads as a dead scraper. It reports the empty table
            # and marks nothing as alerted, exactly as it does on a full pass.
            print("Hot pass: nothing newly listed -- silent run is valid.")
            return
        # A short, enumerated set of notes, and no others. The rule is that a
        # hot pass must not say anything only a complete crawl can know --
        # "found nowhere", "sold out everywhere", DRIFT, near-misses, a
        # coverage table -- because printed off one page each they would
        # accuse the watchlist every sweep. Every line below is instead a
        # fact about *this sweep*: what it spent, when the last one ran, and
        # the two ways a surface can be covered on paper and carry nothing.
        # Withholding those is how seven shops went unswept with nothing
        # anywhere saying so, so the exception is deliberate and bounded.
        sweep_notes = {
            "Requests spent": [f"{crawler_client.request_count} of "
                               f"{crawler_client.max_requests}"],
            "Time since the last sweep": _since_last_sweep(
                carried_meta, dry_run=DRY_RUN),
            "Configured path is not there -- correct it": missing_paths,
            "Swept, but the surface carried no products": barren_surfaces,
            "Bottle watch was not updated": board_fault,
        }
        # shops_read is empty on purpose. It is what stamps _meta.shops, the
        # "were we actually looking" guard behind _came_back, and reading a
        # new-arrivals strip is not reading this shop.
        notify.run_digest(fresh, dry_run=DRY_RUN, force=FORCE_REPORT,
                          shops_read=(), tables=None, notes=sweep_notes)
        return

    notes = {
        "Shops that returned nothing": silent_shops,
        "Blocked by a bot challenge": blocked_shops,
        # Named separately from an outage on purpose: nothing in this repo
        # will make a 403 go away, so the only useful next step is a human
        # deciding whether the shop stays on the list.
        "Refused us -- not retried": refused_shops,
        # Separate from an outage on purpose: waiting does not fix a 404, and
        # a shop whose configured path is gone is covered on paper only.
        "Configured path is not there -- correct it": missing_paths,
        "Swept, but the surface carried no products": barren_surfaces,
        "Matched but sold out everywhere": sold_out_only,
        unseen_title: unseen,
        # Said beside "found nowhere" rather than instead of it: both are
        # true, and only together do they distinguish an alias that matches
        # nothing from a grower page that is empty today.
        "Own page found and listing nothing": empty_pages,
        "Shops not reached this run": [s["name"] for s in unreached],
        "Reference pool": lost_pool,
        "Your price figures that were skipped": auction_faults,
        "Bottle watch was not updated": board_fault,
        "Cuvees priced by a default band, needing a line": unplaced,
        "Alias near-misses": misses,
        "Read incompletely -- new arrivals the catalogue misses": off_catalogue_shops,
        # A shop that only answers on the second attempt is working, and that
        # is worth saying rather than hiding: it reads as a clean row in the
        # coverage table, so without this line the flakiness is invisible
        # until the day the retry fails too and the shop looks newly broken.
        "Failed once, read on retry": recovered,
        # A cut-short walk is already a TRUNCATED row; this says what was
        # done about the bottles on the pages it did not reach.
        "Watched bottles re-read after a cut-short walk": rechecked,
        # Display only. A quiet market and a dead trigger send the same
        # number of emails -- none -- so the run says out loud when it last
        # looked at all.
        "Time since the last sweep": _since_last_sweep(
            carried_meta, dry_run=DRY_RUN),
        # The budget is what bounds coverage, so a run that is approaching it
        # should say so before the shop at the end of the rotation goes dark.
        "Requests spent": [f"{crawler_client.request_count} of "
                           f"{crawler_client.max_requests}"],
        # The residual, measured rather than asserted: a shop read every 15
        # minutes through a strip is only covered to the extent the strip
        # carries what we hunt.
        "Hits the 15-minute sweep would have missed": surface_misses,
        "Wider search": [found_doc["problem"]] if found_doc.get("problem") else [],
        "On Bottle watch only": [
            f"{dear} overpriced, {unpriced} with nothing to compare the price with"]
        if dear or unpriced else [],
    }
    # Before the email, so the run's own page carries the result even when the
    # digest is empty, capped, or never sent at all.
    write_step_summary(table, notes, evaluated)
    posts = finds.news(found_doc)
    notify.run_digest(evaluated, dry_run=DRY_RUN, force=FORCE_REPORT,
                      shops_read=shops_read,
                      tables={"Shop coverage": table}, notes=notes, posts=posts)
    # After the send, for the reason seen.json is: a failed email must not
    # use up the news.
    if posts and not DRY_RUN:
        for post in posts:
            post["mailed"] = True
        finds.save(found_doc)


if __name__ == "__main__":
    main()
