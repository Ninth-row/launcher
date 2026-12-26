"""What board.html shows, sealed before it leaves the run.

The repository and its Pages site are public, so the page is a locked door:
board.html is an empty template anyone may load, and the wines arrive as one
encrypted file only the passphrase opens. Nothing is written unencrypted --
with no passphrase set there is simply no board.

Decryption happens in the browser (WebCrypto), so the parameters here and in
board.html have to agree; tests/test_board.py opens one with the other.
"""
import base64
import json
import os
from pathlib import Path

import market

BOARD_PATH = Path(os.environ.get("BOARD_PATH",
                                 Path(__file__).parent / "board.enc.json"))
ITERATIONS = 600_000
# The sealed file is public, so anyone can guess at it offline for as long as
# they like. Length is the whole defence.
MIN_PASSPHRASE = 16


def _wine(key, entry, row, group):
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
        "shop": row["shop"], "url": row.get("url"),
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
        "auction": row.get("auction"),
        "alias": row.get("matched_alias"),
        # Kept on the board but never emailed: a silenced line or colour.
        "quiet": row.get("alertable") is False,
    }


def build(doc, rows_by_key, producers, edge, groups, problems=()):
    return {
        "v": 1,
        "runs": doc["runs"],
        "edge": edge,
        "producers": sorted(producers),
        "shops": [{"name": k, **v} for k, v in sorted(doc["shops"].items())],
        "problems": list(problems),
        "wines": [_wine(k, e, rows_by_key[k], groups[k])
                  for k, e in sorted(doc["listings"].items())],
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
    data = AESGCM(key).encrypt(
        iv, json.dumps(payload, ensure_ascii=False).encode("utf-8"), None)
    b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
    return {"v": 1, "iterations": iterations, "salt": b64(salt), "iv": b64(iv),
            "data": b64(data)}


def publish(payload, passphrase, path=None):
    """Write the sealed board. Returns a line for the log, which is public
    and so says how many bottles and nothing about them."""
    passphrase = (passphrase or "").strip()
    if not passphrase:
        return "Board: SITE_PASSPHRASE is not set, so nothing was published."
    try:
        sealed = seal(payload, passphrase)
    except ValueError as e:
        return f"Board: not published. {e}."
    Path(path or BOARD_PATH).write_text(json.dumps(sealed) + "\n")
    return f"Board: sealed {len(payload['wines'])} listing(s)."
