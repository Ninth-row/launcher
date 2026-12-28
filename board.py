"""What board.html shows, sealed before it leaves the run.

The repository and its Pages site are public, so the page is a locked door:
board.html is an empty template anyone may load, and the wines arrive as one
encrypted file only the passphrase opens. Nothing is written unencrypted --
with no passphrase set there is simply no board.

Decryption happens in the browser (WebCrypto), so the parameters here and in
board.html have to agree; tests/test_board.py opens one with the other.
"""
import base64
import datetime as dt
import gzip
import json
import os
from pathlib import Path
from urllib.parse import urlparse

import finds
import market

BOARD_PATH = Path(os.environ.get("BOARD_PATH",
                                 Path(__file__).parent / "board.enc.json"))
ITERATIONS = 600_000
# The sealed file is public, so anyone can guess at it offline for as long as
# they like. Length is the whole defence.
MIN_PASSPHRASE = 16
NOT_PUBLISHED = "Board: not published."


def _wine(key, entry, row, group, found=None, cuvee=None):
    state = entry.get("state")
    went = entry.get("went") or {}
    return {
        "id": key, "group": group,
        "producer": row["producer"],
        "title": row.get("title") or "",
        "cuvee": row.get("cuvee") or row.get("title") or "",
        "vintage": market.parse_vintage(
            f"{row.get('title', '')} {row.get('variant_title', '')}"),
        "size": row.get("size_label"),
        "size_guessed": row.get("size_confidence") == "low" and not row.get("bundle"),
        "shop": row["shop"], "url": row.get("url"), "buy": row.get("buy_url"),
        "price": row.get("price"),
        "state": state,
        # Not on the shop's last complete read, but not yet called gone.
        "unconfirmed": state == "in" and entry.get("missed", 0) > 0,
        "first_seen": entry.get("first_seen"),
        "back_on": entry.get("back_on"),
        "listed_at": row.get("listed_at"),
        "went_on": went.get("date") if state != "in" else None,
        "history": entry.get("history") or [],
        "class": row.get("classification"),
        "basis": row.get("reference_basis"),
        "caveat": bool(row.get("caveat")),
        "signal": row.get("signal"),
        "pack": bool(row.get("bundle")),
        "last": row.get("last_price"),
        "auction": row.get("auction"), "limit": row.get("limit"),
        "limit_listed": bool(row.get("limit_listed")),
        # Which line of the owner's list it is, and its size as judged.
        "of": cuvee,
        "alias": row.get("matched_alias"),
        # Kept on the board but never emailed: a silenced line or colour.
        "quiet": row.get("alertable") is False,
        # Found by hunt.py: when the page was last opened, what the shop asks
        # in its own currency, and whether it says the bottle is in stock.
        "checked": found.get("checked") if found else None,
        "asked": found.get("asked") if found else None,
        # Found by search and priced far above our own shops: why.
        "dear": row.get("dear"),
        "stock_stated": found.get("stock_stated", True) if found else True,
    }


POST_FIELDS = ("code", "url", "producers", "posted", "caption", "excerpt", "secondhand",
               "via", "language", "verdict", "said", "against", "handle", "account",
               "first_seen", "undated")


def build(doc, rows_by_key, producers, edge, groups, problems=(), delivery=None,
          finds_doc=None, now=None, cuvees=((), {}), saved=(), sizes=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    delivery, found = delivery or {}, finds_doc or {}
    pages, others = found.get("wines") or {}, found.get("pages") or {}
    shelves = []
    for url, seen in sorted(others.items()):
        shop = urlparse(url).netloc.removeprefix("www.")
        if seen.get("what") == "soldout" and (delivery.get(shop) or {}).get("verdict") != "no":
            shelves.append({"shop": shop, "url": url, "producers": seen["producers"],
                            "at": seen["at"]})
    wines, undelivered = [], 0
    for key, entry in sorted(doc["listings"].items()):
        says = delivery.get(entry.get("shop")) or {}
        page = pages.get(entry.get("url")) if says.get("web") else None
        if entry.get("state") == "in":
            # A bottle that cannot be sent here is not for sale here.
            if says.get("verdict") == "no":
                undelivered += 1
                continue
            if says.get("web") and not (page and finds.believed(page, now)):
                continue
        wines.append(_wine(key, entry, rows_by_key[key], groups[key], page, cuvees[1].get(key)))
    return {
        "v": 1,
        "runs": {**doc["runs"], **({"hunt": found["ran_at"]} if found.get("ran_at") else {})},
        "edge": edge,
        "producers": sorted(producers),
        "shops": [{"name": k, **v} for k, v in sorted(doc["shops"].items())],
        "delivery": delivery,
        "problems": list(problems),
        # The owner's list, what they have typed into it, and what a magnum is
        # worth in bottles, so the page can judge a new figure at once.
        "cuvees": list(cuvees[0]), "saved": list(saved),
        "sizes": {str(k): v for k, v in (sizes or {}).items()},
        "wines": wines,
        "posts": [{f: p.get(f) for f in POST_FIELDS}
                  for p in sorted((found.get("posts") or {}).values(),
                                  key=lambda p: p["posted"], reverse=True)],
        "hunt": {
            "problem": found.get("problem"),
            "undelivered": undelivered + sum(
                p.get("what") == "delivery" for p in others.values()),
            "refused_shops": sorted(k for k, v in delivery.items() if v.get("verdict") == "no"),
            "opened": len(others) + len(pages),
            "shelves": shelves,
            "looks": found.get("looks") or {},
        },
    }


def seal(payload, passphrase, iterations=ITERATIONS):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    if len(passphrase) < MIN_PASSPHRASE:
        raise ValueError(f"SITE_PASSPHRASE must be at least {MIN_PASSPHRASE} "
                         f"characters: the sealed file is public")
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt,
                     iterations=iterations).derive(passphrase.encode("utf-8"))
    # Packed before it is sealed: sealed bytes no longer compress, and the
    # phone fetches this file again every few minutes.
    data = AESGCM(key).encrypt(iv, gzip.compress(
        json.dumps(payload, ensure_ascii=False).encode("utf-8"), mtime=0), None)
    b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
    return {"v": 2, "iterations": iterations, "salt": b64(salt), "iv": b64(iv),
            "data": b64(data)}


def unseal(sealed, passphrase):
    """What seal() wrote, or the page did with the same words."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    raw = {k: base64.b64decode(sealed[k], validate=True) for k in ("salt", "iv", "data")}
    # The count comes out of a public file: a huge one must not hang the run.
    if not 0 < sealed["iterations"] <= 2 * ITERATIONS:
        raise ValueError("iterations")
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=raw["salt"],
                     iterations=sealed["iterations"]).derive(passphrase.strip().encode("utf-8"))
    return json.loads(gzip.decompress(AESGCM(key).decrypt(raw["iv"], raw["data"], None)))


def publish(payload, passphrase, path=None):
    """Write the sealed board. Returns a line for the log, which is public
    and so says how many bottles and nothing about them."""
    passphrase = (passphrase or "").strip()
    if not passphrase:
        return "Board: SITE_PASSPHRASE is not set, so nothing was published."
    try:
        sealed = seal(payload, passphrase)
    except ValueError as e:
        return f"{NOT_PUBLISHED} {e}."
    Path(path or BOARD_PATH).write_text(json.dumps(sealed) + "\n")
    return f"Board: sealed {len(payload['wines'])} listing(s)."
