"""Notification hygiene: one digest email per run, sha256-keyed cooldown
state in seen.json, and the full evaluated hit set in hits.json for the
workflow artifact.

Never one email per hit. A run where nothing newly qualifies sends nothing
and exits 0 -- a silent run is a valid run, not a failure. But a whole week
of them is not distinguishable from a broken one from the inbox, so after
RECAP_DAYS of quiet the run sends a recap of what it can currently see.
"""
import hashlib
import html as html_escape
import json
import os
import smtplib
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import nudge

STATE_PATH = Path(os.environ.get("SEEN_STATE_PATH", Path(__file__).parent / "seen.json"))
HITS_PATH = Path(os.environ.get("HITS_OUTPUT_PATH", Path(__file__).parent / "hits.json"))

COOLDOWN_DAYS = 30
# How long a listing must be gone before coming back counts as news. Runs are
# two-hourly and the crawler caches for six hours, so a day or two of absence
# is jitter -- a rotated budget, a shop that timed out, a page that moved.
# Four days is comfortably past that and still inside the cooldown, which is
# the whole point: a restock is the alert this scraper exists to send.
ABSENT_DAYS = 4
PRICE_DROP_THRESHOLD = 0.10
EMAIL_ROW_CAP = 40
# WORTH is not a classification. It is worth.py's verdict that a bottle above
# its normal price still beats the auction you would otherwise buy it at, and
# it leads because it is the row that cannot wait.
SECTION_ORDER = ["WANTED", "WORTH", "DEAL", "FAIR", "NOREF", "HIGH", "NOALERT"]
HEADINGS = {"HIGH": "Above the usual price", "WORTH": "Worth the premium",
            "WANTED": "Within your cutoff"}

# How long the tracker may stay silent before it says so unprompted. A run
# with no news is right to send nothing, but from the inbox that is
# indistinguishable from expired credentials or a dead adapter.
RECAP_DAYS = 7
DIGEST_SUBJECT = "Wine tracker digest"
RECAP_SUBJECT = "Wine tracker weekly recap"
# A run a human pressed the button for. It answers whatever the state of the
# cooldown, because silence from a run you asked for is indistinguishable
# from a broken one -- and twice now has been read as exactly that.
ONDEMAND_SUBJECT = "Wine tracker report (you asked)"
# seen.json is keyed by sha256 hex, so a non-hex key cannot collide with an
# item, and select_alerts only ever writes keys it computed itself.
META_KEY = "_meta"


def section_of(hit):
    """Which section a row sits in. A premium worth paying moves a hit out of
    "Above the usual price"; a line that never alerts stays where it is."""
    if hit.get("alertable") is not False:
        if hit.get("wanted"):
            return "WANTED"
        if hit.get("signal") == "worth":
            return "WORTH"
    return hit.get("classification")


def cannot_wait(hit):
    """Worth a sound on the phone, not only a line in the inbox."""
    return (section_of(hit) in ("WANTED", "WORTH", "DEAL")
            or hit.get("alert_reason") == "back")


def item_key(hit):
    """sha256(shop + product_url + variant) -- stable identity for a single
    listing, distinct across shops/variants even if the same wine appears
    at more than one shop or in more than one bottle size."""
    raw = f"{hit.get('shop', '')}|{hit.get('url', '')}|{hit.get('variant_title', '')}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_state(path=None):
    path = path or STATE_PATH
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def save_state(state, path=None):
    path = path or STATE_PATH
    path.write_text(json.dumps(state, indent=2, sort_keys=True))


def _parse_iso(ts):
    return datetime.fromisoformat(ts)


def _listed_age(hit, now=None):
    """How long ago the shop says it published this listing, or None.

    Shopify states `published_at` per product in `/products.json`, which the
    run already fetches. For a grower allocated in dozens of bottles the gap
    between "listed four minutes ago" and "listed last month" is the whole
    decision, and the row read identically either way.

    It is also honest in the other direction: a bottle the shop published
    three months ago, reaching the inbox as a *new* listing, says our
    detection was late rather than that the wine is fresh.

    None for every HTML shop, because none of them states a comparable time --
    rendered as nothing rather than guessed. A value that will not parse, or
    one with no timezone, is treated the same way: a malformed timestamp from
    a shop must not be able to break the digest.
    """
    listed = hit.get("listed_at")
    if not listed:
        return None
    try:
        when = _parse_iso(listed)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    minutes = ((now or datetime.now(timezone.utc)) - when).total_seconds() / 60
    if minutes < 0:
        return None          # a shop's clock ahead of ours says nothing
    if minutes < 90:
        return f"{minutes:.0f} min ago"
    if minutes < 48 * 60:
        return f"{minutes / 60:.0f}h ago"
    return f"{minutes / (60 * 24):.0f} days ago"


def _listed_sort_key(hit):
    """Newest listing first, and the undated ones after -- never interleaved.

    ISO strings cannot be compared as text across different UTC offsets, so
    this parses. Only the HTML shops are undated, and `sorted` is stable, so
    they keep the order the classification gave them instead of being guessed
    to either end of time.
    """
    listed = hit.get("listed_at")
    if listed:
        try:
            when = _parse_iso(listed)
        except (TypeError, ValueError):
            when = None
        if when is not None and when.tzinfo is not None:
            return (0, -when.timestamp())
    return (1, 0.0)


def alert_reason(hit, prev, now, shop_last_read=None):
    """new item -> always. A >10% drop since the last alert -> always, too:
    the cooldown is there to stop the digest repeating itself, and a price
    drop is not a repeat. Otherwise the 30-day cooldown blocks re-alerting,
    and past it only a classification improving to DEAL qualifies.

    The drop rule ignoring the cooldown is deliberate and was once the other
    way round. An *unchanged* item never re-alerts either way -- the
    post-cooldown branch also requires news -- so all the 30-day gate ever
    did to a price drop was delay it by up to a month, which is how a live
    tracker goes quiet for weeks while a wine it already reported halves in
    price. Nothing runs away as a result: the comparison is against
    `last_alerted_price`, which every alert resets, so a decline alerts once
    per further -10% step and a round trip alerts not at all.

    Classification stays behind the cooldown on purpose. It is derived from
    the observed market pool, which moves every hour as other shops are
    crawled, so DEAL -> FAIR -> DEAL flapping is realistic in a way a price
    round trip is not."""
    # A line configured never to alert. The hit is still in hits.json and in
    # the digest table -- Ganevat's negoce-from-outside-the-Jura is a real
    # listing worth seeing, it is just never news at any price, because its
    # price says nothing about the domaine bottles we are actually hunting.
    if hit.get("alertable") is False:
        return None

    # Seen before and never mailed is still news: it was too dear, or nothing
    # said what it ought to cost, and now it has come within reach.
    if prev is None or not prev.get("last_alerted_at"):
        return "new"

    last_alerted_price = prev.get("last_alerted_price")
    price = hit.get("price")
    # A price that was read wrongly until now did not fall; we learned to read.
    price_dropped = (
        not hit.get("corrected")
        and last_alerted_price is not None
        and price is not None
        and price <= last_alerted_price * (1 - PRICE_DROP_THRESHOLD)
    )
    if price_dropped:
        return "drop"

    if _came_back(prev, now, shop_last_read):
        return "back"

    # Once per listing, and past the cooldown on purpose: the bottle was
    # already reported, but not that it is worth its premium. It turns true
    # when the price falls or a human adds an auction range, never by the
    # market pool drifting, so it cannot flap the way DEAL can.
    if hit.get("signal") == "worth" and not prev.get("worth_alerted"):
        return "worth"

    # The same, for the price the owner named.
    # Setting a cutoff on the list is not news about bottles already emailed.
    # Coming down to it is.
    if hit.get("wanted") and not prev.get("wanted_alerted") and not (
            hit.get("limit_listed") and (prev.get("last_alerted_price") or 0) <= hit["limit"]):
        return "wanted"

    last_alerted_at = prev.get("last_alerted_at")
    if last_alerted_at and (now - _parse_iso(last_alerted_at)).days < COOLDOWN_DAYS:
        return None

    return ("deal" if (hit.get("classification") == "DEAL"
                       and prev.get("last_classification") != "DEAL") else None)


def should_alert(hit, prev, now, shop_last_read=None):
    """Kept as the boolean the tests and callers read."""
    return alert_reason(hit, prev, now, shop_last_read) is not None


def _came_back(prev, now, shop_last_read):
    """Was this listing gone, and is it back?

    The restock is the alert CLAUDE.md calls the most valuable one this
    scraper sends, and it was almost never fired. A sold-out listing is
    deliberately never persisted -- but nothing *erases* it either, so its
    entry sat in seen.json with `last_alerted_at` from the day it was first
    found. Coming back a fortnight later, it was no longer new, had not
    dropped 10%, and was inside the 30-day cooldown: silent. For growers
    allocated in a few dozen bottles, that gap is the normal case, so the
    promise was kept only for a bottle absent longer than a month.

    Presence is timestamped, absence never is -- `last_seen_at` is written
    for every in-stock hit, so a sold-out listing still writes nothing.

    `shop_last_read` is the shop's *previous* successful read, taken before
    this run stamps its own. It is what separates "the bottle was gone" from
    "we were not looking": after a shop is unreachable for a week, every
    listing on it looks absent, and without this the shop coming back would
    announce its whole shelf as restocked. One run re-stamps them quietly,
    and absence is measured against a shop we were actually reading.
    """
    last_seen_at = prev.get("last_seen_at")
    if not last_seen_at or not shop_last_read:
        return False
    if (now - _parse_iso(last_seen_at)).days < ABSENT_DAYS:
        return False
    return (now - _parse_iso(shop_last_read)).days < ABSENT_DAYS


def _update_state(state, hit, key, alerted, now):
    entry = dict(state.get(key, {}))
    # Presence, stamped for every in-stock hit whether it alerted or not.
    # Absence is never recorded -- a sold-out listing does not reach here at
    # all -- so this stays inside the rule that nothing about a sold-out
    # bottle is persisted, while still letting a return be recognised.
    entry["last_seen_at"] = now.isoformat()
    if alerted:
        entry["last_alerted_price"] = hit.get("price")
        entry["last_alerted_at"] = now.isoformat()
        entry["last_classification"] = hit.get("classification")
        if hit.get("signal") == "worth":
            entry["worth_alerted"] = True
        if hit.get("wanted"):
            entry["wanted_alerted"] = True
    elif hit.get("corrected") and entry.get("last_alerted_price") is not None:
        entry["last_alerted_price"] = hit.get("price")
    state[key] = entry
    return state


def _hold_back(updated, previous, held):
    """Undo the alert mark for hits the email is not going to show.

    Marking an item alerted is what silences it for 30 days, and the body is
    capped at EMAIL_ROW_CAP rows. One live run had 79 alert-worthy hits: 40
    were printed, all 79 were marked, and the other 39 -- real finds, never
    shown to anyone -- went quiet for a month with only the hits.json
    artifact to show they had ever existed.

    The previous entry is restored wholesale, including deleting a key that
    was not there before. Leaving a half-entry behind is worse than either:
    with a `last_seen_at` but no `last_alerted_at` the hit is no longer new,
    is past no cooldown, and can only re-alert by turning into a DEAL -- so a
    held-back FAIR or NOREF would never be reported at all.
    """
    for hit in held:
        key = item_key(hit)
        if key in previous:
            updated[key] = previous[key]
        else:
            updated.pop(key, None)
    return updated


def select_alerts(hits, state=None, now=None, shops_read=()):
    """Decide which hits are alert-worthy this run, and return the updated
    state. last_seen_at is refreshed for every hit seen, alerted or not, so a
    return from absence is measured from when the bottle was last on a shelf.
    A price drop is measured against last_alerted_price, which only an alert
    writes -- that is what makes a decline alert once per further -10% step
    rather than on every wobble.

    `shops_read` names the shops this run actually read. Their previous read
    times are taken *before* being restamped, because that is what tells a
    bottle that was gone from a shop we could not reach -- see `_came_back`.
    """
    now = now or datetime.now(timezone.utc)
    state = {} if state is None else dict(state)
    meta = dict(state.get(META_KEY) or {})
    reads = dict(meta.get("shops") or {})

    alerting = []
    for hit in hits:
        key = item_key(hit)
        prev = state.get(key)
        reason = alert_reason(hit, prev, now, reads.get(hit.get("shop")))
        if reason:
            hit["alert_reason"] = reason
            hit["previous_price"] = (prev or {}).get("last_alerted_price")
            hit["last_seen_at"] = (prev or {}).get("last_seen_at")
            alerting.append(hit)
        state = _update_state(state, hit, key, bool(reason), now)

    for shop in shops_read:
        reads[shop] = now.isoformat()
    if reads:
        meta["shops"] = reads
        state[META_KEY] = meta
    return alerting, state


def reason_phrase(hit):
    """Why this row is in the email, in the reader's terms.

    Three genuinely different pieces of news were rendered identically: a
    bottle seen for the first time at EUR 60 read exactly like one that fell
    from EUR 100 to EUR 60. The drop rule is the one this file argues hardest
    for -- it deliberately ignores the cooldown -- and it was invisible in the
    thing the reader actually receives.
    """
    reason = hit.get("alert_reason")
    if reason == "drop":
        was = hit.get("previous_price")
        price = hit.get("price")
        if was and price:
            return f"down {(1 - price / was) * 100:.0f}% from EUR {was:.0f}"
        return "price dropped"
    if reason == "back":
        since = hit.get("last_seen_at")
        if since:
            days = (datetime.now(timezone.utc) - _parse_iso(since)).days
            return f"back in stock, gone {days} days"
        return "back in stock"
    if reason == "deal":
        return "now a deal"
    if reason == "worth":
        return "now worth its premium"
    if reason == "wanted":
        return "now within your cutoff"
    if reason == "new":
        age = _listed_age(hit)
        return f"new listing, {age}" if age else "new listing"
    return ""


def compared_price(hit):
    """(what you pay, the figure actually scored, the reference, its noun).

    Two pricing paths reach this table and they do not put the same thing in
    `price`. The market path scales its reference by the format multiplier, so
    a magnum's expected price is a magnum price and the raw listing price is
    the right thing to compare it with. The band path does the opposite: it
    converts the listing to a per-750 equivalent and scores that against a
    per-750 band -- and the row printed the raw price against the band anyway,
    then worked out a percentage between two numbers that are not comparable.

    The 23 August digest printed

        DEAL | Ganevat | Le Pt'iot Roukin 2023 Magnum | 1500ml | EUR 89 | EUR 80

    which reads as costing more than its reference while being called a deal.
    The comparison actually made was 38.70 against 80. evaluate.py has
    recorded price_750_eur for exactly this purpose since the band was
    written, and its comment says so; nothing had ever read it.

    price_750_eur is set only on the band path, so its presence is what
    distinguishes the two, and a bundle leaves it None because an unknown
    number of bottles has no per-bottle price.
    """
    price = hit.get("price")
    per750 = hit.get("price_750_eur")
    ref = hit.get("expected_price")
    if per750 is not None:
        return price, per750, ref, "band"
    return price, price, ref, "ref"


def _money(hit):
    """The price cell: what you pay, and the figure it was judged by when
    those differ. They differ for every format that is not a 750ml bottle."""
    price, compared, ref, noun = compared_price(hit)
    if price is None:
        text = hit.get("asked") or "EUR ?"
    elif compared is not None and abs(compared - price) >= 0.5:
        text = f"EUR {price:.0f} (EUR {compared:.0f}/750ml)"
    else:
        text = f"EUR {price:.0f}"
    if ref:
        text += f" vs EUR {ref:.0f} {noun}"
        if compared is not None:
            text += f" ({compared / ref - 1:+.0%})"
    return text


def format_row(hit):
    status = hit.get("classification", "NOREF") + ("*" if hit.get("caveat") else "")
    money = _money(hit)
    size = hit.get("size_label") or f"{hit.get('size_ml', 750)}ml"
    cuvee = hit.get("cuvee") or hit.get("title", "")
    producer = hit.get("producer", "")
    # The alias that fired is the whole diagnosis for a misattribution --
    # three estates were reported under the wrong producer, each caught only
    # by someone recognising the name and opening the shop.
    alias = hit.get("matched_alias")
    if alias:
        producer = f"{producer} [{alias}]"
    # Where the reference came from is the difference between "cheaper than
    # three other shops" and "cheaper than a number someone guessed once".
    basis = hit.get("reference_basis") or "no reference"
    if hit.get("signal_why"):
        basis = f"{hit['signal_why']} | {basis}"
    why = " | ".join(x for x in (reason_phrase(hit), delivery_line(hit)) if x)
    why = f"{why} | " if why else ""
    return (f"{status:<5} | {producer} | {cuvee} | {size} | {money} | "
            f"{why}{basis} | {hit.get('url', '')}")


def recap_due(state, now, every_days=RECAP_DAYS):
    """True when nothing has been emailed for `every_days`. The clock is
    reset by any digest, not only by a recap -- the promise is "you hear from
    it at least weekly", not "you get an extra email weekly"."""
    last = (state.get(META_KEY) or {}).get("last_recap_at")
    if not last:
        return True
    return (now - _parse_iso(last)).total_seconds() >= every_days * 86400


def _stamp_recap(state, now):
    meta = dict(state.get(META_KEY) or {})
    meta["last_recap_at"] = now.isoformat()
    state[META_KEY] = meta
    return state


def order_hits(hits):
    """Strongest news first, by classification.

    Shared by the body, the HTML part and the subject line so all three lead
    with the same hit -- a subject naming one wine and a body opening with
    another reads as two different runs.
    """
    ordered = []
    for section in SECTION_ORDER:
        # Freshest first within the section. The classification still decides
        # the section, because a DEAL listed yesterday beats a FAIR listed a
        # minute ago -- but inside one section the bottle that just appeared
        # is the one with stock left, and it was previously last if the shop
        # happened to return it last.
        ordered.extend(sorted(
            (h for h in hits if section_of(h) == section),
            key=_listed_sort_key))
    return ordered


def _shorten(text, limit):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def subject_for(base, hits):
    """Put the news in the subject line, and put it first.

    A constant subject makes every run look alike in the inbox, so triage
    means opening the mail. The news leads because a phone shows roughly the
    first 35 characters of a subject and nothing more: with the kind in front,
    "Wine tracker digest: 3 deals -" fills that on its own and the wine never
    appears. The kind still travels, at the end, where the three sorts of mail
    stay distinguishable without spending the space that matters.

    An empty forced report says "nothing matched" outright -- that mail exists
    precisely so silence cannot be mistaken for a delivery failure.
    """
    if not hits:
        return f"nothing matched · {base}"
    lead = order_hits(hits)[0]
    deals = sum(1 for h in hits if h.get("classification") == "DEAL")
    head = _plural(deals, "deal") if deals else _plural(len(hits), "hit")
    head = {"WORTH": "worth it", "WANTED": "within your cutoff"}.get(section_of(lead), head)
    wine = " ".join(x for x in (
        lead.get("producer", ""),
        _shorten(lead.get("cuvee") or lead.get("title") or "", 30),
    ) if x)
    price = f" EUR {lead['price']:.0f}" if lead.get("price") is not None else ""
    rest = f" +{len(hits) - 1} more" if len(hits) > 1 else ""
    return f"{head} — {wine}{price}{rest} · {base}"


POSTS_HEADING = "Posted by shops on Instagram"
POSTS_LEDE = ("These may never be listed online. The board writes the message asking for "
              "price, availability and delivery to Denmark.")


def post_line(post):
    who = post.get("account") or (f"@{post['handle']}" if post.get("handle") else "")
    said = ", ".join(f"\u201c{w}\u201d" for w in post.get("said") or [])
    return " · ".join(x for x in (who, f"posted {post['posted'][:10]}", said) if x)


def subject_for_posts(posts):
    names = sorted({p for post in posts for p in post["producers"]})
    more = f" and {len(names) - 2} more" if len(names) > 2 else ""
    return f"{DIGEST_SUBJECT}: a shop posted {', '.join(names[:2])}{more}"


def _post_html(post):
    return (f'<div style="{_H["row"]}"><a href="{_esc(post["url"])}" style="{_H["name"]}">'
            f'{_esc(", ".join(post["producers"]))}</a>'
            f'<p style="{_H["meta"]}">{_esc(_shorten(post["caption"], 160))}</p>'
            f'<p style="{_H["note"]}">{_esc(post_line(post))}</p></div>')


def delivery_line(hit):
    """What the shop says about sending it here, when that is not a plain yes."""
    entry = hit.get("delivery") or {}
    verdict = entry.get("verdict")
    if verdict not in ("likely", "ask"):
        return None
    said = f": \u201c{entry['quote']}\u201d" if entry.get("quote") else ""
    if verdict == "likely":
        return f"Delivers in Europe, Denmark not named{said}"
    return f"Ask whether it delivers to Denmark{said}"


def build_digest_body(alerting_hits, notes=None, recap=False, on_demand=False,
                      tables=None, posts=()):
    ordered = order_hits(alerting_hits)
    shown = ordered[:EMAIL_ROW_CAP]

    lines = []
    if on_demand:
        lines += [
            "You asked for this run, so here is everything currently matched, "
            "new or not. Nothing below has been marked as alerted, so a real "
            "find or price drop will still reach you on its own.",
            "",
        ]
    elif recap:
        lines += [
            f"Weekly recap. Nothing new and nothing more than "
            f"{PRICE_DROP_THRESHOLD:.0%} cheaper in the last {RECAP_DAYS} days, so "
            f"this is everything currently matched rather than a set of fresh "
            f"finds -- and confirmation that the tracker is still running.",
            "",
        ]
    if posts:
        lines += [POSTS_HEADING, POSTS_LEDE]
        lines += [f"{', '.join(p['producers'])} | {post_line(p)} | {p['caption']} | {p['url']}"
                  for p in posts]
        lines.append("")
    if shown or not posts:
        lines += ["STATUS | Producer | Cuvee | Size | Price | Ref | Basis | Link", ""]
    has_caveat = False
    for section in SECTION_ORDER:
        items = [h for h in shown if section_of(h) == section]
        if not items:
            continue
        heading = HEADINGS.get(section, section)
        lines.append(heading)
        for hit in items:
            lines.append(format_row(hit))
            has_caveat = has_caveat or bool(hit.get("caveat"))
        lines.append("")

    if len(ordered) > EMAIL_ROW_CAP:
        kind = "matched" if (recap or on_demand) else "alert-worthy"
        lines.append(f"... {len(ordered) - EMAIL_ROW_CAP} more {kind} hit(s) omitted; see hits.json")

    if has_caveat:
        lines.append("* reference unverified or size/tier confidence low -- treat with caution")

    # Notes are how a silent failure reaches the person rather than only the
    # run log. Rendered only when non-empty, so a clean run gains nothing.
    # A table is rendered a row per line, unlike a note, which is a
    # comma-joined list. Same mechanism otherwise: nothing renders when empty.
    for heading, rows in (tables or {}).items():
        if rows:
            lines.append("")
            lines.append(heading)
            lines.extend(rows)

    for heading, names in (notes or {}).items():
        if names:
            lines.append("")
            lines.append(f"{heading} ({len(names)}): {', '.join(names)}")

    return "\n".join(lines).rstrip() + "\n"


def _esc(text):
    return html_escape.escape(str(text or ""))


# Inline styles only, and no image, script or webfont. Mail clients strip
# <style> blocks unpredictably and remote content is what puts a new sender in
# a junk folder -- which this project has already spent an evening escaping.
_H = {
    # The background is declared, and it is load-bearing. Every colour here is
    # a dark ink chosen for a light page, but the page was never given one --
    # so a client in dark mode darkened the canvas underneath and left the ink
    # alone, and `name` (#241c22 on near-black) became invisible. That is the
    # producer and cuvee, the only tappable element and the only thing in the
    # row naming the bottle: the digest rendered as forty price fragments
    # attached to nothing. An inline background on the outermost element gives
    # the content its own light surface whatever the client does with the body,
    # which `pre` below has always had. Declaring one without the other is the
    # whole bug, so a colour added here needs a surface to sit on.
    "wrap": "font:15px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
            "color:#241c22;background:#ffffff;max-width:640px;padding:16px",
    "lede": "margin:0 0 18px;color:#6b5f66;font-size:14px",
    "sect": "margin:22px 0 8px;font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#8c2f4a",
    "row": "padding:10px 0;border-top:1px solid #ddd5dc",
    "name": "font-weight:600;font-size:15px;color:#241c22;text-decoration:none",
    "meta": "margin:3px 0 0;font-size:13px;color:#6b5f66",
    "note": "margin:2px 0 0;font-size:12px;color:#918790",
    "pre": "font:12px/1.45 ui-monospace,Menlo,Consolas,monospace;background:#f2eff2;padding:10px;overflow-x:auto;white-space:pre",
    "foot": "margin-top:26px;padding-top:10px;border-top:1px solid #ddd5dc;font-size:12px;color:#918790",
}


def _hit_html(hit):
    """One hit as a block, ordered by the decision it supports.

    The wine is the link, so the URL stops being a column that wraps across
    four lines on a phone; the price sits next to the reference with the gap
    already worked out, because subtracting two numbers is not the reader's
    job.
    """
    producer = _esc(hit.get("producer", ""))
    alias = hit.get("matched_alias")
    # The alias that fired is the whole diagnosis for a misattribution.
    label = f"{producer} [{_esc(alias)}]" if alias else producer
    cuvee = _esc(_shorten(hit.get("cuvee") or hit.get("title") or "", 80))
    url = _esc(hit.get("url", ""))
    title = f"{label} — {cuvee}" if cuvee else label
    head = (f'<a href="{url}" style="{_H["name"]}">{title}</a>'
            if url else f'<span style="{_H["name"]}">{title}</span>')

    money = (_money(hit) if hit.get("price") is not None or hit.get("asked")
             else "price unknown")
    size = _esc(hit.get("size_label") or f"{hit.get('size_ml', 750)}ml")
    shop = _esc(hit.get("shop", ""))
    # Why this row is here, first: a restock and a first sighting are
    # different news and used to render identically.
    why = _esc(reason_phrase(hit))
    meta = " · ".join(x for x in (why, _esc(money), size, shop) if x)

    lines = [f'<div style="{_H["row"]}">{head}',
             f'<p style="{_H["meta"]}">{meta}</p>']
    if hit.get("signal_why"):
        lines.append(f'<p style="{_H["meta"]}"><b>{_esc(hit["signal_why"])}</b></p>')
    basis = hit.get("reference_basis")
    if basis:
        lines.append(f'<p style="{_H["note"]}">{_esc(basis)}</p>')
    if delivery_line(hit):
        lines.append(f'<p style="{_H["note"]}">{_esc(delivery_line(hit))}</p>')
    if (hit.get("delivery") or {}).get("web"):
        lines.append(f'<p style="{_H["note"]}">Found by search. Not one of your shops, '
                     f'so check it before paying.</p>')
    if hit.get("caveat"):
        lines.append(f'<p style="{_H["note"]}">Reference unverified, or size/tier '
                     f'confidence low — treat with caution.</p>')
    if hit.get("buy_url"):
        lines.append(f'<p style="{_H["meta"]}"><a href="{_esc(hit["buy_url"])}">'
                     f'Straight to checkout</a></p>')
    lines.append("</div>")
    return "".join(lines)


def build_digest_html(alerting_hits, notes=None, recap=False, on_demand=False,
                      tables=None, posts=()):
    """The HTML half of the mail. The plain text half stays authoritative.

    Sent alongside the text part rather than instead of it: a text client
    still gets the version this project has always sent, and the diagnostics
    keep their alignment by staying in a <pre>.
    """
    ordered = order_hits(alerting_hits)
    shown = ordered[:EMAIL_ROW_CAP]
    deals = sum(1 for h in alerting_hits if h.get("classification") == "DEAL")

    out = [f'<div style="{_H["wrap"]}">']
    if on_demand:
        lede = ("You asked for this run, so this is everything currently matched, "
                "new or not. Nothing here has been marked as alerted.")
    elif recap:
        lede = (f"Weekly recap: nothing new and nothing more than "
                f"{PRICE_DROP_THRESHOLD:.0%} cheaper in {RECAP_DAYS} days. "
                f"Everything currently matched, and confirmation the tracker runs.")
    else:
        lede = (f"{deals} deal(s) among {len(alerting_hits)} alert-worthy hit(s).")
    if shown or not posts:
        out.append(f'<p style="{_H["lede"]}">{_esc(lede)}</p>')
    if posts:
        out.append(f'<div style="{_H["sect"]}">{_esc(POSTS_HEADING)} ({len(posts)})</div>'
                   f'<p style="{_H["note"]}">{_esc(POSTS_LEDE)}</p>')
        out.extend(_post_html(p) for p in posts)

    if not shown and not posts:
        out.append(f'<p style="{_H["meta"]}">Nothing matched at all this run. '
                   f'That is a real answer, not a failure — but if it repeats, '
                   f'check the coverage table below.</p>')

    for section in SECTION_ORDER:
        items = [h for h in shown if section_of(h) == section]
        if not items:
            continue
        heading = HEADINGS.get(section, section)
        out.append(f'<div style="{_H["sect"]}">{_esc(heading)} ({len(items)})</div>')
        out.extend(_hit_html(h) for h in items)

    if len(ordered) > EMAIL_ROW_CAP:
        kind = "matched" if (recap or on_demand) else "alert-worthy"
        out.append(f'<p style="{_H["note"]}">… {len(ordered) - EMAIL_ROW_CAP} more '
                   f'{kind} hit(s) omitted; see hits.json in the run artifact.</p>')

    # Diagnostics last and quiet: they are not why the mail was opened, but
    # they are how a silent failure reaches a person at all.
    for heading, rows in (tables or {}).items():
        if rows:
            out.append(f'<div style="{_H["sect"]}">{_esc(heading)}</div>')
            out.append(f'<div style="{_H["pre"]}">'
                       + "\n".join(_esc(r) for r in rows) + "</div>")
    for heading, names in (notes or {}).items():
        if names:
            out.append(f'<p style="{_H["foot"]}"><b>{_esc(heading)}</b> '
                       f'({len(names)}): {_esc(", ".join(names))}</p>')

    out.append("</div>")
    return "".join(out)


class NotConfigured(Exception):
    """SMTP credentials are missing, so the digest cannot be delivered."""


def send_email(body, subject=DIGEST_SUBJECT, html=None):
    missing = [k for k in ("GMAIL_SENDER", "GMAIL_APP_PASSWORD", "NOTIFY_EMAIL") if not os.environ.get(k)]
    if missing:
        raise NotConfigured(
            f"Cannot send the digest: {', '.join(missing)} not set. "
            "Add them under Settings > Secrets and variables > Actions. "
            "The hits are still in hits.json, and nothing has been marked "
            "as alerted, so they will be re-reported on the next run."
        )
    sender = os.environ["GMAIL_SENDER"].strip()
    # Google shows an app password as four groups of four -- "abcd efgh ijkl
    # mnop" -- and SMTP AUTH sends whatever string it is given, so a password
    # pasted as displayed fails to authenticate for a reason that looks like a
    # wrong password. No app password contains a space, so removing whitespace
    # cannot break a correct one. Same for a stray newline on any of the three,
    # which is easy to acquire pasting into a secrets box on a phone.
    password = "".join(os.environ["GMAIL_APP_PASSWORD"].split())
    recipient = os.environ["NOTIFY_EMAIL"].strip()
    # multipart/alternative, text part first: the order is the preference
    # order, so a text-only client shows the plain body this project has
    # always sent and never a wall of markup. Without an html part the message
    # stays exactly what it was.
    if html:
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(body, "plain"))
        msg.attach(MIMEText(html, "html"))
    else:
        msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(sender, password)
        server.sendmail(sender, [recipient], msg.as_string())


def write_hits_json(all_hits, path=None):
    path = path or HITS_PATH
    path.write_text(json.dumps(all_hits, indent=2, sort_keys=True, default=str))


def run_digest(all_hits, dry_run=False, state_path=None, hits_path=None,
               notes=None, now=None, force=False, tables=None, shops_read=(), posts=()):
    """Full pipeline: decide alerts, write the full hit set to hits.json,
    send at most one email, and only then persist the cooldown state.
    Returns the list of alerting hits.

    Ordering matters. Marking an item "alerted" is what silences it for the
    next 30 days, so it must happen only once the email has actually gone
    out. Saving first meant a dry run consumed the alert -- the following
    real run would find it in cooldown and say nothing -- and a failed send
    (missing SMTP credentials, Gmail down) discarded the find entirely.
    Both are silent misses, which is the failure this scraper exists to
    avoid.

    With nothing to alert on, one of three things happens. Usually: silence,
    which is a valid run. If nothing has been emailed for RECAP_DAYS, the run
    sends a recap of everything currently matched instead -- otherwise a
    correct week of quiet looks exactly like a broken one. And if `force` is
    set -- a run a human explicitly started -- it always reports, cooldown or
    no cooldown, even when there is nothing at all to show. That last case is
    the one place an empty table beats silence: the alternative is a button
    that looks broken every time there is no news.

    Neither the recap nor the forced report marks anything as alerted. They
    are not finds, and marking one would silence a real price drop for 30
    days.
    """
    now = now or datetime.now(timezone.utc)
    state = load_state(state_path)
    alerting, updated_state = select_alerts(all_hits, state, now, shops_read)
    write_hits_json(all_hits, hits_path)

    # A line configured never to alert stays out of every email body, not just
    # the alert list. A recap of "everything currently matched" would otherwise
    # reintroduce it every week, and Ganevat's negoce-from-outside-the-Jura is
    # exactly the row whose price says nothing about the bottles being hunted.
    # It is still in hits.json, which is the run's full record.
    reportable = [h for h in all_hits if h.get("alertable") is not False]

    if alerting:
        # The cap silences what it does not show unless the overflow is held
        # back, so the digest reports the first EMAIL_ROW_CAP in news order
        # and the rest stay unmarked -- they lead the next digest instead of
        # disappearing for 30 days.
        ordered = order_hits(alerting)
        alerting, held = ordered[:EMAIL_ROW_CAP], ordered[EMAIL_ROW_CAP:]
        if held:
            updated_state = _hold_back(updated_state, state, held)
            notes = dict(notes or {})
            notes["Held for the next digest"] = [
                f"{len(held)} further new hit(s), in hits.json now: an email "
                f"shows at most {EMAIL_ROW_CAP} rows and nothing is marked as "
                f"alerted unless it was shown"]
        shown, kind = alerting, {}
        subject = subject_for(DIGEST_SUBJECT, alerting)
    elif force:
        shown, kind = reportable, {"on_demand": True}
        subject = subject_for(ONDEMAND_SUBJECT, reportable)
    elif posts:
        shown, kind = [], {}
        subject = subject_for_posts(posts)
    elif reportable and recap_due(state, now):
        shown, kind = reportable, {"recap": True}
        subject = subject_for(RECAP_SUBJECT, reportable)
    else:
        # Nothing was alerted, so nothing is being silenced; persisting here
        # just refreshes last_seen_at, so a bottle still on the shelf is not
        # later read as having come back from an absence.
        if not dry_run:
            save_state(updated_state, state_path)
        print("No newly alert-worthy hits this run (cooldown or no change) -- silent run is valid.")
        return alerting

    body = build_digest_body(shown, notes, tables=tables, posts=posts, **kind)
    html = build_digest_html(shown, notes, tables=tables, posts=posts, **kind)

    if dry_run:
        print("DRY_RUN=1 set, skipping SMTP send and leaving state untouched.")
        # The log of a public repository is public. Once there is a passphrase
        # the wines belong behind it, in a dry run as in any other.
        if os.environ.get("SITE_PASSPHRASE"):
            print(f"An email with {len(shown)} row(s) would be sent. Not printed "
                  f"here: this log is public.")
        else:
            print(f"{subject} would be:\n")
            print(body)
        return alerting

    send_email(body, subject=subject, html=html)
    # The recap clock is reset by whichever email went out, so a digest and a
    # recap can never both fire for the same stretch of quiet.
    save_state(_stamp_recap(updated_state, now), state_path)
    line = nudge.send(sum(1 for h in alerting if cannot_wait(h)))
    if line:
        print(line)
    if alerting:
        print(f"Sent digest email with {len(alerting)} alert-worthy hit(s).")
    elif force:
        print(f"Run requested by hand; reported {len(all_hits)} currently "
              f"matched hit(s), nothing marked as alerted.")
    elif posts:
        print(f"Sent an email about {len(posts)} new shop post(s).")
    else:
        print(f"Nothing new for {RECAP_DAYS} days; sent a recap of "
              f"{len(all_hits)} currently matched hit(s).")
    return alerting
