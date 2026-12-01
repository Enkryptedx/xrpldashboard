"""Health-filtered XRP/USD price check: the six scenarios, on live numbers.

The old guard (`_rlusd_diverges_from_both`) refused to serve whenever RLUSD
disagreed with EVERY sanity source by >3%, with no notion of health. On
2026-11-29 that let two dead pools outvote a live one:

    RLUSD         1,910,791 XRP reserve   impact@$1k  0.37%
    USDC            140,613 XRP reserve   impact@$1k  0.86%
    USD.GateHub      10,035 XRP reserve   impact@$1k  9.01%
    USD.Bitstamp      4,040 XRP reserve   impact@$1k 20.16%

GateHub and Bitstamp had drifted +14% and +5% off market, both disagreed, so
the oracle withheld EVERY USD figure site-wide — while RLUSD and USDC agreed
with each other and with an outside reference to within 0.1%.

Health is measured on the venue we price from. The oracle reads AMM pools
(`amm_info`); `book_offers` appears zero times in price_oracle.py. So a pool
is judged on reserve size and price impact — "spread" is meaningless for a
constant-product curve — and a book on depth and spread. Conflating the two
was a real mistake made and caught during this work.

The XRP/USDC ORDER BOOK is a deliberate second USDC source so one small pool
draining cannot switch the site's price off (scenario 2).
"""

import pytest

import price_health as H

USDC_NAMES = ("USDC pool", "USDC book")

# Measured live 2026-11-29 ~18:29 ET.
RLUSD_POOL = (1_910_791.0, 1_765_396.0, 0.315)
USDC_POOL = (140_613.0, 130_201.0, 0.097)
GATEHUB_POOL = (10_035.0, 10_599.0, 0.462)
BITSTAMP_POOL = (4_040.0, 3_995.0, 0.220)
USDC_BOOK = (0.9267, 0.9289, 41_689.0)
RLUSD_BOOK = (0.9275, 0.9280, 54_007.0)


def _primary():
    return H.amm_verdict("XRP/RLUSD pool", *RLUSD_POOL)


def _all_crosschecks():
    return [
        H.amm_verdict("USDC pool", *USDC_POOL),
        H.book_verdict("USDC book", *USDC_BOOK),
        H.amm_verdict("GateHub pool", *GATEHUB_POOL),
        H.amm_verdict("Bitstamp pool", *BITSTAMP_POOL),
        H.book_verdict("RLUSD book", *RLUSD_BOOK),
    ]


# ── the issuer must come from our verified records ──────────────────

def test_usdc_issuer_is_read_from_our_verified_record():
    """NEVER hand-typed. price_oracle._STABLE_KEYS carried
    ("USDC", "rcEGREd8NmkKRE8GE424sksyt1tJVFZwu")  # placeholder
    with a wrong address AND the wrong currency format, so it could never
    match a real trustline and USDC was absent from the anchor set."""
    assert H.verified_usdc_issuer() == "rGm7WCVp9gb4jZHWTEtGUr4dd74z2XuWhE"


def test_usdc_record_must_be_toml_verified(tmp_path):
    """A record that is not toml-verified against circle.com must RAISE
    rather than be used -- failing loudly beats falling back to a guess."""
    import json
    p = tmp_path / "tn.json"
    p.write_text(json.dumps({"k": {
        "currency_display": "USDC", "issuer": "rSomethingElse",
        "tier": "pending", "verified_via": ""}}))
    with pytest.raises(ValueError):
        H.verified_usdc_issuer(str(p))


def test_missing_usdc_record_raises(tmp_path):
    p = tmp_path / "tn.json"
    p.write_text("{}")
    with pytest.raises(ValueError):
        H.verified_usdc_issuer(str(p))


# ── health, per venue, in its own terms ─────────────────────────────

def test_live_pools_are_healthy_and_dead_pools_are_ignored():
    assert H.amm_verdict("RLUSD", *RLUSD_POOL).healthy is True
    assert H.amm_verdict("USDC", *USDC_POOL).healthy is True
    gh = H.amm_verdict("GateHub", *GATEHUB_POOL)
    bs = H.amm_verdict("Bitstamp", *BITSTAMP_POOL)
    assert gh.healthy is False and bs.healthy is False
    # Both thresholds bite, not just one. Reasons are FIGURE-FREE as of
    # 2026-12-01: they render to visitors on a fail-closed page, where a
    # dollar amount would hand over the very quote we are declining to
    # publish. The measurements live in `numbers`, which only reaches logs.
    # Reasons are stored as CODES now, not sentences. price_health.REASON_TEXT
    # owns the wording so it can change without a migration, and a code can
    # never carry a figure onto a fail-closed page.
    for v in (gh, bs):
        assert v.reason == "reserve_below_min,impact_above_max"
        assert "$" not in v.reason
        rendered = H.reason_to_text(v.reason)
        assert "pool reserve below the minimum" in rendered
        assert "a trade would move the price too far" in rendered


def test_live_books_are_healthy_and_a_four_dollar_book_is_not():
    assert H.book_verdict("USDC book", *USDC_BOOK).healthy is True
    assert H.book_verdict("RLUSD book", *RLUSD_BOOK).healthy is True
    bs = H.book_verdict("Bitstamp book", 0.9514, 0.9975, 4.0)
    assert bs.healthy is False
    assert bs.reason == "depth_below_min,spread_above_max"
    assert "$" not in bs.reason
    rendered = H.reason_to_text(bs.reason)
    assert "too little depth near the mid price" in rendered
    assert "the spread is too wide" in rendered


def test_empty_venues_are_unhealthy_not_crashes():
    assert H.amm_verdict("x", 0, 0, 0.3).healthy is False
    assert H.book_verdict("y", None, None, 0).healthy is False


# ── the six scenarios ───────────────────────────────────────────────

def test_1_tonights_state_serves():
    d = H.evaluate(_primary(), _all_crosschecks(), USDC_NAMES)
    assert d.serving is True
    assert d.price == pytest.approx(1_765_396.0 / 1_910_791.0, rel=1e-9)


def test_2_usdc_pool_unhealthy_but_book_healthy_still_serves():
    """Charlie's refinement. Without the book as a second USDC source this
    is a site-wide blackout."""
    cc = [H.amm_verdict("USDC pool", 5_000.0, 4_630.0, 0.097),
          H.book_verdict("USDC book", *USDC_BOOK),
          H.amm_verdict("GateHub pool", *GATEHUB_POOL),
          H.amm_verdict("Bitstamp pool", *BITSTAMP_POOL),
          H.book_verdict("RLUSD book", *RLUSD_BOOK)]
    d = H.evaluate(_primary(), cc, USDC_NAMES)
    assert d.serving is True


def test_3_both_usdc_sources_unhealthy_fails_closed():
    cc = [H.amm_verdict("USDC pool", 5_000.0, 4_630.0, 0.097),
          H.book_verdict("USDC book", 0.92, 0.95, 900.0),
          H.book_verdict("RLUSD book", *RLUSD_BOOK)]
    d = H.evaluate(_primary(), cc, USDC_NAMES)
    assert d.serving is False
    assert "no healthy XRP/USDC source" in d.failure_reason


def test_4_rlusd_five_percent_off_usdc_fails_closed():
    """The case health filtering ALONE would have waved through: drop the
    dead books, serve RLUSD, never notice RLUSD is the one adrift."""
    cc = [H.amm_verdict("USDC pool", 140_613.0, 130_201.0 * 1.05, 0.097),
          H.book_verdict("USDC book", *USDC_BOOK),
          H.book_verdict("RLUSD book", *RLUSD_BOOK)]
    d = H.evaluate(_primary(), cc, USDC_NAMES)
    assert d.serving is False
    assert "disagreed" in d.failure_reason
    bad = [c for c in d.crosschecks if c.status == H.DISAGREED]
    assert bad and bad[0].divergence_pct > H.MAX_DIVERGENCE_PCT


def test_5_rlusd_pool_unhealthy_fails_closed():
    d = H.evaluate(H.amm_verdict("XRP/RLUSD pool", 4_000.0, 3_700.0, 0.315),
                   _all_crosschecks(), USDC_NAMES)
    assert d.serving is False
    assert "XRP/RLUSD pool" in d.failure_reason


def test_6_a_serving_verdict_can_never_render_unavailable():
    """Stronger than asserting the string is absent: building a failure
    hover from a serving decision RAISES, so no caller can paste
    "XRP price unavailable" onto a page that has a price."""
    d = H.evaluate(_primary(), _all_crosschecks(), USDC_NAMES)
    assert d.serving is True
    with pytest.raises(ValueError):
        H.failure_hover(d)


# ── hover and log shape ─────────────────────────────────────────────

def test_an_unhealthy_source_can_never_be_labelled_agreed_or_disagreed():
    """An unhealthy source has no vote. It must read "ignored - <reason>",
    never "agreed" or "disagreed".

    Agreement is a claim about a number we TRUST. A pool whose reserve is
    too small for a $1,000 trade can still quote a price that happens to sit
    near the primary's -- labelling that "agreed" would let a venue we just
    declared unusable appear to corroborate the site's price, which is
    exactly backwards. On 2026-12-01 the GateHub and Bitstamp pools failed
    the reserve rule while quoting within a fraction of a percent of RLUSD,
    so this is the realistic case, not a contrived one.
    """
    primary = H.Verdict("RLUSD pool", "pool", 1.0000, True, "", "")
    primary.is_primary = True

    # Unhealthy, yet quoting a price nearly identical to the primary.
    near = H.Verdict("GateHub USD pool", "pool", 1.0001, False,
                     "reserve_below_min,impact_above_max", "")
    # Unhealthy and far away.
    far = H.Verdict("Bitstamp USD pool", "pool", 1.9000, False,
                    "reserve_below_min", "")
    # Unhealthy book with no price at all.
    none_price = H.Verdict("XRP/USD.gatehub", "book", None, False,
                           "no_recent_measurement", "")

    crosschecks = [near, far, none_price]
    H.annotate(primary, crosschecks)

    for v in crosschecks:
        assert v.status not in (H.AGREED, H.DISAGREED), (
            f"{v.name} was labelled {v.status!r} despite being unhealthy")
        assert v.divergence_pct is None, (
            f"{v.name} got a divergence despite being unhealthy")
        phrase = v.as_phrase()
        assert phrase.startswith(f"{H.friendly(v.name)} ignored —"), phrase
        assert "agreed" not in phrase


def test_evaluate_also_refuses_to_label_unhealthy_sources():
    """Same guarantee through the full decision path, not just annotate()."""
    primary = H.Verdict("RLUSD pool", "pool", 1.0000, True, "", "")
    primary.is_primary = True
    usdc = H.Verdict("USDC pool", "pool", 1.0001, True, "", "")
    dead = H.Verdict("Bitstamp USD pool", "pool", 1.0000, False,
                     "reserve_below_min", "")

    d = H.evaluate(primary, [usdc, dead], ("USDC pool",))

    assert usdc.status == H.AGREED          # healthy source does get a verdict
    assert dead.status == H.IGNORED
    assert dead.divergence_pct is None
    assert "agreed" not in dead.as_phrase()


def test_failure_hover_names_every_source_with_its_reason():
    cc = [H.amm_verdict("USDC pool", 5_000.0, 4_630.0, 0.097),
          H.book_verdict("USDC book", 0.92, 0.95, 900.0),
          H.amm_verdict("GateHub pool", *GATEHUB_POOL)]
    d = H.evaluate(_primary(), cc, USDC_NAMES)
    hov = H.failure_hover(d)
    assert H.FAILURE_HEADER not in hov, "the hover is the reason, not the header"
    for name in ("USDC pool", "USDC book", "GateHub pool"):
        assert name in hov
    assert "ignored —" in hov
    assert "pool reserve below the minimum" in hov  # rendered from the code
    # The whole point of the figure-free reasons: no price may appear beside
    # "XRP price unavailable".
    assert "$" not in hov


def test_log_row_carries_every_source_and_the_decision():
    d = H.evaluate(_primary(), _all_crosschecks(), USDC_NAMES)
    row = H.log_row(d, "Coinbase XRP-USD", 0.9271)
    assert row["decision"] == "serve"
    assert row["outside_reference_price"] == 0.9271
    assert len(row["sources"]) == 6          # primary + 5 cross-checks
    for s in row["sources"]:
        assert s["numbers"], f"{s['name']} logged no health numbers"


def test_source_line_names_both_venues():
    assert H.SOURCE_LINE == ("derived from the XRP/RLUSD pool on the XRP "
                             "Ledger, cross-checked against XRP/USDC")
