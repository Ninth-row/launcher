"""Is a premium worth paying?

`evaluate.py` asks whether a bottle is cheap against what other shops charge.
That is the wrong question for an allocated wine, because by the time it is
found the shops that charged the real price have none left. This asks the
buyer's question instead, from two figures:

  the last price   the cheapest this cuvee and vintage was listed at before it
                   sold out (ledger.py). What it *ought* to cost.
  the auction      the range it sells for once shops have none (auctions.yaml,
  range            entered by a human). What it costs if you miss it.

The case it was written from: sold out at 55, auctions at 125-250, listed at
70-90. Well above what it ought to cost, and still worth buying, because the
alternative is 125 at best.

It adds a verdict and never removes a hit. With neither figure it says
nothing, and evaluate.py's classification stands alone.
"""
import os
import re
from pathlib import Path

import yaml

import evaluate
import market
import textnorm

AUCTIONS_PATH = Path(__file__).parent / "auctions.yaml"

# A shop price must sit this far under the *bottom* of the auction range. The
# worked example puts the edge between 90 (72% of 125, a buy) and 125 itself.
DEFAULT_EDGE = 0.75
# Within this of the last price is the last price, not a premium.
RELEASE_TOLERANCE = 1.05
# With no auction figure, beyond this multiple of the last price nothing we
# know supports paying it.
STEEP_MULTIPLE = 2.0

LABELS = {
    "worth": "Worth the premium",
    "release": "At the last price",
    "check": "Check auctions first",
    "market": "No better than auction",
    "over": "Overpriced",
}


def verdict(price, last=None, low=None, high=None, edge=DEFAULT_EDGE):
    """The whole rule, on numbers alone. board.html runs a copy of this so a
    range typed into the page answers at once; tests hold the two together."""
    if price is None or price <= 0:
        return None
    if low:
        if price <= low * edge:
            return "worth"
        return "market" if price <= (low + (high or low)) / 2 else "over"
    if last:
        if price <= last * RELEASE_TOLERANCE:
            return "release"
        return "check" if price <= last * STEEP_MULTIPLE else "over"
    return None


# --- which wine is this -----------------------------------------------------
#
# market.same_cuvee asks whether two labels overlap enough to share a price
# pool, and scores every word. That misses the pairs this module lives on:
# "Savagnin Les Rescapes 2021 - Jean-Francois Ganevat" at one shop is "Les
# rescapes, 2021, blanc" at the next, one word in three. A premium is judged
# against a single sold-out bottle, so the test here is of identity: the words
# that *name* the wine must be the same, and whatever else both labels state
# must not contradict.

GRAPES = {"chardonnay", "savagnin", "poulsard", "trousseau", "pinot", "gamay",
          "chenin", "syrah", "gringet", "melon", "aligote"}
STYLES = {"jaune", "macvin", "cremant", "paille", "marc", "ratafia", "fine",
          "champagne", "mousseux", "coteaux"}
RANKS = {"grand", "premier", "cru", "villages", "vieilles", "vignes"}
COLOURS = {"blanc", "blanche", "blancs", "rouge", "rouges", "rose", "white",
           "red", "orange"}
# Left over from shop titles and stock lists; none of them names a wine.
NOISE = {"mag", "vie", "eau", "sec", "brut", "annee", "millesime", "aop",
         "jean", "francois",
         # What a shop says about the sale and not about the wine.
         "sold", "negoce", "club", "members", "only", "soixante", "quinze",
         "under", "veil", "yeast"}
# First names a shop puts beside the grower's. Any of them can also be a wine
# ("Julien en Billat" is a Ganevat), so each counts for its own estate only.
GIVEN = {"Labet": {"alain", "charline", "julien", "romain"},
         "Roumier": {"georges", "christophe"},
         "Ganevat": {"fanfan"}, "Overnoy/Houillon": {"adeline"}}
# People who turn a grower's name into another line's. Anything else that
# stands in front of the name is the wine: "Les Noels de Montbenault Richard
# Leroy" is written without a comma.
PEOPLE = {"anne", "jean", "francois", "jf", "pierre", "emmanuel", "renaud",
          "adeline", "loic", "corentin", "et"}
PLACES = market.APPELLATION_WORDS - GRAPES - STYLES - RANKS


# One wine under three names, and a 50 cl one: "Vieux Savagnin Ouillé", "VSO"
# and both at once. "Savagnin Ouillé" without the "vieux" is another bottle.
VSO_RE = re.compile(r"\bv\.?\s?s\.?\s?o\b\.?|\bvieux savagnin(?: ouille?s?)?\b")


# One wine, spelled in ways no rule about endings covers.
SPELLINGS = ((re.compile(r"\bsul\W?q\b"), "sulq"), (re.compile(r"\bvielles\b"), "vieilles"),
             (re.compile(r"\bcoteaux champenois\b"), "coteaux"))


def _words(text):
    return re.findall(r"[a-z0-9]*[a-z]{2,}", textnorm.strip_accents(text))


def _fold(word):
    """Grands/grandes, chalasse/chalasses, rescapes/rescapees: shops do not
    agree on the ending, and the ending never decides which wine it is."""
    return re.sub(r"e?e?s?$", "", word) or word


def identity(text, producer, names=(), line=None, size_ml=750, extra=""):
    """What a label says about which wine this is."""
    seg = market.segment(text, producer, names)
    # Overnoy is written "Pierre Overnoy", "Overnoy-Houillon" and "Emmanuel
    # Houillon", all one estate. Words that belong to the producer's own
    # aliases say nothing; any other name on the label ("Anne et ...") does.
    own = set(_words(" ".join([producer, *names]))) | GIVEN.get(producer, set())
    # "Arbois Pupillin Poulsard Emmanuel Houillon" puts the wine in front of
    # the name, and segment() takes it for part of the name.
    seg = " ".join(w for w in _words(seg) if w in own | PEOPLE)
    text = VSO_RE.sub(" vso savagnin ", textnorm.strip_accents(text))
    for spelled, usual in SPELLINGS:
        text = spelled.sub(usual, text)
    if line is None:
        line = " ".join(w for w in _words(seg) if w not in own)
    # Whole words only. market.cuvee_tokens removes the producer phrase by
    # substring, which takes the "et" of "Anne et ..." out of "Sommet".
    tokens = set()
    for word in _words(text):
        # Not "nature": here it is as often "vin nature" as it is Savagnin.
        tokens.update((market.SYNONYMS.get(word, word) if word != "nature"
                       else word).split())
    tokens = {t for t in tokens if not t[0].isdigit()}      # "62cl", "75cl"
    tokens -= market.STOPWORDS | own | set(_words(seg))
    named = tokens - GRAPES - STYLES - RANKS - COLOURS - PLACES - NOISE
    return {
        "producer": producer, "line": line,
        "name": frozenset(_fold(w) for w in named),
        "grapes": tokens & GRAPES, "styles": tokens & STYLES,
        "ranks": tokens & RANKS, "places": tokens & PLACES,
        "colour": evaluate.colour_of(text),
        "vintage": market.parse_vintage(f"{text} {extra}"),
        "size_ml": size_ml or 750,
    }


def _agree(a, b):
    """Two sets agree unless both say something and nothing is shared."""
    return not a or not b or bool(a & b)


def same_wine(a, b):
    """Vintage is the caller's business; everything else is here."""
    if a["producer"] != b["producer"] or a["name"] != b["name"]:
        return False
    if a["styles"] != b["styles"] or a["ranks"] != b["ranks"]:
        return False
    if a["colour"] and b["colour"] and a["colour"] != b["colour"]:
        return False
    if a["name"]:
        return _agree(a["grapes"], b["grapes"])
    # No name at all, only a grape or a style: "Poulsard", "Vin Jaune". Then
    # that word is the wine, and both labels have to say it.
    return (bool(a["grapes"] | a["styles"]) and a["grapes"] == b["grapes"]
            and _agree(a["places"], b["places"]))


REGIONS = {"jura", "france", "loire", "bourgogne", "champagne", "vin", "aoc", "aop",
           "table", "cotes", "cote"}


def same_cuvee(a, b):
    """same_wine for the owner's list, where one figure should cover a cuvee
    however shops write it. What one label leaves out is no difference: an old
    vines cuvee is often listed without the words. What two labels both say
    still has to agree, and a label that names nothing has to match in full."""
    if a["producer"] != b["producer"] or a["name"] != b["name"]:
        return False
    if a["colour"] and b["colour"] and a["colour"] != b["colour"]:
        return False
    # Champagne is where every wine of a Champagne grower is from.
    styles = [x["styles"] - {"champagne"} for x in (a, b)]
    if styles[0] != styles[1]:
        return False
    if a["name"]:
        # Premier cru is a different wine from the village. Grand cru and old
        # vines are words left off.
        first = ["premier" in x["ranks"] for x in (a, b)]
        return first[0] == first[1] and _agree(a["grapes"], b["grapes"])
    # The domaine's vin jaune and the negoce's share every word but the line.
    if bool(a.get("negoce")) != bool(b.get("negoce")) or a["ranks"] != b["ranks"]:
        return False
    places = [x["places"] - REGIONS for x in (a, b)]
    if styles[0]:
        return _agree(a["grapes"], b["grapes"]) and _agree(*places)
    if a["grapes"] or b["grapes"]:
        return a["grapes"] == b["grapes"] and _agree(*places)
    return places[0] == places[1] and a["colour"] == b["colour"]


# --- auction figures --------------------------------------------------------

def load_private(text=None):
    """The same entries from the secret MY_PRICES, which only the owner sees:
    what someone would pay is theirs, and auctions.yaml is public. An entry
    may carry `max`, the most they would pay, with or without a range.

    Problems name the entry by number and never quote it, because they are
    printed in a log that anyone can read.
    """
    text = os.environ.get("MY_PRICES", "") if text is None else text
    if not text.strip():
        return [], []
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return [], ["MY_PRICES is not valid YAML, so none of it was used"]
    wines = doc.get("wines") if isinstance(doc, dict) else doc
    if not isinstance(wines, list):
        return [], ["MY_PRICES must be a list of wines"]
    entries, problems = [], []
    for n, raw in enumerate(wines, 1):
        if _fault(raw):
            problems.append(f"MY_PRICES entry {n} could not be used")
        else:
            entries.append(raw)
    return entries, problems


def load_auctions(path=None):
    """(settings, usable entries, problems). A bad entry is reported and
    skipped: a typo in one line must not cost a run, and must not be silent."""
    path = Path(path or AUCTIONS_PATH)
    try:
        doc = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError:
        return {"edge": DEFAULT_EDGE}, [], []
    except yaml.YAMLError as e:
        return {"edge": DEFAULT_EDGE}, [], [f"auctions.yaml is not valid YAML: "
                                            f"{str(e).splitlines()[0]}"]
    problems, entries = [], []
    if not isinstance(doc, dict):
        return {"edge": DEFAULT_EDGE}, [], ["auctions.yaml is not a mapping"]
    edge = doc.get("edge", DEFAULT_EDGE)
    if not _number(edge) or not 0 < edge <= 1:
        problems.append(f"edge must be between 0 and 1, got {edge!r}")
        edge = DEFAULT_EDGE
    wines = doc.get("wines") or []
    if not isinstance(wines, list):
        return {"edge": edge}, [], problems + ["wines must be a list"]
    for n, raw in enumerate(wines, 1):
        fault = _fault(raw)
        if fault:
            problems.append(f"entry {n}: {fault}")
        else:
            entries.append(raw)
    return {"edge": edge}, entries, problems


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _fault(e):
    if not isinstance(e, dict):
        return "not a mapping"
    if not isinstance(e.get("producer"), str) or not isinstance(e.get("cuvee"), str):
        return "needs a producer and a cuvee"
    who = identity(e["cuvee"], e["producer"])
    if not (who["name"] or who["grapes"] or who["styles"]):
        return f"cuvee {e['cuvee']!r} names nothing to match"
    if e.get("max") is not None and not (_number(e["max"]) and e["max"] > 0):
        return "max must be a price"
    if e.get("max") is not None and e.get("low") is None and e.get("high") is None:
        pass
    elif not _number(e.get("low")) or not _number(e.get("high")):
        return "needs numeric low and high"
    elif not 0 < e["low"] <= e["high"]:
        return f"low {e['low']} is not below high {e['high']}"
    if e.get("vintage") is not None and not isinstance(e["vintage"], int):
        return "vintage must be a year, or left out for any vintage"
    if e.get("size_ml") is not None and not isinstance(e["size_ml"], int):
        return "size_ml must be a whole number"
    return None


def limit_for(me, entries, multipliers, aliases=None):
    """The most the owner would pay for this bottle, in its format, or None."""
    found = cutoff(me, entries, multipliers, aliases)
    return found and found[0]


def cutoff(me, entries, multipliers, aliases=None):
    """(the most the owner would pay, whether it is from their list), or None.
    Nought is an answer: never. A figure taken back on the list is one too,
    and an older one in MY_PRICES must not step into its place."""
    found = _entry_for(me, [e for e in entries if e.get("max") is not None
                            or e.get("kind") == "cut"], multipliers, aliases)
    if found is None or found[0].get("max") is None:
        return None
    return round(found[0]["max"] * found[1], 2), "at" in found[0]


def speaks_for(e, me, aliases=None):
    """Whether an entry is about this cuvee, whatever its vintage. One saved
    from the list was typed beside every spelling of the wine at once; one
    written by hand is held to the words it was written with."""
    if e["producer"] != me["producer"]:
        return False
    if "at" not in e:
        return same_wine(me, identity(e["cuvee"], e["producer"]))
    return same_cuvee(me, {**identity(e["cuvee"], e["producer"],
                                      (aliases or {}).get(e["producer"], ())),
                           "negoce": e.get("line") == "negoce"})


def auction_for(me, entries, multipliers, aliases=None):
    """The range for this bottle, in this bottle's format, or None."""
    found = _entry_for(me, [e for e in entries if e.get("low")
                            or e.get("kind") == "auction"], multipliers, aliases)
    if found is None or not found[0].get("low"):
        return None
    e, scale = found
    lot = e.get("size_ml") or 750
    return {"low": round(e["low"] * scale, 2), "high": round(e["high"] * scale, 2),
            "source": e.get("source"), "checked": str(e.get("checked") or "") or None,
            "scaled": lot != me["size_ml"], "any_vintage": e.get("vintage") is None}


def _entry_for(me, entries, multipliers, aliases=None):
    """(the entry that speaks for this bottle, what its figures scale by).

    An entry for the right vintage beats one for any vintage, and one for the
    right format beats one that needs converting. A range entered for one
    vintage is never borrowed for another. The list on the board outranks what
    was pasted into a secret or a file.
    """
    size, best = me["size_ml"], None
    for e in entries:
        if (e.get("vintage") is not None and e["vintage"] != me["vintage"]) \
                or not speaks_for(e, me, aliases):
            continue
        rank = ("at" in e, e.get("vintage") is not None, (e.get("size_ml") or 750) == size,
                e.get("at") or 0)
        if best is None or rank > best[0]:
            best = (rank, e)
    if best is None:
        return None
    e = best[1]
    lot = e.get("size_ml") or 750
    return e, 1.0 if lot == size else (
        multipliers.get(size, 1.0) / multipliers.get(lot, 1.0))


# --- the last price ---------------------------------------------------------

def _who(row, aliases):
    # evaluate.py settles domaine against negoce for a producer with
    # configured lines, and knows more than the label alone does.
    me = identity(row.get("title", ""), row["producer"],
                  aliases.get(row["producer"], []), row.get("line"),
                  row.get("size_ml"), row.get("variant_title") or "")
    # It is bottled in 50 cl, so a label that states no size is not a 75.
    if "vso" in me["name"] and row.get("size_confidence") == "low":
        me["size_ml"] = 500
    me["negoce"] = (row.get("line") or "").startswith("negoce")
    return me


def index_departures(store, rows, aliases):
    """Every ledger entry that has ever sold out, with its identity worked out
    once rather than once per comparison."""
    out = []
    for key, entry in store.items():
        went, row = entry.get("went") or {}, rows.get(key)
        if went.get("price") and row is not None and not row.get("bundle"):
            out.append({**_who(row, aliases), "price": went["price"],
                        "date": went["date"], "shop": entry["shop"],
                        "url": entry.get("url")})
    return out


def last_price(me, departures, multipliers):
    """The cheapest this cuvee and vintage was listed at before it sold out.

    The same bottle format is used when there is one; otherwise another is
    converted and says so. Two labels that both omit the vintage are compared,
    and that is said too: one of them may be a different year.
    """
    same = [d for d in departures
            if d["vintage"] == me["vintage"] and d["line"] == me["line"]
            and same_wine(me, d)]
    if not same:
        return None

    def here(d):
        if d["size_ml"] == me["size_ml"]:
            return d["price"]
        return (d["price"] * multipliers.get(me["size_ml"], 1.0)
                / multipliers.get(d["size_ml"], 1.0))

    exact = [d for d in same if d["size_ml"] == me["size_ml"]]
    pool = exact or same
    cheapest = min(pool, key=here)
    return {"price": round(here(cheapest), 2), "shop": cheapest["shop"],
            "date": cheapest["date"], "url": cheapest["url"],
            "count": len(pool), "scaled": not exact,
            "no_vintage": me["vintage"] is None}


def explain(price, name, last, auction):
    """One line, for the email and the page alike."""
    if name is None:
        return None
    parts = []
    if last:
        gap = price / last["price"] - 1
        rel = ("level with" if abs(gap) < 0.005 else
               f"{abs(gap):.0%} {'over' if gap > 0 else 'under'}")
        parts.append(f"{rel} the EUR {last['price']:.0f} it last sold out at "
                     f"({last['shop']}"
                     f"{', vintage not stated' if last['no_vintage'] else ''}"
                     f"{', another size converted' if last['scaled'] else ''})")
    if auction:
        parts.append(f"auctions EUR {auction['low']:.0f}-{auction['high']:.0f}")
    elif name in ("check", "over"):
        parts.append("no auction range on file")
    return f"{LABELS[name]}: {', '.join(parts)}"


def attach(hits, store, entries, aliases, multipliers, evaluate_row,
           edge=DEFAULT_EDGE):
    """Add `signal`, `signal_why`, `last_price` and `auction` to each hit.

    `evaluate_row` sizes a ledger row the way evaluate.py sizes a hit, passed
    in so this module does not depend on the pricebook.
    """
    rows = {k: evaluate_row(e) for k, e in store.items()
            if (e.get("went") or {}).get("price")}
    departures = index_departures(store, rows, aliases)
    for hit in hits:
        # A pack holds an unknown number of bottles, so it has no price to
        # compare with anything.
        last = auction = limit = None
        listed = False
        if not hit.get("bundle"):
            me = _who(hit, aliases)
            last = last_price(me, departures, multipliers)
            auction = auction_for(me, entries, multipliers, aliases)
            limit, listed = cutoff(me, entries, multipliers, aliases) or (None, False)
        name = None if hit.get("bundle") else verdict(
            hit.get("price"), (last or {}).get("price"),
            (auction or {}).get("low"), (auction or {}).get("high"), edge)
        hit.update(last_price=last, auction=auction, signal=name, limit=limit, limit_listed=listed,
                   wanted=bool(limit and 0 < (hit.get("price") or 0) <= limit),
                   signal_why=explain(hit.get("price"), name, last, auction))
    return hits


def group(rows, aliases):
    """{key: key of the first listing of the same bottle}, so the page can say
    where else it is and share one auction range between those listings."""
    leaders, out = [], {}
    for key in sorted(rows):
        me = _who(rows[key], aliases)
        out[key] = key
        if rows[key].get("bundle"):
            continue
        for leader, other in leaders:
            if (me["vintage"], me["line"], me["size_ml"]) == (
                    other["vintage"], other["line"], other["size_ml"]) \
                    and same_wine(me, other):
                out[key] = leader
                break
        else:
            leaders.append((key, me))
    return out
