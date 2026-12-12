"""Option A source labels reach /pools and the token detail page (2026-12-11).

THE GAP THIS CLOSES. Option A (owner ruling 2026-11-21) says an untiered name
must not render BARE, because a bare name is indistinguishable from a reviewed
one. `/tokens` already embedded the short tag via `_load_token_names_dict()`.
Two surfaces did not, measured live on 2026-12-11:

  /token/4265656600.../rfUvwx...  H1 = "Beef"            <- BARE, no label
  /mpt/067C194E...                H1 = "ZIOU - unverified"  <- labelled

and `/pools` rendered `p.pair` with no label at all. `token_data.py` recorded
the bare heading as deliberate -- it "stays bare here and gets the full
SENTENCE as a separate element in PR 2" -- and PR 2 never shipped.

WHAT IS ASSERTED, and why each one:

1. The ROW on /pools carries the SHORT tag, the token page carries the FULL
   sentence. That split is not a preference: `_load_token_names_dict()` states
   the full sentence overflows a ~38-char phone row, so lists get tags and a
   token's own page gets the sentence.
2. Treemap segments carry the label in HOVER TEXT ONLY (owner ruling
   2026-12-11), so a width-constrained hero tile gains no visible tag while
   still not rendering a bare unreviewed name.
3. A TIERED entry gets nothing -- its tier speaks for it, and stacking a
   source label would double-label the row.
4. A SUPPRESSED entry gets nothing (it never renders at all).
5. Every string a reader sees is an approved one from
   `token_label.SOURCE_LABELS`. This test invents no wording, and the
   equality assertion is what stops wording drifting in later.

SYNTHETIC FIXTURES ON PURPOSE. Earlier drafts keyed on live names such as
Beef, but the same day's curation pass tiered Beef `toml`, which would have
silently flipped this test's meaning depending on merge order. Entries here
are built in-test, so the suite asserts the RULE rather than today's data.

Hermetic: no DB, no network, no `import app` at module scope beyond the pure
annotator under test.
"""
from __future__ import annotations

import os

import pytest

import token_label as tl


HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POOLS_TPL = os.path.join(HERE, "templates", "pools.html")
TOKEN_TPL = os.path.join(HERE, "templates", "token.html")

UNTIERED_MPT = {
    "currency_hex": "AA" * 20,
    "currency_display": "SYNTH1",
    "issuer": "rSynthIssuerOneAAAAAAAAAAAAAAAAAAAA",
    "source": "mpt_metadata",
}
UNTIERED_TOML = {
    "currency_hex": "BB" * 20,
    "currency_display": "SYNTH2",
    "issuer": "rSynthIssuerTwoAAAAAAAAAAAAAAAAAAAA",
    "verified_via": "https://example.invalid/.well-known/xrp-ledger.toml",
}
TIERED = {
    "currency_hex": "CC" * 20,
    "currency_display": "SYNTH3",
    "issuer": "rSynthIssuerThreeAAAAAAAAAAAAAAAAAA",
    "verified_via": "https://example.invalid/.well-known/xrp-ledger.toml",
    "tier": "toml",
}
SUPPRESSED = {
    "currency_hex": "DD" * 20,
    "currency_display": "SYNTH4",
    "issuer": "rSynthIssuerFourAAAAAAAAAAAAAAAAAAA",
    "source": "mpt_metadata",
    "suppressed": "synthetic: hidden for this test",
}


def _row(side_entry):
    """A ranked-pool row shaped like rank_amms.meta() output."""
    return {
        "asset_a": {"currency": "XRP", "issuer": None, "display": "XRP"},
        "asset_b": {
            "currency": side_entry["currency_hex"],
            "issuer": side_entry["issuer"],
            "display": side_entry["currency_display"],
        },
    }


@pytest.fixture
def annotate(monkeypatch):
    """_annotate_source_tags with a canned token_names dict."""
    import app as app_module

    table = {
        (e["currency_hex"], e["issuer"]): e
        for e in (UNTIERED_MPT, UNTIERED_TOML, TIERED)
    }
    calls = {"n": 0}

    def fake_loader():
        calls["n"] += 1
        return table

    monkeypatch.setattr(app_module, "_load_token_names_dict", fake_loader,
                        raising=True)
    return app_module._annotate_source_tags, calls


# --- 1 + 3 + 4: who gets a tag, who does not -------------------------------

def test_untiered_side_gets_the_short_tag(annotate):
    fn, _ = annotate
    rows = fn([_row(UNTIERED_MPT)])
    assert rows[0]["asset_b"]["source_tag"] == "unverified"
    assert rows[0]["source_tag"] == "unverified"
    # XRP has no token_names entry, so it must stay unlabelled.
    assert rows[0]["asset_a"]["source_tag"] is None


def test_tiered_side_gets_nothing(annotate):
    """Its tier already speaks for it; a source label would double-label."""
    fn, _ = annotate
    rows = fn([_row(TIERED)])
    assert rows[0]["asset_b"]["source_tag"] is None
    assert rows[0]["source_tag"] is None
    assert rows[0]["source_label_full"] is None


def test_suppressed_side_gets_nothing(annotate):
    """A suppressed entry is absent from the loader, so nothing to label."""
    fn, _ = annotate
    rows = fn([_row(SUPPRESSED)])
    assert rows[0]["source_tag"] is None


def test_token_names_is_read_once_per_call_not_per_row(annotate):
    """Hoisted: the file is parsed at most once however many rows there are."""
    fn, calls = annotate
    fn([_row(UNTIERED_MPT), _row(UNTIERED_TOML), _row(TIERED)])
    assert calls["n"] == 1


def test_annotator_is_idempotent(annotate):
    fn, _ = annotate
    rows = fn([_row(UNTIERED_MPT)])
    again = fn(rows)
    assert again[0]["source_tag"] == "unverified"


# --- 5: every rendered string is an approved one ---------------------------

def test_row_tag_and_tooltip_are_approved_strings(annotate):
    fn, _ = annotate
    rows = fn([_row(UNTIERED_MPT), _row(UNTIERED_TOML)])
    approved_short = {s for _, s in tl.SOURCE_LABELS.values()}
    approved_full = {f for f, _ in tl.SOURCE_LABELS.values()}
    for r in rows:
        assert r["source_tag"] in approved_short
        assert r["source_label_full"] in approved_full


def test_short_and_full_come_from_the_same_bucket(annotate):
    fn, _ = annotate
    rows = fn([_row(UNTIERED_TOML)])
    bucket = tl.source_bucket(UNTIERED_TOML)
    full, short = tl.SOURCE_LABELS[bucket]
    assert rows[0]["source_tag"] == short
    assert rows[0]["source_label_full"] == full


# --- 1 + 2: the templates render them in the right places ------------------

def test_pools_row_renders_the_short_tag():
    src = open(POOLS_TPL, encoding="utf-8").read()
    assert "{{ source_tag(p) }}" in src, "the row must call the macro"
    assert 'class="pair">{{ p.pair }}{{ brand_warn(p) }}{{ source_tag(p) }}' in src


def test_treemap_carries_the_label_in_hover_text_only():
    """Owner ruling 2026-12-11: no visible tag on the segments."""
    src = open(POOLS_TPL, encoding="utf-8").read()
    # Both treemap surfaces put the FULL label inside a title= attribute.
    assert src.count("{% if p.source_label_full %} \u00b7 "
                     "{{ p.source_label_full }}{% endif %}") == 2
    # ...and neither treemap span renders the visible macro.
    for marker in ('<span class="l-pair">', '<span class="seg-pair">'):
        seg = src[src.index(marker):]
        seg = seg[:seg.index("</span>")]
        assert "source_tag(p)" not in seg, f"{marker} must stay visibly bare"


def test_token_page_renders_the_full_sentence_not_the_short_tag():
    src = open(TOKEN_TPL, encoding="utf-8").read()
    assert "{{ data.source_label }}" in src
    assert "{% if data.source_label %}" in src
    # The heading itself stays the pristine name.
    assert "<h1{% if not data.labeled %}" in src
    assert "{{ data.display }}</h1>" in src


def test_token_data_attaches_the_full_sentence():
    """token_data must pass the FULL wording, never the short tag."""
    src = open(os.path.join(HERE, "token_data.py"), encoding="utf-8").read()
    assert 'token_label.source_label(meta, short=False)' in src
