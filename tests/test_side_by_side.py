"""Several shops read at once must report exactly what one at a time would."""
import threading

import pytest

import crawler
import scraper
from canned_shop import SHOPS, html_listing, product, shopify, woo, woo_product

BODIES = {
    "https://shopify.test": shopify([product("Zzz Domaine Rouge 2020", 40)]),
    "https://woo.test": woo([woo_product("Zzz Negoce Blanc 2021", 30)]),
    "https://html.test": html_listing([("Zzz Other Rosé 2022", 20, False)] * 3),
}


def rows(run):
    return (run.tmp / "coverage.json").read_text(), (run.tmp / "hits.json").read_text()


def test_the_same_run_either_way(pipeline, monkeypatch):
    pipeline(BODIES)
    one = rows(pipeline)
    for name in ("seen.json", "ledger.json", "observations.json", "totals.json", "watchlist.json"):
        (pipeline.tmp / name).unlink(missing_ok=True)
    monkeypatch.setattr(scraper, "SHOPS_AT_ONCE", 4)
    pipeline(BODIES)
    assert rows(pipeline) == one
    assert pipeline.sent[0] == pipeline.sent[1]


def test_shops_really_are_read_at_the_same_time():
    together = threading.Barrier(3, timeout=10)
    ahead = scraper.SideBySide(SHOPS[:3], lambda s: together.wait() and None, lambda: True, 3)
    for shop in SHOPS[:3]:
        ahead.result(shop)      # a broken barrier would raise here
    ahead.close()


def test_a_spent_budget_costs_no_shop_that_was_read(pipeline, monkeypatch):
    """One shop hitting the ceiling used to end the loop. Side by side, the
    shops after it may have finished, and their bottles must still count."""
    monkeypatch.setattr(scraper, "SHOPS_AT_ONCE", 3)
    first = next(s["name"] for s in scraper.shop_order(SHOPS) if s["verified"])
    real = scraper.check_shop

    def broke(shop, client, fetch=None):
        if shop["name"] == first:
            raise crawler.BudgetExceeded(shop["url"])
        return real(shop, client, fetch=fetch)

    monkeypatch.setattr(scraper, "check_shop", broke)
    pipeline(BODIES, force=True)
    table, _ = rows(pipeline)
    assert table.count('"not reached"') == 1 and table.count('"ok"') == 2


def test_a_shop_whose_turn_never_came_is_not_reached(pipeline, monkeypatch):
    monkeypatch.setattr(scraper, "SHOPS_AT_ONCE", 3)
    pipeline(BODIES, force=True, max_requests=0)
    assert rows(pipeline)[0].count('"not reached"') == 3


def test_a_failure_side_by_side_is_still_retried(pipeline, monkeypatch):
    monkeypatch.setattr(scraper, "SHOPS_AT_ONCE", 3)
    client = pipeline(BODIES, force=True, flaky_hosts={"woo.test": 1})
    assert client.reopened == ["https://woo.test"]
    assert rows(pipeline)[0].count('"ok"') == 3


def test_one_host_is_never_asked_twice_at_once(tmp_path, monkeypatch):
    client = crawler.Crawler(cache_dir=tmp_path, max_requests=100)
    monkeypatch.setattr(client, "_allowed", lambda url: True)
    busy, worst = [0], [0]

    def slow(url, host, headers, cached):
        busy[0] += 1
        worst[0] = max(worst[0], busy[0])
        threading.Event().wait(0.02)
        busy[0] -= 1
        client._count()
        return crawler.FetchResult(200, "x")

    monkeypatch.setattr(client, "_attempt_with_retries", slow)
    threads = [threading.Thread(target=client.get, args=(f"https://one.test/{n}",))
               for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert worst[0] == 1 and client.request_count == 8


@pytest.mark.parametrize("variants,link", [
    ([{"id": 42, "available": True}], "https://s.test/cart/42:1"),
    # Another size is in stock, but the price shown is not its price.
    ([{"id": 42, "available": False}, {"id": 43, "available": True}], None),
    ([{"id": 42}], None),
    ([{"id": "42:1?x", "available": True}], None),
    ([], None),
])
def test_a_checkout_link_opens_the_bottle_that_was_priced(variants, link):
    assert scraper._checkout_link("https://s.test", variants) == link
