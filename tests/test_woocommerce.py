"""The WooCommerce reader against mesbourgognes' real Store API records.

The shop moved platform in December 2026 and its feed held three traps: the
grower is in `brands` and not in the name, every wine is listed twice with
separate stock counts, and bottles kept for its club read as buyable.
"""
import json
from pathlib import Path

import market
import scraper
from canned_shop import FakeCrawler, woo, woo_product

FIXTURE = Path(__file__).parent / "fixtures" / "mesbourgognes.json"
SHOP = {"name": "zzz", "platform": "woocommerce", "url": "https://woo.test",
        "mirror_path": "/en/", "members_tag": "club-premium"}


def read(records, **shop):
    client = FakeCrawler({"https://woo.test": json.dumps(records)})
    return scraper.fetch_woocommerce({**SHOP, **shop}, client)


def real():
    return json.loads(FIXTURE.read_text())


def one(items, words):
    found = [i for i in items if words in i["title"]]
    assert len(found) == 1, [i["title"] for i in items]
    return found[0]


def test_the_grower_is_read_from_the_brand():
    labet = one(read(real()), "Croix Hatty")
    assert "Labet" in scraper.match_producers(labet["text"])
    assert "Labet" in labet["title"], "the row has to say whose wine it is"


def test_a_grower_named_only_in_the_blurb_is_not_the_grower():
    record = {**woo_product("Rouge 2024", 20), "id": 1,
              "brands": [{"name": "Somebody Else"}],
              "description": "Il a travaillé chez Ganevat."}
    assert scraper.match_producers(read([record])[0]["text"]) == []


def test_names_are_unescaped():
    assert not [i["title"] for i in read(real()) if "&" in i["title"] and ";" in i["title"]]


def test_each_bottle_is_listed_once_and_the_buyable_copy_wins():
    items = read(real())
    # In French "sold out", in English "1 left" -- and the reverse.
    ponts = one(items, "Tête de Ponts 2020")
    assert ponts["in_stock"] and "/en/" in ponts["url"]
    lenrik = one(items, "Lenrik")
    assert lenrik["in_stock"] and "/en/" not in lenrik["url"]
    # Both sold out: one row, the original.
    assert "/en/" not in one(items, "Croix Hatty")["url"]


def test_a_copy_whose_original_is_missing_is_kept():
    alone = [r for r in real() if r["id"] - 1 not in {x["id"] for x in real()}
             and "/en/" in r["permalink"]]
    assert alone and len(read(alone)) == len(alone)


def test_a_bottle_kept_for_the_club_says_so():
    cras = one(read(real()), "Les Cras")
    assert cras["in_stock"] and "club members only" in cras["title"]
    assert "Roumier" in scraper.match_producers(cras["text"])
    assert market.segment(cras["title"], "Roumier", ["roumier"]) == "roumier"


def test_a_sweep_of_a_woocommerce_shop_reads_its_feed():
    client = FakeCrawler({"https://woo.test": woo([woo_product("Zzz 2020", 30)])})
    assert len(scraper.fetch_hot({**SHOP, "hot": "catalogue"}, client)) == 1
