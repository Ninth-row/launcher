import pytest

import evaluate


@pytest.fixture
def pricebook():
    return {
        "defaults": {
            "format_multipliers": {375: 0.55, 750: 1.0, 1500: 2.30, 3000: 5.0},
            "burgundy_tier_multipliers": {
                "bourgogne": 0.6, "village": 1.0, "premier_cru": 2.0, "grand_cru": 4.5,
            },
            "deal_threshold": 0.85,
            "fair_ceiling": 1.25,
        },
        "producers": [
            {
                "name": "Labet",
                "region": "jura",
                "reference_750_eur": 55,
                "cuvees": [{"match": ["Fleurs", "Fleur de Marne"], "reference_750_eur": 75}],
                "last_verified": None,
                "verified": False,
            },
            {
                "name": "Roumier",
                "region": "burgundy",
                "reference_750_eur": 200,
                "cuvees": [],
                "last_verified": "2026-01-01",
                "verified": True,
            },
        ],
    }


# --- size parsing -----------------------------------------------------------

@pytest.mark.parametrize(
    "text,expected_ml",
    [
        ("Domaine Labet Magnum 2020", 1500),
        ("Domaine Labet mag 2020", 1500),
        ("Domaine Labet 1,5L 2020", 1500),
        ("Domaine Labet 150cl 2020", 1500),
        ("Domaine Labet half bottle 2020", 375),
        ("Domaine Labet demi 2020", 375),
        ("Domaine Labet 37,5cl 2020", 375),
        # Most specific first: a Double Magnum holds the word "magnum", and
        # with 1500 tested first a 3L bottle was recorded at price/2.3
        # instead of price/5.0 -- 2.2x too high, for the 180 days an
        # observation lives.
        ("Ganevat Chalasses 2018 Double Magnum", 3000),
        ("Ganevat Chalasses 2018 Jeroboam", 3000),
    ],
)
def test_size_parsing_fixtures(text, expected_ml):
    size_ml, confidence = evaluate.parse_size(text)
    assert size_ml == expected_ml
    assert confidence == "high"


@pytest.mark.parametrize("text", [
    # A sweetness, not a format. Both of the first two are real strings from
    # committed fixtures -- pangee ships "Vin Blanc Demi-Sec", winenot ships
    # "Atemporelle Demi Sec" -- and both were read as 375ml at *high*
    # confidence. A full bottle then entered the reference pool at
    # price/0.55, an 80% inflation, and scored its own verdict against
    # expected = reference x 0.55, which is a DEAL carrying no caveat.
    "Vin Blanc Demi-Sec",
    "Atemporelle Demi Sec",
    "Cremant du Jura Demi Doux",
    "Vouvray demi-sec 2022",
])
def test_a_sweetness_is_not_a_bottle_size(text):
    """750 at low confidence, which caveats the row rather than silencing
    it. A bare "demi" still means a half bottle."""
    assert evaluate.parse_size(text) == (750, "low")


@pytest.mark.parametrize("title", [
    # Live: last night's run named "Ganevat: Pack" among the cuvees it could
    # not place. Committed: pangee sells "Le Fruit blanc 2024 ( 5 +1 offerte
    # )" at 36,00 EUR -- six bottles priced as one, EUR 6 a bottle against a
    # EUR 13 reference, which is a guaranteed DEAL, and the row then entered
    # the reference pool as though it were a single bottle.
    "Ganevat Pack decouverte",
    "Le Fruit blanc 2024 ( 5 +1 offerte )",
    "Lot de 6 bouteilles Ganevat",
    "Duo Ganevat",
])
def test_a_multi_bottle_lot_is_a_bundle(title):
    assert evaluate.is_bundle(title)


@pytest.mark.parametrize("title", [
    "Ganevat Les Chalasses 2018",
    "Ganevat Les Chalasses Marnes Bleues 2018",
    "Trousseau 2020",
])
def test_a_single_bottle_is_not_a_bundle(title):
    """The words are common enough that over-matching would caveat the whole
    catalogue and drop every format multiplier with it."""
    assert not evaluate.is_bundle(title)


def test_size_defaults_to_750_with_low_confidence_when_unmatched():
    size_ml, confidence = evaluate.parse_size("Domaine Labet Chardonnay 2020")
    assert size_ml == 750
    assert confidence == "low"


# --- tier detection ----------------------------------------------------------

def test_tier_detects_premier_cru():
    tier, confidence = evaluate.detect_tier("Chassagne-Montrachet 1er Cru Les Vergers")
    assert tier == "premier_cru"
    assert confidence == "high"


def test_tier_detects_bourgogne():
    tier, confidence = evaluate.detect_tier("Bourgogne Blanc")
    assert tier == "bourgogne"
    assert confidence == "high"


def test_tier_detects_grand_cru():
    tier, confidence = evaluate.detect_tier("Musigny Grand Cru")
    assert tier == "grand_cru"
    assert confidence == "high"


def test_tier_unknown_when_no_keyword_present():
    tier, confidence = evaluate.detect_tier("Some Unlabelled Cuvee")
    assert tier is None
    assert confidence == "low"


# --- classification ----------------------------------------------------------

def test_deal_classification(pricebook):
    hit = {"producer": "Labet", "title": "Domaine Labet Cotes du Jura Chardonnay 2020", "price": 40, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["classification"] == "DEAL"
    assert result["reference_price"] == 55
    assert result["expected_price"] == pytest.approx(55)
    assert result["caveat"] is True  # producer unverified


def test_fair_classification(pricebook):
    hit = {"producer": "Labet", "title": "Domaine Labet Cotes du Jura Chardonnay 2020", "price": 55, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["classification"] == "FAIR"


def test_high_classification(pricebook):
    hit = {"producer": "Labet", "title": "Domaine Labet Cotes du Jura Chardonnay 2020", "price": 90, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["classification"] == "HIGH"


def test_cuvee_override_reference_price_used(pricebook):
    hit = {"producer": "Labet", "title": "Domaine Labet Fleur de Marne 2020", "price": 75, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["reference_price"] == 75
    assert result["classification"] == "FAIR"


def test_burgundy_tier_multiplier_applied(pricebook):
    # Size stated explicitly (750ml) so size_confidence is "high" -- this
    # isolates the "no caveat" happy path: verified producer, confident
    # tier, confident size.
    hit = {"producer": "Roumier", "title": "Musigny Grand Cru 2018 750ml", "price": 900, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["tier"] == "grand_cru"
    assert result["expected_price"] == pytest.approx(200 * 4.5)
    assert result["classification"] == "FAIR"
    assert result["caveat"] is False  # producer verified, tier confident, size confident


def test_default_size_confidence_low_still_flags_caveat(pricebook):
    # No explicit size text -- this is the common case (most listings don't
    # spell out "750ml"), and it should still surface a caveat per the
    # "never suppress, just flag" rule, even for an otherwise-verified,
    # confidently-tiered producer.
    hit = {"producer": "Roumier", "title": "Musigny Grand Cru 2018", "price": 900, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["size_confidence"] == "low"
    assert result["classification"] != "NOREF"
    assert result["caveat"] is True


def test_magnum_applies_format_multiplier(pricebook):
    hit = {"producer": "Labet", "title": "Domaine Labet Chardonnay Magnum 2020", "price": 100, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["size_ml"] == 1500
    assert result["expected_price"] == pytest.approx(55 * 2.30)


# --- never suppress -----------------------------------------------------------

def test_unknown_producer_is_noref_but_still_returned(pricebook):
    hit = {"producer": "Some Unknown Producer", "title": "Whatever 2020", "price": 40, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["classification"] == "NOREF"
    assert result["caveat"] is True
    assert result["producer"] == "Some Unknown Producer"  # hit data preserved, not dropped


def test_missing_observed_price_is_noref_but_still_returned(pricebook):
    hit = {"producer": "Labet", "title": "Domaine Labet Chardonnay 2020", "price": None, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["classification"] == "NOREF"


def test_low_confidence_still_classifies_with_caveat(pricebook):
    # Burgundy producer, no tier keyword in the title -> tier undetected,
    # low confidence -- must still classify (not suppress) and flag caveat.
    hit = {"producer": "Roumier", "title": "Unlabelled Cuvee 2018", "price": 150, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["tier"] is None
    assert result["tier_confidence"] == "low"
    assert result["classification"] != "NOREF"  # reference exists, still classified
    assert result["caveat"] is True


def test_evaluate_hits_never_drops_a_hit(pricebook):
    hits = [
        {"producer": "Labet", "title": "Domaine Labet Chardonnay 2020", "price": 40, "shop": "s", "url": "u1"},
        {"producer": "Unknown", "title": "Whatever 2020", "price": None, "shop": "s", "url": "u2"},
    ]
    results = evaluate.evaluate_hits(hits, pricebook)
    assert len(results) == 2


# --- price parser (vintage vs. real price) -- shared with scraper.parse_price

def test_price_parser_still_ignores_vintage_in_evaluate_context():
    import scraper
    assert scraper.parse_price("Chardonnay 2020 210,00 EUR") == pytest.approx(210.0)


# --- formats and bundles seen in real listings -------------------------------
# All of these titles are verbatim from probe run 30270766108, which fetched
# real catalogues from levinnaturel and petitescaves.

def test_vin_jaune_is_a_620ml_clavelin_not_a_750():
    # Jura Vin Jaune ships in a clavelin. Scoring it as 750ml misprices it,
    # and half the tracked producers are Jura.
    assert evaluate.parse_size("Vin jaune, 2012, Jaune") == (620, "high")
    assert evaluate.parse_size("Ganevat Clavelin 62cl") == (620, "high")


@pytest.mark.parametrize("title", [
    "COFFRET ANNIVERSAIRE GANEVAT",
    'Coffret "Les Tête d\'Affiche"',
    "Caisse de 6 bouteilles",
    "Gift box assortiment",
])
def test_bundles_are_detected(title):
    assert evaluate.is_bundle(title)


@pytest.mark.parametrize("title", [
    "Les grands teppes VV, 2018, Blanc",
    "Domaine Labet Fleur de Marne 2019",
    "Vin jaune, 2012, Jaune",
])
def test_single_bottles_are_not_bundles(title):
    assert not evaluate.is_bundle(title)


def test_coffret_is_labelled_and_always_caveated(pricebook):
    # A multi-bottle box has no defensible per-bottle comparison, so it must
    # never be silently scored as a 750ml at the producer's bottle price.
    hit = {"producer": "Labet", "title": "COFFRET ANNIVERSAIRE LABET",
           "price": 498.0, "shop": "levinnaturel", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)

    assert result["bundle"] is True
    assert result["size_label"] == "coffret"
    assert result["caveat"] is True
    # No format multiplier is applied -- we don't know the bottle count.
    assert result["expected_price"] == pytest.approx(result["reference_price"])


def test_coffret_still_reported_never_suppressed(pricebook):
    hit = {"producer": "Labet", "title": "Coffret Labet", "price": 498.0,
           "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["classification"] in ("DEAL", "FAIR", "HIGH", "NOREF")


def test_clavelin_uses_its_own_format_multiplier():
    book = evaluate.load_pricebook()
    assert 620 in {int(k) for k in book["defaults"]["format_multipliers"]}


def test_size_label_present_for_plain_bottles(pricebook):
    hit = {"producer": "Labet", "title": "Labet Chardonnay Magnum 2020",
           "price": 100.0, "shop": "s", "url": "u"}
    result = evaluate.evaluate_hit(hit, pricebook)
    assert result["size_label"] == "1500ml"
    assert result["bundle"] is False


# --- The band path can say HIGH, and a style picks the band ----------------
#
# The band path had no HIGH branch: everything not under the band was FAIR, so
# a Ganevat at EUR 2000 against the EUR 80 domaine band classified FAIR at a
# ratio of 25, where the identical ratio on the market path classifies HIGH.
# Ganevat is most of what this scraper finds.

def _real_pricebook():
    """The committed prices.yaml, not the fixture named `pricebook` in this
    file, which shadows the module."""
    import pricebook as _pb
    return _pb.load_pricebook()


def _ganevat(title, price, book):
    hit = {"producer": "Ganevat", "title": title, "price": price,
           "url": "http://x.example/p", "shop": "s"}
    return evaluate.evaluate_hits([hit], book, {"records": []}, {})[0]


def test_a_banded_bottle_can_now_be_high():
    book = _real_pricebook()
    assert _ganevat("Chalasses Vieilles Vignes 2023", 2000, book)["classification"] == "HIGH"
    assert _ganevat("Chalasses Vieilles Vignes 2023", 199, book)["classification"] == "HIGH"


def test_every_deal_that_fired_before_still_fires():
    """The half that must not move. DEAL stays strictly under the band, so no
    listing that alerted yesterday can stop alerting today."""
    book = _real_pricebook()
    for price in (10, 40, 79):
        assert _ganevat("Chalasses Vieilles Vignes 2023", price, book)["classification"] == "DEAL"


def test_the_middle_is_still_fair():
    book = _real_pricebook()
    for price in (81, 105, 120):
        assert _ganevat("Chalasses Vieilles Vignes 2023", price, book)["classification"] == "FAIR"


def test_a_clavelin_of_vin_jaune_can_finally_be_a_deal():
    """The case the styles exist for. 620ml at EUR 118 is EUR 142 per 750ml,
    which against the EUR 80 domaine band could only ever read FAIR."""
    book = _real_pricebook()
    got = _ganevat("Vin jaune, 2012, Jaune 62cl", 118, book)
    assert got["classification"] == "DEAL"
    assert "style 'vin_jaune'" in got["reference_basis"]


def test_a_style_never_moves_a_bottle_between_lines():
    """The whole guard. Style words are made by both ranges, which is why they
    are banned from the curated cuvee lists -- as cuvees they would outrank
    the label. A negoce vin jaune must stay negoce."""
    book = _real_pricebook()
    got = _ganevat("Anne & Jean-Francois Ganevat Vin Jaune 2016 62cl", 140, book)
    assert got["line"] == "negoce_unclassified"
    assert got["classification"] == "NOALERT"


def test_a_bottle_of_no_style_keeps_its_own_band():
    book = _real_pricebook()
    got = _ganevat("Chalasses Vieilles Vignes 2023", 91, book)
    assert "EUR 80" in got["reference_basis"]
    assert "style" not in got["reference_basis"]


@pytest.mark.parametrize("title,size", [
    # The French spelling carries an accent; the bare one does not. Before
    # `parse_size` normalised, a shop's typography decided a four-fold
    # difference in the recorded price-per-750.
    ("Jeroboam", 3000),
    ("J\u00e9roboam", 3000),
    ("Double Magnum", 3000),
    # Chateau-Chalon is vin jaune by law and ships in the same 62cl clavelin.
    ("Domaine Ganevat Chateau-Chalon 2016", 620),
    ("Ganevat Chateau Chalon", 620),
    ("Ganevat Vin Jaune 2014", 620),
    ("Ganevat Vin Jaune 0,62 l", 620),
    # 50cl: the standard Jura format for macvin and vin de paille.
    ("Ganevat Macvin du Jura 50cl", 500),
    ("Vin de Paille 500 ml", 500),
])
def test_a_stated_or_implied_format_is_measured(title, size):
    assert evaluate.parse_size(title)[0] == size


@pytest.mark.parametrize("title,size", [
    ("Chardonnay 2021 - 75 cl - Magnum \u00e9galement disponible", 750),
    ("Ganevat Vin Jaune 75 cl", 750),
    ("Savagnin 2020 - 150 cl", 1500),
])
def test_a_size_the_shop_states_outranks_a_size_a_word_implies(title, size):
    """The bottle on sale is the one with a number against it.

    A card offering "75 cl - Magnum egalement disponible" is selling the 75cl
    and mentioning the magnum, so reading the word first measured 1500 and
    halved price750 -- towards DEAL, at high confidence, with no caveat. The
    numeric forms are therefore tried as a group before the word forms, which
    also keeps "Vin Jaune 75 cl" at 750 rather than letting the clavelin
    inference overrule a stated size.
    """
    assert evaluate.parse_size(title)[0] == size


def test_every_measurable_format_can_be_priced():
    """A size with no multiplier is silently priced as an ordinary bottle.

    `evaluate_hit` reads `format_multipliers.get(size_ml, 1.0)`, so a format
    this module can *recognise* but prices.yaml cannot *price* becomes a
    full-bottle verdict on a half-bottle price -- the DEAL direction. The two
    lists must therefore agree, which is the whole reason no 5L cubi or
    Imperiale is recognised: neither is in evidence at any configured shop, and
    a guessed multiplier is a confident wrong verdict where an unrecognised
    format is only a low-confidence 750.
    """
    defaults = evaluate.load_pricebook()["defaults"]
    priceable = {int(k) for k in (defaults.get("format_multipliers") or {})}
    recognised = {size for size, _ in evaluate.SIZE_PATTERNS}
    assert not recognised - priceable, (
        f"these formats are recognised but have no multiplier, so they are "
        f"priced as 750ml bottles: {sorted(recognised - priceable)}")
