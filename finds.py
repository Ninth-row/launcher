"""finds.json: what the search beyond our shops has turned up (hunt.py), in the
shapes the rest of the run works with.

A file and a cache entry of its own, like the ledger's: losing it costs a few
days of searching and nothing else.
"""
import datetime as dt
import json
import os
import statistics
from pathlib import Path
from urllib.parse import urlparse

import delivery
import market

FINDS_PATH = Path(os.environ.get("FINDS_PATH", Path(__file__).parent / "finds.json"))

# A find nobody has re-read for this long is not shown as for sale.
BELIEVED_DAYS = 4
# An older post is not news, whenever the index got to it.
POST_NEWS_DAYS = 14
POSTS_PER_EMAIL = 12
# Raised when hunt.py read prices wrongly. A price the older reader wrote is
# not shown until its page has been opened again.
READER = 2
# Shops the owner left out because they resell rarities above auction. Not
# searched, not opened, and forgotten where they were already on file.
DEAR_SHOPS = ("prestige-cellar.fr",)
# The owner's own example of a premium worth paying is 70-90 for a wine that
# sold out at 55, which is up to 1.64 times. Past this it is not news.
DEAR = 1.7
# Below this many listings of a grower there is no "usual" to compare with.
DEAR_MIN_LISTINGS = 3


def age_days(stamp, now):
    try:
        return (now - dt.datetime.fromisoformat(stamp)).total_seconds() / 86400
    except (TypeError, ValueError):
        return float("inf")


def load(path=None):
    try:
        doc = json.loads(Path(path or FINDS_PATH).read_text())
    except (OSError, ValueError):
        doc = None
    if not isinstance(doc, dict):
        doc = {}
    for part in ("wines", "hosts", "pages", "posts", "looks", "spent"):
        if not isinstance(doc.get(part), dict):
            doc[part] = {}
    for part in ("wines", "pages"):
        doc[part] = {u: v for u, v in doc[part].items() if not left_out(u)}
    doc["hosts"] = {h: v for h, v in doc["hosts"].items() if not left_out(h)}
    doc["waiting"] = [u for u in doc.get("waiting") or [] if not left_out(u)]
    return doc


def left_out(url):
    host = (urlparse(url).netloc or url).lower()
    return any(host == d or host.endswith("." + d) for d in DEAR_SHOPS)


def save(doc, path=None):
    Path(path or FINDS_PATH).write_text(
        json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n")


def believed(wine, now):
    return wine.get("reader") == READER and age_days(wine.get("checked"), now) <= BELIEVED_DAYS


def rows(doc, now=None):
    """(hits, sold out, coverage) in the shapes scraper.main works with."""
    now = now or dt.datetime.now(dt.timezone.utc)
    hits, sold, hosts = [], [], {}
    for url, wine in sorted(doc["wines"].items()):
        if (doc["hosts"].get(wine["shop"]) or {}).get("verdict") == "no" \
                or not believed(wine, now):
            continue
        hosts[wine["shop"]] = hosts.get(wine["shop"], 0) + 1
        for producer, alias in wine["producers"].items():
            row = {"shop": wine["shop"], "producer": producer, "title": wine["title"],
                   "price": wine.get("price"), "url": url, "variant_title": "",
                   "matched_alias": alias, "listed_at": None,
                   "corrected": bool(wine.get("corrected"))}
            (hits if wine["state"] == "in" else sold).append(row)
    return hits, sold, [{"shop": h, "status": "ok", "products": n} for h, n in sorted(hosts.items())]


def delivery_of(doc):
    """{shop: what it says about Denmark} for our shops and the found ones."""
    out = {name: {**entry, "web": False} for name, entry in delivery.load_shops().items()}
    for host, entry in doc["hosts"].items():
        out[host] = {k: entry.get(k) for k in ("verdict", "quote", "page", "contact", "checked")}
        out[host]["web"] = True
    return out


def chosen_only(listings, chosen=()):
    """The ledger without found shops, whose name is their address. Their price
    is never the "last price": one resale selling out at 500 would make the
    next one at 500 look like a bottle at its release price."""
    return {k: e for k, e in listings.items() if e["shop"] in chosen or "." not in e["shop"]}


def clean_ledger(listings, doc):
    """Take out of the ledger what should never have gone in: shops the owner
    left out, and every price from before a page was read properly."""
    out = {}
    for key, entry in listings.items():
        if left_out(entry.get("shop") or ""):
            continue
        wine = doc["wines"].get(entry.get("url"))
        if wine and wine.get("corrected"):
            entry = {**entry, "history": [], "price": wine.get("price")}
            if entry.get("went"):
                entry["went"] = {**entry["went"], "price": wine.get("price")}
        out[key] = entry
    return out


def judge_prices(rows, ours, web, multipliers):
    """Write `dear` on bottles priced far above what they ought to cost, and
    `unpriced` on found ones with nothing to compare them with.

    `ours` is every listing on file at the shops we chose, sold-out ones
    included. A bottle is dear against its own last price, against the same
    wine elsewhere, or against what our shops usually ask for that grower --
    and then only above everything of theirs those shops have listed, so that
    a grand cru is not dear for being one. A found shop where that is most of
    what can be judged is dear altogether.
    """
    usual = {}
    for row in ours:
        if row.get("price") and not row.get("bundle") and row["shop"] not in web:
            usual.setdefault(row["producer"], []).append(
                market.to_750(row["price"], row.get("size_ml") or 750, multipliers))

    def judged(row):
        """The reason, "" when the price is ordinary, None when unknowable."""
        if not row.get("price") or row.get("bundle"):
            return None
        if row.get("signal") == "over" and row.get("auction"):
            return "Dearer than at auction"
        last = (row.get("last_price") or {}).get("price")
        if last:
            times = row["price"] / last
            return f"{times:.1f} times what it last sold out at" if times > DEAR else ""
        basis, ratio = row.get("reference_basis") or "", row.get("ratio")
        if ratio and (basis.startswith("same") or " band: " in basis):
            against = "what other shops ask" if basis.startswith("same") else "the limit in prices.yaml"
            return f"{ratio:.1f} times {against}" if ratio > DEAR else ""
        known = usual.get(row["producer"], [])
        if row["shop"] not in web or len(known) < DEAR_MIN_LISTINGS:
            return None
        price = market.to_750(row["price"], row.get("size_ml") or 750, multipliers)
        times = price / statistics.median(known)
        return (f"{times:.1f} times what your shops usually ask for this grower"
                if times > DEAR and price > max(known) else "")

    found = [(row, judged(row)) for row in rows]
    shops = {}
    for row, why in found:
        if why is not None and row["shop"] in web:
            shops.setdefault(row["shop"], []).append(bool(why))
    for row, why in found:
        said = shops.get(row["shop"], [])
        if not why and sum(said) >= 2 and sum(said) * 2 > len(said):
            why = "This shop asks far more than yours do"
        # What the owner said they would pay is the whole answer. board.html
        # has the same rule.
        limit = row.get("limit")
        if limit is not None:
            if limit == 0:
                row["dear"] = "You asked not to hear about this wine"
            elif (row.get("price") or 0) > limit:
                row["dear"] = f"Over your cutoff of EUR {limit:.0f}"
            continue
        if row.get("wanted") or row.get("signal") in ("worth", "release"):
            continue
        if why:
            row["dear"] = why
        elif why is None and row["shop"] in web:
            row["unpriced"] = True


def explain(hits, doc, says):
    """Say on each evaluated hit whether it can be sent here. A shop that does
    not deliver keeps its rows in hits.json and in the price pool, and out of
    every email. So does a bottle priced far above what it ought to cost, and
    a found one nobody can say that about: the inbox is for bottles the owner
    might buy, and the board shows the rest."""
    for hit in hits:
        entry = says.get(hit["shop"]) or {"verdict": "ask"}
        hit["delivery"] = entry
        wine = doc["wines"].get(hit.get("url")) if entry.get("web") else None
        if wine and wine.get("asked"):
            hit["asked"] = wine["asked"]
        # A cutoff typed on the list is about that very line, so it wakes one
        # prices.yaml keeps silent.
        if hit.get("wanted") and hit.get("limit_listed"):
            hit["alertable"] = True
        if entry["verdict"] == "no" or hit.get("dear") or hit.get("unpriced"):
            hit["alertable"] = False


def news(doc, now=None):
    """Posts that read as a shop's and have not been emailed, newest first."""
    now = now or dt.datetime.now(dt.timezone.utc)
    fresh = [p for p in doc["posts"].values()
             if p["verdict"] == "shop" and not p.get("mailed")
             and age_days(p["posted"], now) <= POST_NEWS_DAYS]
    return sorted(fresh, key=lambda p: p["posted"], reverse=True)[:POSTS_PER_EMAIL]
