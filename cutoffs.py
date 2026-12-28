"""The owner's list: every wine found so far, and the most they would pay.

board.html shows the list and seals what is typed into it with the same
passphrase that seals the board. The Save Cutoffs workflow puts those sealed
bytes on the `limits` branch, a run fetches them, and this module opens them.
Nothing readable is stored anywhere on the way.

A wine here is a cuvee: any vintage, any bottle size, however its shops spell
it. A figure may be for one year of it, and then speaks for that year alone.
"""
import json
import os
import statistics
from collections import Counter
from pathlib import Path

import board
import worth

LIMITS_PATH = Path(os.environ.get("LIMITS_PATH",
                                  Path(__file__).parent / "limits.enc.json"))
UNREAD = ("Your cutoffs could not be opened, so this run did not use them. "
          "Expect emails they would have stopped")


# A wine that ought to cost 55 is worth 70 to 90 when nobody else has it. On a
# dear bottle half as much again is no longer a premium but a resale price, so
# the premium stops growing. And a bottle whose only prices are resale prices
# has to come in well under them to be news.
OVER_USUAL, MOST_OVER = 1.5, 75
UNDER_RESALE = 0.75


def _usable(e):
    if not isinstance(e, dict) or not all(isinstance(e.get(k), str) for k in ("producer", "cuvee")):
        return False
    if not worth._number(e.get("at")) or e.get("line") not in (None, "negoce"):
        return False
    if any(e.get(k) is not None and type(e[k]) is not int for k in ("vintage", "size_ml")):
        return False
    if e.get("kind") == "auction":
        low, high = e.get("low"), e.get("high")
        return low is None or worth._number(low) and worth._number(high) and 0 < low <= high
    # The page's own note that two lines are one wine. It saves the figure
    # under both, so nothing here needs to act on it.
    if e.get("kind") == "same":
        return e.get("to") is None or isinstance(e["to"], str)
    # Nought is a figure: never tell me about this wine. None is one taken back.
    return e.get("kind") == "cut" and (
        e.get("max") is None or worth._number(e["max"]) and e["max"] >= 0)


def load(passphrase=None, path=None):
    """(entries, problems). No file is no list; a file that will not open is a
    problem that has to be said, because the symptom is unwanted email. What
    it says goes into a public log, so it never quotes an entry."""
    path = Path(path or LIMITS_PATH)
    if not path.exists():
        return [], []
    passphrase = os.environ.get("SITE_PASSPHRASE", "") if passphrase is None else passphrase
    try:
        entries = board.unseal(json.loads(path.read_text()), passphrase)["entries"]
        good = [e for e in entries if _usable(e)]
    except Exception:  # a wrong passphrase, cut-off bytes, another format
        return [], [UNREAD]
    bad = len(entries) - len(good)
    return good, [f"{bad} of your cutoffs could not be used"] if bad else []


def _known(me):
    """How much a label says. The fullest are placed first, so that one saying
    only "Grands Teppes" cannot join the white and the red into one wine."""
    return bool(me["colour"]) + bool(me["grapes"]) + bool(me["ranks"])


def _gather(rows, aliases):
    """[[(key, row, what its label says)]], a list for each cuvee."""
    lines = []
    said = {k: worth._who(r, aliases) for k, r in rows.items() if not r.get("bundle")}
    for key in sorted(said, key=lambda k: (-_known(said[k]), k)):
        me = said[key]
        fits = [line for line in lines if all(worth.same_cuvee(me, m) for _, _, m in line)]
        if fits:
            max(fits, key=len).append((key, rows[key], me))
        else:
            lines.append([(key, rows[key], me)])
    return lines


def _nice(price):
    return round(price / 5) * 5 if price >= 30 else round(price)


def suggest(own, resale, auctions):
    """(a cutoff, why, whether it rests on resale prices alone). From what the
    owner's shops charge when they know it. Every figure is for one size."""
    ceiling = min(auctions) * worth.DEFAULT_EDGE if auctions else None
    if own:
        # The cheapest shop sets what it ought to cost, or the second cheapest
        # once there are enough of them for one to be a slip.
        usual = sorted(own)[len(own) > 3]
        price, why = min(usual * OVER_USUAL, usual + MOST_OVER), {"kind": "usual", "price": round(usual, 2)}
    elif resale:
        price, why = min(resale) * UNDER_RESALE, {"kind": "resale", "price": round(min(resale), 2)}
    elif not auctions:
        return None, None, True
    else:
        price = None
    if ceiling and (price is None or ceiling < price):
        price, why = ceiling, {"kind": "auction", "price": min(auctions)}
    return _nice(price), why, why["kind"] == "resale"


def listing(rows, entries, typed, aliases, multipliers, web=()):
    """(the wines for the page, {ledger key: which of them it is}).

    The page is told which saved entries speak for which wine, so that what
    counts as the same wine is settled in one place, worth.py.
    """
    out, of = [], {}
    for line in sorted(_gather(rows, aliases), key=lambda ln: min(k for k, _, _ in ln)):
        for key, _, _ in line:
            of[key] = len(out)
        sizes = Counter(me["size_ml"] for _, _, me in line)
        ml = max(sizes, key=lambda s: (s == 750, sizes[s], -s))
        # Saved under the label that says most, so it finds the right wine
        # again; shown under the plainest one a shop of the owner's has used.
        full = max(line, key=lambda i: (_known(i[2]), -len(i[1].get("title") or ""), i[0]))
        shown = min(line, key=lambda i: (i[1]["shop"] in web, len(i[1].get("title") or ""), i[0]))[1]
        me = {**full[2], "vintage": None, "size_ml": ml}
        by_shop = {}
        for _, row, who in line:
            if row.get("price"):
                by_shop.setdefault(row["shop"], []).append(
                    row["price"] * multipliers.get(ml, 1.0) / multipliers.get(who["size_ml"], 1.0))
        about = [e for e in [*entries, *typed] if any(worth.speaks_for(e, m, aliases) for _, _, m in line)]
        sold_at = [e["low"] * multipliers.get(ml, 1.0) / multipliers.get(e.get("size_ml") or 750, 1.0)
                   for e in about if e.get("low")]
        prices = [p for ps in by_shop.values() for p in ps]
        own = [statistics.median(ps) for shop, ps in by_shop.items() if shop not in web]
        price, why, weak = suggest(own, [p for s, ps in by_shop.items() if s in web for p in ps], sold_at)
        base = worth.cutoff(me, typed, multipliers)
        out.append({
            "producer": me["producer"], "title": shown.get("title") or "",
            "cuvee": shown.get("cuvee") or shown.get("title") or "",
            "save": full[1].get("title") or "", "ml": ml,
            "line": "negoce" if me["negoce"] and not me["name"] else None,
            "titles": sorted({r.get("title") or "" for _, r, _ in line}),
            "quiet": all(r.get("alertable") is False for _, r, _ in line),
            "low": round(min(prices), 2) if prices else None,
            "high": round(max(prices), 2) if prices else None, "shops": len(by_shop),
            "suggest": price, "why": why, "weak": weak,
            "base": base and base[0],
            "entries": [i for i, e in enumerate(entries)
                        if any(worth.speaks_for(e, m, aliases) for _, _, m in line)]})
    return out, of
