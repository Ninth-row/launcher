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
    search string and the YAML, which is escaped where it is printed."""
    lines = [ln for ln in SCRIPT.splitlines()
             if "const t = plain(" not in ln and "const yaml" not in ln]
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
    assert "<pre>${esc(yaml)}</pre>" in SCRIPT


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
