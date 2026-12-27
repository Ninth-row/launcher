"""Instagram posts about wines we hunt: is this a shop with bottles, or a
person who drank one?

Nothing here opens Instagram. Posts arrive from two sanctioned places: a web
search index, which already holds public captions (hunt.py asks it), and Meta's
own Business Discovery API for shops the owner chose to follow, which answers
only for professional accounts and so cannot be pointed at a private person.

What a search index returns is thin: a title, which is how the caption starts,
and an excerpt, which is often lifted from a *different* post on the same page.
So the two are kept apart. A producer named only in the excerpt is a rumour and
says so.

The verdict comes with the words it was based on:

  shop      it reads as someone offering bottles
  maybe     something suggests a shop, not enough to say so
  silent    nothing says either way
  private   it reads as someone drinking, or as a place pouring by the glass
"""
import datetime as dt
import re

import textnorm

HOST = "https://www.instagram.com"
SHORTCODE = re.compile(r"instagram\.com/(?:[\w.]+/)?(?:p|reel|tv)/([A-Za-z0-9_-]{10,12})")
PROFILE = re.compile(r"instagram\.com/(?!p/|reels?/|tv/|explore/|stories/)([\w.]{2,30})/?(?:\?|$)")
_ALPHABET = {c: i for i, c in enumerate(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")}
_EPOCH_MS = 1314220021721       # where the ids inside a shortcode start counting


def posted_at(code):
    """When a post went up, read off its own address."""
    number = 0
    for char in code[:11]:
        number = number * 64 + _ALPHABET[char]
    return dt.datetime.fromtimestamp(((number >> 23) + _EPOCH_MS) / 1000,
                                     dt.timezone.utc)


# (weight, pattern), over text with accents and case removed. A weight of 3
# settles it unless the other side has something as strong.
OFFERING = [
    (3, r"\b(?:nouvel |bel |gros |petit |superbe |joli )?arrivages?\b(?! massif de touristes)"),
    (3, r"\b(?:new|rare|fresh|latest) arrivals?\b|\bjust (?:arrived|landed|in)\b|\b(?:has|have) (?:just )?(?:landed|arrived)\b"),
    (3, r"\bvien(?:t|nent) (?:juste )?(?:d.arriver|de rentrer|d.atterrir)|\bvenons de recevoir\b|\bviens de recevoir\b|\bfraichement arrives?\b"),
    (3, r"\bdisponibles? (?:\w+ ){0,3}(?:en boutique|a la cave|en cave|en magasin|en ligne|sur (?:notre|le) site|en quantite|a la vente|au shop|sur l.eshop)"),
    (3, r"\bavailable (?:\w+ ){0,3}(?:in[- ]?store|in the shop|at (?:our|the) shop|online|to (?:order|buy|purchase|take)|for (?:purchase|sale|delivery))|\bnow available\b"),
    (3, r"\bde retour en (?:stock|cave|boutique)\b|\bback in stock\b|\bin stock\b|\ben stock\b|\bpa lager\b|\bop voorraad\b|\bauf lager\b"),
    (3, r"\b(?:dm|message|mp|mail|email|ecrivez|write)\b.{0,25}\b(?:to order|to reserve|to buy|pour (?:commander|reserver)|for (?:price|order|availab))"),
    (3, r"\bnyankomn|\blige landet\b|\bnetop landet\b|\bpa hylderne\b|\bkan kobes\b|\bnyhed i butikken\b|\beingetroffen\b|\bappena arrivat|\bnuovi arrivi\b|\bdisponibil[ei] in (?:enoteca|negozio)|\bin negozio\b|\brecien llegad|\bdisponibles? en tienda\b"),
    (2, r"\ben boutique\b|\bin[- ]store\b|\bwebshop\b|\bweb ?shop\b|\bonline shop\b|\be-?shop\b|\bon the shelves\b|\bon shelves\b"),
    (2, r"\b(?:quantites? limitees?|limited quantit|tiny quantit|very limited|tres peu de bouteilles|only \d+ (?:\w+ )?(?:left|bottles)|plus que \d+)"),
    (2, r"\b(?:our|new(?:est)?|small|tiny|secured (?:an?|a tiny)) (?:\w+ )?allocation|\ballocation(?: \w+){0,3} (?:has|have) (?:landed|arrived)"),
    (2, r"(?:€|£|\bkr\.?) ?\d{2,4}\b|\b\d{2,4}(?:[.,]\d\d)? ?(?:€|£|eur\b|kr\b|dkk\b|,-)"),
    (2, r"\blink in bio\b|\blien en bio\b|\brdv en boutique\b|\bvenez (?:les |le )?(?:chercher|decouvrir)|\bcome (?:and )?(?:grab|get)|\bswing by\b"),
    (3, r"\bnouvelles? receptions?\b|\bnouveautes? (?:du|de|en|a la)\b|\bbien recu\b|\bsont arrive|\bsur nos etageres\b|\b(?:got|get) our hands on\b|\brecent delivery\b|\bwines? have arrived\b"),
    (2, r"\bnouveaux? .{3,30} (?:a la cave|de chez)\b|\ba retrouver (?:a la|en|des)\b"),
    (2, r"\b(?:small amount|few bottles|handful|petite quantite|quelques bouteilles|selection) .{0,60}\b(?:is|are|now|arriv)|\bnow (?:in|on|at) (?:the|our)\b|\bnouvelles cuvees\b.{0,60}\b(?:avec|du|de)\b"),
    (1, r"\bdisponibles?\b|\bdispos?\b|\bavailable\b|\bnouvelles cuvees\b|\bprecommande|\bpre-?order|\bcaviste\b|\bcoffrets?\b|\bshipping\b|\blivraison\b"),
]
DRINKING = [
    # A customer. Decisive, because the shop's own words are often quoted too.
    (6, r"\b(?:i |just |and |finally )bought\b|\bbought (?:a|an|some|my|this|these|two|three)\b|\bi (?:picked up|found|scored|grabbed)\b|"
        r"\bmy (?:latest )?(?:purchase|haul)\b|\bj'ai (?:achete|trouve|pris|craque)|\bmes achats\b|\bjeg (?:har )?kobt|\bhabe .{0,30}gekauft\b|\bho comprato\b"),
    (3, r"\btasted\b|\bdegust(?:e|ee|es|ation)\b(?! (?:en|a la) (?:boutique|cave))|\btasting ?notes?\b|\bblind tasting\b|\ba l.aveugle\b|\bpremiere fois\b|\bfirst time\b"),
    (3, r"\bopened\b|\bopening\b|\bwe (?:drank|had|popped)\b|\bi (?:had|drank|opened|get)\b|\bi've ever\b|\bj.ai (?:ouvert|bu|goute)|\bbouteille ouverte\b|\bdrikker\b|\bdrak\b|\bdruckit\b|\bgetrunken\b|\bbevuto\b"),
    (3, r"\bwine of the (?:night|day|week)\b|\b(?:of|for) the night\b|\bbucket list\b|\bunicorn (?:wine|bottle)|\bmy (?:favou?rite|notes|second|first|old)\b|\bvisit(?:ed|ing|er)?\b.{0,30}\b(?:domaine|cellar|winemaker|chez)|\bmeeting\b|\bmemories\b|\bthrowback\b"),
    (2, r"\b(?:nose|palate|au nez|en bouche|le nez|naso|naese|nase|gaumen|aromas?|aromatique|notes? of|notes? de|bouquet|finish)\b"),
    (2, r"\b(?:dinner|lunch|diner|dejeuner|middag|aften|soiree|repas|pairing|accord|birthday|anniversaire|friends|amis|friday|weekend|table)\b"),
    (2, r"\bwinelover|\bwinestagram|\binstawine|\b\d{2}(?:/100| ?points?| ?pts)\b|\babsolutely (?:mind|stunning)|\bwhat a (?:bottle|wine|treat)|\blived up to\b|\bdisappoint"),
]
POURING = [
    (3, r"\bby the glass\b|\bau verre\b|\bpa glas\b|\bglasvis\b|\bglasweise\b|\bal calice\b|\bpouring\b|\bpours\b|\bwine ?list\b|\bbottle list\b|\bcarte des vins\b|\bvinkort"),
    (2, r"\brestaurant\b|\bsur place\b|\bbook (?:a|your) table\b|\breservez votre table\b|\bmenu\b|\bchef\b|\bbistro|\bomakase\b"),
]
# Someone giving a bottle away, and a grower talking about their own work.
NEITHER = [(4, r"\bgiveaway\b|\bjeu concours\b|\bconcours\b|\bwin\b.{0,20}(?:wine|bottle)|\bto be won\b|\bharvest(?:ing|ed| time| has| is)\b|#harvest|\bvendanges\b|\bdocumentary\b|\bpodcast\b")]
SHOP_NAME = re.compile(
    r"\b(?:caves?|caviste|vinhandel|wine ?shop|wines?|wein(?:handlung|laden)?|enoteca|bottega|"
    r"vins?|vinotek|vinoteca|cellars?|merchants?|bouteilles?|bottles?|shop|store|epicerie|marchand)\b"
    r"|(?:cave|vins|wines|vin|wine|cellar)s?$|^(?:cave|vins?|wines?)")
PERSON_NAME = re.compile(r"collector|lover|sommelier|notes|diary|blog|geek|drinks|tasting|journey|adventure")

ACCOUNT_IN_TITLE = re.compile(r"^(?P<name>[^|]{2,45}?)(?: \(@[\w.]+\).*)? \| ")
HANDLE = [re.compile(r"\(@([a-z0-9._]{2,30})\)", re.I),
          re.compile(r"comments? - ([a-z0-9._]{2,30}) on [A-Z][a-z]+ \d", re.I),
          re.compile(r"^([a-z0-9._]{3,30}) on [A-Z][a-z]+ \d+, 20\d\d", re.I)]


def _plain(text):
    # Bold and script letters are common in captions; NFKD folds them to ASCII
    # and strip_accents does the rest.
    text = textnorm.strip_accents(text or "").replace("’", "'")
    return re.sub(r"[^\w\s&'€£/,.@#:!?+%-]", " ", text)


def _account(title, excerpt):
    handle = None
    for pattern in HANDLE:
        found = pattern.search(title or "") or pattern.search(excerpt or "")
        if found:
            handle = found.group(1).lower().rstrip(".")
            break
    named = ACCOUNT_IN_TITLE.match(title or "")
    return handle, named.group("name").strip() if named else None


def _is_own(title, excerpt):
    """Whether the excerpt continues this caption or quotes another post.

    One reviewer's sentence turned up under eleven unrelated Allante posts in
    a single search, and read as theirs it filed a shop's "a small amount is
    now ..." under people who drank a bottle.
    """
    words = [w for w in re.findall(r"[^\W_]{2,}", title)][:6]
    return len(words) >= 2 and sum(w in excerpt for w in words) >= max(2, 0.7 * len(words))


def _score(patterns, title, excerpt, trust):
    """Words in the caption's own opening count in full. `trust` is what words
    in the excerpt are worth, which depends on whose they are."""
    total, said = 0, []
    for weight, pattern in patterns:
        found = re.search(pattern, title)
        if found:
            total += weight
        else:
            found = re.search(pattern, excerpt)
            total += weight * trust if found else 0
        if found:
            said.append((weight, found.group(0).strip()))
    return total, [words for _, words in sorted(said, key=lambda s: -s[0])]


def read(title, excerpt, handle=None, followed=False):
    """{"verdict", "said", "against", "handle", "account"} for one caption."""
    found_handle, account = _account(title, excerpt)
    handle = handle or found_handle
    # The name of the account is evidence about the account, not the caption.
    own = title.split(" | ", 1)[1] if account and " | " in title else title
    title_plain, excerpt_plain = _plain(own), _plain(excerpt)
    mine = _is_own(title_plain, excerpt_plain)

    offer, offered = _score(OFFERING, title_plain, excerpt_plain, 1.0 if mine else 0.5)
    drink, drunk = _score(DRINKING, title_plain, excerpt_plain, 1.0 if mine else 0.2)
    pour, poured = _score(POURING, title_plain, excerpt_plain, 1.0 if mine else 0.2)
    other, others = _score(NEITHER, title_plain, excerpt_plain, 1.0 if mine else 0.2)
    names = [_plain(n).replace("_", " ").replace(".", " ").strip() for n in (account, handle) if n]
    if any(PERSON_NAME.search(n) for n in names):
        drink += 2
    elif any(SHOP_NAME.search(n) for n in names):
        offer += 2
        offered.append("the account's name")
    against = drink + pour + other
    if followed and not other:
        # The owner put this account on the list, so who it is is settled and
        # only a post about pouring or drinking needs filtering out.
        offer += 3

    if offer >= 3 and offer > against:
        verdict = "shop"
    elif offer >= 1 and offer >= against * 0.6:
        verdict = "maybe"
    elif against < 1:
        verdict = "silent"
    else:
        verdict = "private"
    # The index joins pieces of a page with "...", and a later piece is often
    # another post. If only such a piece offers anything, that is a maybe.
    if verdict == "shop" and not followed:
        joined = f"{title_plain} . {_plain(re.split(r'[.]{3}|…', excerpt)[0] if mine else '')}"
        if _score(OFFERING, joined, "", 0)[0] < 3:
            verdict = "maybe"
    return {"verdict": verdict, "said": offered[:3],
            "against": (drunk + poured + others)[:3], "continues": mine,
            "handle": handle, "account": account}


LANGUAGES = {
    "fr": r"\b(?:le|la|les|des|une?|est|et|du|avec|pour|dans|vous|nous|sur|chez)\b",
    "da": r"\b(?:og|er|vi|det|til|med|af|en|fra|har|ikke|vin|nu)\b",
    "de": r"\b(?:und|der|die|das|ist|mit|wir|von|aus|ein|eine|nicht)\b",
    "it": r"\b(?:il|di|che|una?|della?|con|per|sono|del|gli|nel)\b",
    "es": r"\b(?:el|los|las|una?|del|con|para|por|que|muy|vino)\b",
    "nl": r"\b(?:het|een|van|en|wij|met|voor|zijn|niet|onze)\b",
    "en": r"\b(?:the|and|of|is|with|our|we|from|this|to|for|are)\b",
}


def language(text):
    plain = _plain(text)
    counts = {code: len(set(re.findall(p, plain))) for code, p in LANGUAGES.items()}
    best = max(counts, key=lambda c: (counts[c], c == "en"))
    return best if counts[best] >= 2 else "en"


def post(result, producer_in, now=None):
    """One search result as a post record, or None when it is not one, or it
    names nobody we watch. `producer_in(text)` returns the producers named."""
    found = SHORTCODE.search(result.get("url") or "")
    page = PROFILE.search(result.get("url") or "")
    if not (found or page):
        return None
    code = found.group(1)[:11] if found else "@" + page.group(1).lower()
    title = re.sub(r"\s+", " ", result.get("title") or "").strip()
    excerpt = re.sub(r"\s+", " ", result.get("description") or "").strip()
    in_title = producer_in(title)
    producers = in_title or producer_in(excerpt)
    if not producers:
        return None
    judged = read(title, excerpt)
    in_title = in_title or judged["continues"]
    if not in_title and judged["verdict"] == "shop":
        judged["verdict"] = "maybe"
    if page and not found:
        # The index sometimes answers with a shop's own page, quoting whatever
        # was posted last. The words are the account's, the date is unknown.
        judged = read(excerpt, "", handle=page.group(1).lower())
        judged["account"] = _account(title + " | ", "")[1] or judged["account"]
        if judged["verdict"] not in ("shop", "maybe"):
            return None
        when = now or dt.datetime.now(dt.timezone.utc)
        return {"code": code, "url": f"{HOST}/{page.group(1)}/", "producers": sorted(producers),
                "posted": when.isoformat(timespec="minutes"), "undated": True,
                "caption": excerpt, "excerpt": "", "secondhand": False, "via": "search",
                "language": language(excerpt), **judged}
    return {"code": code, "url": f"{HOST}/p/{code}/", "producers": sorted(producers),
            "posted": posted_at(code).isoformat(timespec="minutes"),
            "caption": title, "excerpt": excerpt, "secondhand": not in_title,
            "via": "search", "language": language(f"{title} {excerpt}"), **judged}
