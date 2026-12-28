"""board.html against the Python that feeds it.

The page is public and the wines are not, so what matters most here is what
the page and the repository must never contain.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import board
import finds
import worth

ROOT = Path(__file__).parent.parent
PAGE = (ROOT / "board.html").read_text()
SCRIPT = re.search(r"<script>\n(.*?)</script>", PAGE, re.S).group(1)
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
WORDS = "correct-horse-battery-staple"

# Just enough page for the script to load and expose window.board.
STUB = """
const el = () => new Proxy(function(){}, {get:(t,k)=>k===Symbol.toPrimitive?()=>"":el(), set:()=>true, apply:()=>el()});
globalThis.window = globalThis; globalThis.location = {hostname:"o.github.io", pathname:"/r/"};
globalThis.document = {getElementById:id=>id==="demo"?null:el(), querySelectorAll:()=>[]};
globalThis.fetch = async()=>({status:500}); globalThis.setInterval = ()=>0;
"""


def run_js(tail, inside=False):
    script = SCRIPT
    if inside:  # the page's names live in one block; step into it
        cut = script.rindex("start();")
        script, tail = script[:cut] + tail + "}", ""
    done = subprocess.run(["node", "--input-type=commonjs", "-e",
                           STUB + script + tail],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


@node
def test_the_page_opens_what_the_run_sealed():
    sealed = board.seal({"wines": ["Rescapés €70"]}, WORDS, iterations=1000)
    out = run_js(f"""
    (async()=>{{
      const s={json.dumps(sealed)};
      console.log(JSON.stringify(await board.open(s,{json.dumps(WORDS)}+" ")));
      try {{ await board.open(s,"wrong-passphrase-entirely"); console.log("opened"); }}
      catch {{ console.log("refused"); }}
    }})()""").splitlines()
    assert json.loads(out[0]) == {"wines": ["Rescapés €70"]}
    assert out[1] == "refused"


@node
def test_the_page_and_the_email_reach_the_same_verdict():
    """The page re-judges when a range is typed in, so it carries its own copy
    of the rule, and two copies are only safe while something compares them."""
    cases = [(p, last, low, high, edge)
             for p in (0, 40, 55, 57.75, 58, 70, 90, 93.75, 94, 110, 111, 187.5, 188, 300)
             for last in (None, 55, 90)
             for low, high in ((None, None), (125, 250), (125, 125))
             for edge in (0.75, 0.5)]
    out = run_js(f"console.log(JSON.stringify({json.dumps(cases)}.map(c=>board.verdict(...c))))")
    assert json.loads(out) == [worth.verdict(p, la, lo, hi, e)
                               for p, la, lo, hi, e in cases]


def test_a_guessable_passphrase_publishes_nothing(tmp_path):
    out = tmp_path / "board.enc.json"
    for words in ("", None, "short"):
        line = board.publish({"wines": []}, words, out)
        assert not out.exists() and "published" in line


def test_the_published_file_and_its_log_line_name_no_wine(tmp_path):
    out = tmp_path / "board.enc.json"
    payload = {"wines": [{"producer": "Overnoy/Houillon", "shop": "winenot"}]}
    line = board.publish(payload, WORDS, out)
    for text in (out.read_text(), line):
        assert "Overnoy" not in text and "winenot" not in text and WORDS not in text


def test_the_page_names_nobody_and_loads_nothing_from_elsewhere():
    # Whose board it is comes off the address bar, never out of this file.
    assert not re.search(r"ninth-row|@[a-z]+\.(com|dk)|gh[pousr]_|github_pat_", PAGE, re.I)
    loads = re.findall(r"""(?:src|href)=["']?(https?:[^"' >]+)|url\((https?:[^)]+)\)""", PAGE)
    assert {a or b for a, b in loads} == {
        # Links the reader may press. ig.me is Instagram's own address for
        # opening a conversation.
        "https://ig.me/m/${encodeURIComponent(p.handle)}",
        "https://duckduckgo.com/?q=${encodeURIComponent($(",
        "https://www.idealwine.com/en/cote"}
    policy = re.search(r'Content-Security-Policy" content="([^"]+)"', PAGE).group(1)
    assert "default-src 'none'" in policy
    assert re.findall(r"https://\S+?(?=[; ])", policy) == ["https://raw.githubusercontent.com"]


def test_no_link_tells_a_shop_where_the_visitor_came_from():
    assert '<meta name="referrer" content="no-referrer">' in PAGE
    for tag in re.findall(r"<a [^>]*target=[^>]*>", PAGE):
        assert "noreferrer" in tag


def test_everything_a_shop_wrote_is_escaped():
    """Titles come from other people's pages. The two lines excepted build a
    search string and the owner's figures, escaped where they are printed."""
    lines = [ln for ln in SCRIPT.splitlines()
             if "const t = plain(" not in ln and "cuvee: name(w)" not in ln]
    checked = 0
    for field in ("w.producer", "w.shop", "o.shop", "l.shop", "a.source",
                  "name(w)", "w.title", "w.alias", "w.basis", "s.name", "w.asked",
                  "p.producers", "p.account", "p.handle", "p.caption", "p.against", "d.quote",
                  "says(w.shop).quote", "mail(w.shop)", "s.producers", "feed.hunt.problem"):
        for ln in lines:
            for hit in re.finditer(r"\$\{([^{}]*" + re.escape(field) + r"[^{}]*)\}", ln):
                checked += 1
                # These print our own words or a checked address; compose()
                # escapes the letter where it is printed.
                assert re.search(r"esc\(|quoted\(|ship\(|ago\(|compose\(|https\(|encodeURIComponent\(|\.length|says\(\w\.shop\)\.web",
                                 hit.group(1)), ln
    assert checked >= 9
    assert "${esc(text)}</textarea>" in SCRIPT


def test_the_letter_is_escaped_where_it_is_printed():
    assert "${esc(LETTER[l](x, isPost))}</textarea>" in SCRIPT


def test_a_letter_to_a_shop_carries_nothing_about_its_writer():
    letters = SCRIPT[SCRIPT.index("const LETTER"):SCRIPT.index("const tongueOf")]
    assert not re.search(r"feed|store|marks|ranges|location", letters)
    # "Je suis intéressé" would say it was written by a man.
    assert not re.search(r"intéressée?\b|interessat[oa]\b", letters)
    assert letters.count("Danemark") + letters.count("Denmark") >= 2


@node
def test_a_caption_is_marked_up_without_letting_it_write_the_page():
    out = run_js("""
      feed = null; const p = {caption: "Arrivage <img src=x> à la cave, quantités limitées",
                              said: ["arrivage", "quantites limitees"]};
      console.log(caption(p));""".replace("feed = null; ", ""), inside=True)
    assert "<mark>Arrivage</mark>" in out and "<mark>quantités limitées</mark>" in out
    assert "<img" not in out


def test_a_passphrase_too_short_reaches_the_digest(pipeline, monkeypatch):
    monkeypatch.setenv("SITE_PASSPHRASE", "too short")
    pipeline({}, force=True)
    assert "Bottle watch was not updated" in pipeline.sent[-1]
    assert not (pipeline.tmp / "board.enc.json").exists()


# --- what a reader sees, run through the page's own code ----------------------

BOTTLE = {"state": "in", "group": "g", "vintage": 2020, "producer": "P", "price": 90,
          "size": "bottle", "url": "https://s.test/1", "signal": None, "class": "FAIR"}


def on_page(js, wines, stored=None):
    data = {"wines": wines, "edge": 0.75, "runs": {}, "posts": [],
            "delivery": {"a": {"verdict": "yes"}, "b": {"verdict": "ask"}}}
    return json.loads(run_js(f"""
      shownAt = {json.dumps(stored)}; feed = {json.dumps(data)};
      console.log(JSON.stringify({js}));""", inside=True))


@node
def test_one_row_per_bottle_led_by_the_shop_that_delivers():
    rows = on_page("merge(feed.wines).map(w => [w.id, w.others.length])", [
        dict(BOTTLE, id="1", shop="b", price=70), dict(BOTTLE, id="2", shop="a", price=90),
        dict(BOTTLE, id="3", shop="a", price=95),
        # No vintage on the label: two years may hide behind one name.
        dict(BOTTLE, id="4", shop="a", vintage=None), dict(BOTTLE, id="5", shop="b", vintage=None)])
    assert rows == [["2", 2], ["4", 0], ["5", 0]]


@node
def test_new_means_new_to_the_reader():
    wines = [dict(BOTTLE, id="old", shop="a"), dict(BOTTLE, id="new", shop="a"),
             dict(BOTTLE, id="back", shop="a", back_on="2026-12-27")]
    seen = "(noteShown(), feed.wines.filter(isNew).map(w => w.id))"
    # Everything is new to a first visitor, which is no news.
    assert on_page(seen, wines) == []
    # A bottle that sold out and came back is news again.
    assert on_page(seen, wines, stored={"old": 0, "back": 0}) == ["new", "back"]


def test_the_checkout_link_reaches_the_board_and_leaves_with_the_stock():
    import ledger
    assert "buy_url" in ledger.RAW_FIELDS and '"buy": row.get("buy_url")' in (ROOT / "board.py").read_text()


@node
def test_figures_typed_on_the_page_are_understood_by_the_run():
    """The page writes the list, a person pastes it, worth.py reads it."""
    wine = dict(BOTTLE, id="1", shop="a", producer="Overnoy/Houillon", vintage=2018,
                title='Poulsard 2018 "Arbois: Pupillin"', cuvee="Poulsard", size="750ml")
    text = on_page("(ranges = {1: {low: 125, high: 250, max: 140}}, "
                   "feed.private = [{producer: 'Labet', cuvee: 'Fleur de chardonnay', max: 60}], figures())",
                   [wine])
    entries, problems = worth.load_private(text)
    assert problems == [] and [e["max"] for e in entries] == [60, 140]
    me = worth.identity(wine["title"], wine["producer"])
    assert worth.limit_for(me, entries, {}) == 140
    assert worth.auction_for(me, entries, {})["low"] == 125


@node
def test_a_limit_lifts_a_bottle_out_of_the_crowd():
    wines = [dict(BOTTLE, id="1", shop="a", limit=100), dict(BOTTLE, id="2", shop="a", limit=80, group="h"),
             dict(BOTTLE, id="3", shop="a", group="i")]
    assert on_page("feed.wines.map(judge).map(bucket)", wines) == ["wanted", "rest", "rest"]


def test_the_words_themselves_are_kept_only_where_no_key_can_be():
    kept = [ln for ln in SCRIPT.splitlines() if 'store.set("pass"' in ln]
    assert len(kept) == 1 and "await vault.set(held)" in kept[0]
    assert 'importKey("raw", new TextEncoder().encode(pass.trim()), "PBKDF2", false' in SCRIPT


@node
def test_the_page_stops_nagging_once_the_run_has_the_figures():
    wine = dict(BOTTLE, id="1", shop="a", limit=140, auction={"low": 125, "high": 250})
    ask = "(ranges = {1: %s}, known(judge(feed.wines[0])))"
    assert on_page(ask % "{low: 125, high: 250, max: 140}", [wine]) is True
    assert on_page(ask % "{low: 125, high: 250, max: 150}", [wine]) is False


@node
def test_the_reason_is_in_words():
    said = on_page("plainly(\"negoce_jura band: deal under EUR 80 per 750ml (cuvee 'chalasses')\")", [])
    assert said == "negoce jura band: deal under €80 a bottle, known by “chalasses”"


@node
def test_a_dear_find_is_folded_away_unless_the_owner_would_pay_it():
    rows = [{"dear": "x"}, {"dear": "x", "wanted": True}, {"dear": "x", "signal": "worth"}, {"class": "FAIR"},
            {"max": 10, "price": 13, "signal": "worth"}, {"max": 10, "price": 12, "dear": "x", "class": "FAIR"}]
    out = run_js(f"console.log(JSON.stringify({json.dumps(rows)}.map(bucket)))", inside=True)
    assert json.loads(out) == ["over", "wanted", "worth", "rest", "over", "rest"]
    assert f"OVER_LIMIT = {finds.OVER_LIMIT};" in PAGE
