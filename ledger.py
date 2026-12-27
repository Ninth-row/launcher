"""Every watched bottle this tracker has seen, including the ones that went.

The reference that matters for a scarce wine is what the *last* bottles sold
at, and nothing here used to keep it: a sold-out listing is deliberately kept
out of seen.json, hits.json and the market pool, because an entry in any of
those silences or distorts the restock alert. So this is a separate file with
one job, and notify.py never reads it. It answers two questions: what did
this bottle cost when it sold out, and what should the board page show.

A listing moves between three states:

  in      buyable on the last complete read of its shop
  sold    the shop still lists it and says it is out of stock
  gone    it vanished from a shop we read to the end, twice running. Shops
          like oenovinia never show sold-out bottles, so there a sale *is* a
          disappearance.

Only a full pass that finished a shop may declare anything gone. A sweep reads
one page per shop, and absence from one page means nothing.
"""
import datetime as dt
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

LEDGER_PATH = Path(os.environ.get("LEDGER_PATH",
                                  Path(__file__).parent / "ledger.json"))

# Sold-out prices are the scarce evidence, and age is shown beside them, so
# they outlive the 180 days an *asking* price is allowed to inform the pool.
KEEP_DAYS = 730
# One missing read is jitter: a product reordered between two pages mid-walk.
MISSES_BEFORE_GONE = 2

RAW_FIELDS = ("shop", "producer", "title", "price", "url", "variant_title",
              "matched_alias", "listed_at", "buy_url")


def listing_key(row):
    """Stable identity for one listing.

    A document shop's URL is the document plus a fragment naming the entry,
    and the document is re-uploaded under a new name. Keyed on the whole URL,
    every upload would read as the entire list selling out and an identical
    one being listed -- and each false sale would become a false reference.
    """
    url = row.get("url") or ""
    parts = urlsplit(url)
    if parts.fragment and ".pdf" in parts.path.lower():
        url = f"document#{parts.fragment}"
    # The producer is in the key because one listing can match two of them.
    return "|".join((row.get("shop") or "", row.get("producer") or "",
                     url, row.get("variant_title") or ""))


def load(path=None):
    """{"listings": ..., "shops": ..., "runs": ...}, empty when lost."""
    try:
        doc = json.loads(Path(path or LEDGER_PATH).read_text())
    except (OSError, ValueError):
        doc = None
    if not isinstance(doc, dict):
        doc = {}
    return {part: doc.get(part) if isinstance(doc.get(part), dict) else {}
            for part in ("listings", "shops", "runs")}


def save(doc, path=None):
    Path(path or LEDGER_PATH).write_text(
        json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n")


def record_run(doc, hits, sold_out, coverage, sweep=False, now=None):
    """One run folded into the whole document."""
    now = now or dt.datetime.now(dt.timezone.utc)
    complete = () if sweep else {r["shop"] for r in coverage
                                 if r.get("status") == "ok" and r.get("products")}
    shops = dict(doc["shops"])
    for row in coverage:
        entry = dict(shops.get(row["shop"]) or {})
        entry["status"] = row["status"]
        if row["status"] in ("ok", "TRUNCATED"):
            entry["read_at"] = now.isoformat()
        if not sweep:
            entry["products"] = row.get("products", 0)
        shops[row["shop"]] = entry
    if not sweep:
        # A full pass has a row for every shop on the list, so a shop without
        # one has left the config.
        live = {r["shop"] for r in coverage}
        shops = {k: v for k, v in shops.items() if k in live}
    return {
        "listings": update(doc["listings"], hits, sold_out, complete, now.date()),
        "shops": shops,
        "runs": {**doc["runs"], "sweep" if sweep else "full": now.isoformat()},
    }


def _depart(entry, state, today):
    """Record what it cost when it went. The price is the last one seen while
    it could be bought, or the one still printed on the sold-out card."""
    entry["state"] = state
    entry["went"] = {"price": entry.get("price"), "date": today}


def update(store, hits, sold_out, complete_shops=(), today=None):
    """Fold one run in and return the new store.

    `complete_shops` names the shops read to the end this run -- not
    TRUNCATED, not failed, and never any on a sweep.
    """
    today = (today or dt.date.today()).isoformat()
    # The first run sees every bottle for the first time, which is not the
    # same as every bottle being new. first_seen stays empty for those.
    baseline = not store
    out = {k: dict(v) for k, v in store.items()}
    seen = set()

    for row, buyable in [(r, True) for r in hits] + [(r, False) for r in sold_out]:
        key = listing_key(row)
        if key in seen and not buyable:
            continue            # in stock elsewhere on the same shop's pages
        seen.add(key)
        entry = out.setdefault(key, {
            "first_seen": None if baseline else today, "history": []})
        was = entry.get("state")
        # A sold-out card that hides its price must not erase the one we know.
        price = row.get("price")
        if price is None:
            price = entry.get("price")
        entry.update({f: row.get(f) for f in RAW_FIELDS})
        entry["price"] = price
        entry["last_seen"] = today
        entry["missed"] = 0
        if price is not None and (not entry["history"]
                                  or entry["history"][-1][1] != price):
            entry["history"] = (entry["history"] + [[today, price]])[-40:]
        if buyable:
            if was in ("sold", "gone"):
                entry["back_on"] = today
            entry["state"] = "in"
        elif was != "sold":
            _depart(entry, "sold", today)

    for key, entry in out.items():
        if key in seen or entry.get("shop") not in complete_shops:
            continue
        entry["missed"] = entry.get("missed", 0) + 1
        if entry.get("state") == "in" and entry["missed"] >= MISSES_BEFORE_GONE:
            _depart(entry, "gone", today)

    cutoff = (dt.date.fromisoformat(today)
              - dt.timedelta(days=KEEP_DAYS)).isoformat()
    return {k: v for k, v in out.items() if v.get("last_seen", "") >= cutoff}
