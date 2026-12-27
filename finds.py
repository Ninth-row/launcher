"""finds.json: what the search beyond our shops has turned up (hunt.py), in the
shapes the rest of the run works with.

A file and a cache entry of its own, like the ledger's: losing it costs a few
days of searching and nothing else.
"""
import datetime as dt
import json
import os
from pathlib import Path

import delivery

FINDS_PATH = Path(os.environ.get("FINDS_PATH", Path(__file__).parent / "finds.json"))

# A find nobody has re-read for this long is not shown as for sale.
BELIEVED_DAYS = 4
# An older post is not news, whenever the index got to it.
POST_NEWS_DAYS = 14
POSTS_PER_EMAIL = 12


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
    return doc


def save(doc, path=None):
    Path(path or FINDS_PATH).write_text(
        json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n")


def believed(wine, now):
    return age_days(wine.get("checked"), now) <= BELIEVED_DAYS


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
                   "matched_alias": alias, "listed_at": None}
            (hits if wine["state"] == "in" else sold).append(row)
    return hits, sold, [{"shop": h, "status": "ok", "products": n} for h, n in sorted(hosts.items())]


def delivery_of(doc):
    """{shop: what it says about Denmark} for our shops and the found ones."""
    out = {name: {**entry, "web": False} for name, entry in delivery.load_shops().items()}
    for host, entry in doc["hosts"].items():
        out[host] = {k: entry.get(k) for k in ("verdict", "quote", "page", "contact", "checked")}
        out[host]["web"] = True
    return out


def explain(hits, doc, says):
    """Say on each evaluated hit whether it can be sent here. A shop that does
    not deliver keeps its rows in hits.json and in the price pool, and out of
    every email."""
    for hit in hits:
        entry = says.get(hit["shop"]) or {"verdict": "ask"}
        hit["delivery"] = entry
        wine = doc["wines"].get(hit.get("url")) if entry.get("web") else None
        if wine and wine.get("asked"):
            hit["asked"] = wine["asked"]
        if entry["verdict"] == "no":
            hit["alertable"] = False


def news(doc, now=None):
    """Posts that read as a shop's and have not been emailed, newest first."""
    now = now or dt.datetime.now(dt.timezone.utc)
    fresh = [p for p in doc["posts"].values()
             if p["verdict"] == "shop" and not p.get("mailed")
             and age_days(p["posted"], now) <= POST_NEWS_DAYS]
    return sorted(fresh, key=lambda p: p["posted"], reverse=True)[:POSTS_PER_EMAIL]
