"""/amendments redesign, PR 1 of 4: LAYOUT ONLY.

What this pins (owner spec, 2026-12-15):

  1. Title + intro + "Cite this day" first.
  2. Four counter tiles, each a LINK: live on mainnet -> Recently enabled,
     being voted on -> the race, in countdown -> the countdown section,
     validators heard (seen/unl_size) -> /network.
  3. "The vote race": one card per in-flight amendment, merging the roll-call
     table and the in-flight list, ranked by yes votes high to low, each with
     a bar out of `seen` marked at `votes_needed`, "N yes / M short", and the
     #302 source label. Unrecognized hashes keep the #301 label.
  4. Then folded <details> sections, CLOSED by default, in the owner's order.

Two invariants carry the trust weight:

  * EVERY number is templated. A typed tally is the #300 defect, and this
    page has now shipped it once; the guard below bans digit-bearing copy in
    the two new blocks outright.
  * The race bar is drawn out of `seen` (validators HEARD), never `unl_size`
    (the published list size). At 34 heard of 35 an `unl_size` bar understates
    support and contradicts the roll-call card directly above it -- the exact
    field confusion #302 fixed in the reconciliation line.

No trend tags are asserted ABSENT rather than merely unimplemented: nothing
on this page records a per-round delta yet, so any arrow would be invented.
"""
import re

import pytest

TPL = "templates/amendments.html"


def _src():
    with open(TPL, encoding="utf-8") as fh:
        return fh.read()


def _new_block_end(src):
    """End of the two new blocks, backed up to the enclosing '<'.

    Slicing at the raw `id="in-countdown"` offset lands INSIDE the
    `<h2 id="in-countdown">` tag, so the tag-stripping regex below cannot
    match it and the '2' of 'h2' survives into "visible text" -- read once as
    a typed count that was never there. Back up to the '<' so the slice ends
    on a complete tag.
    """
    k = src.find('id="in-countdown"')
    assert k != -1, "the in-countdown anchor is missing"
    return src.rfind("<", 0, k)


def _rows_out_of_order():
    """Rows deliberately NOT in yes order.

    This is the DISCRIMINATING case: roll_call_card.build_card already sorts
    its rows by -yes_carried, so a fixture that arrives pre-sorted would pass
    whether or not the template sorts anything. Feeding them backwards is what
    proves the ranking is the template's doing.
    """
    return [
        {"hash": "AAA111", "name": "LowOne", "yes_round": 2, "yes_carried": 2,
         "needed": 25, "short_by": 23, "status": "short", "passes": False,
         "enabled": False, "unrecognized": False, "best_possible": 7,
         "needed_full": 29},
        {"hash": "BBB222", "name": "MidOne", "yes_round": 17,
         "yes_carried": 17, "needed": 25, "short_by": 8, "status": "short",
         "passes": False, "enabled": False, "unrecognized": False,
         "best_possible": 22, "needed_full": 29},
        {"hash": "CCC333", "name": "TopOne", "yes_round": 30,
         "yes_carried": 30, "needed": 25, "short_by": 0, "status": "passing",
         "passes": True, "enabled": False, "unrecognized": False,
         "best_possible": 35, "needed_full": 29},
        {"hash": "7300E101", "name": "7300E101", "yes_round": 8,
         "yes_carried": 8, "needed": 25, "short_by": 17, "status": "short",
         "passes": False, "enabled": False, "unrecognized": True,
         "best_possible": 13, "needed_full": 29},
    ]


def _roll_call(rows=None, seen=30, unl_size=35):
    thr = (unl_size * 80) // 100
    return {
        "unl_full": unl_size, "threshold_full": thr, "needed_full": thr + 1,
        "rows": _rows_out_of_order() if rows is None else rows,
        "unl_size": unl_size, "seen": seen, "trusted_available": unl_size,
        "threshold": thr, "needed": thr + 1,
        "not_heard": max(0, unl_size - seen),
        # What the page prints: "needs {needed_heard} of {seen}".
        "needed_heard": (seen * 80) // 100 + 1,
        "voting_ledger": 107393000, "flag_ledger": 107393001,
        "next_voting_ledger": 107393256, "next_eta_min": 10,
        "next_overdue": False, "seconds_per_ledger": 3.86, "any_reset": False,
        "stale": False, "observed_utc": "2026-12-15 20:00:00 UTC",
        "observed_et": "3:00:00 PM ET",
        "observed_iso": "2026-12-15T20:00:00Z", "age_min": 2,
        "rounds_recorded": 50, "first_round_iso": "2026-09-26T11:44:53Z",
        "unl_sequence": 1, "source": "own-node", "flag_counter": None,
    }


def _render(roll_call="__default__"):
    import app
    from flask import render_template
    if roll_call == "__default__":
        roll_call = _roll_call()
    state = {
        "ok": True, "enabled_count": 94, "in_flight_count": 4,
        "ledger_index": 107393280, "recognized_enabled": [],
        "unrecognized_enabled": [], "unrecognized_enabled_count": 0,
        "in_flight": [
            {"hash": "CCC333", "name": "TopOne"},
            {"hash": "BBB222", "name": "MidOne"},
            {"hash": "AAA111", "name": "LowOne"},
        ],
        "superseded": [], "majorities": [], "network_votes_source": {},
        "in_development": [], "upstream_obsolete": [],
    }
    with app.app.test_request_context("/amendments"):
        return render_template(
            "amendments.html", state=state, majority_history=[],
            page_sourcing="sovereign", roll_call=roll_call,
            flag_counter=None, cite=None, cache_ttl_seconds=300)


# --------------------------------------------------------------- the tiles

def test_four_tiles_are_links_to_their_own_sections():
    html = _render()
    region = html[html.find('class="stats stats-linked"'):]
    region = region[:region.find("stats-ledger-line")]
    for href, label in (
        ("#recently-enabled", "live on mainnet"),
        ("#vote-race", "being voted on"),
        ("#in-countdown", "in countdown"),
        ("/network", "validators heard"),
    ):
        assert f'href="{href}"' in region, f"tile link missing: {href}"
        assert label in region, f"tile label missing: {label}"
    assert region.count('<a class="stat"') == 4, "expected exactly four tiles"


def test_tile_order_is_the_owner_order():
    html = _render()
    region = html[html.find('class="stats stats-linked"'):]
    region = region[:region.find("stats-ledger-line")]
    positions = [region.find(h) for h in
                 ("#recently-enabled", "#vote-race", "#in-countdown",
                  "/network")]
    assert all(p != -1 for p in positions), positions
    assert positions == sorted(positions), f"tiles out of order: {positions}"


def test_every_tile_target_actually_exists_on_the_page():
    """A tile linking to a missing anchor is a dead tap, not a layout."""
    html = _render()
    for anchor in ("recently-enabled", "vote-race", "in-countdown"):
        assert f'id="{anchor}"' in html, f"no element carries id={anchor}"


def test_validators_heard_tile_is_seen_over_unl_size_templated():
    html = _render(_roll_call(seen=30, unl_size=35))
    region = html[html.find('class="stats stats-linked"'):]
    region = region[:region.find("stats-ledger-line")]
    assert "30/35" in region, "the heard tile must print seen/unl_size"
    # and it must move with the data, not be typed
    html2 = _render(_roll_call(seen=28, unl_size=34))
    region2 = html2[html2.find('class="stats stats-linked"'):]
    region2 = region2[:region2.find("stats-ledger-line")]
    assert "28/34" in region2 and "30/35" not in region2


def test_heard_tile_falls_back_to_the_ledger_rather_than_inventing_attendance():
    """No roll-call round -> no attendance figure exists. The tile must fall
    back to the validated ledger the state fetch already carries."""
    html = _render(roll_call=None)
    region = html[html.find('class="stats stats-linked"'):]
    region = region[:region.find("stats-ledger-line")]
    assert "107393280" in region
    assert "validated ledger at fetch" in region
    assert "validators heard" not in region


def test_the_validated_ledger_survives_the_tile_change():
    """It lost its tile; it must not have left the page (owner: keep every
    existing number)."""
    html = _render()
    assert "107393280" in html
    assert "validated ledger at fetch" in html


# ----------------------------------------------------------- the vote race

def test_the_race_ranks_by_yes_votes_high_to_low():
    html = _render()
    order = [m.group(1) for m in
             re.finditer(r'data-race-card="([^"]+)"', html)]
    ranked = [h for h in order if h in
              ("CCC333", "BBB222", "7300E101", "AAA111")]
    assert ranked == ["CCC333", "BBB222", "7300E101", "AAA111"], ranked


def test_one_card_per_amendment_not_one_row_per_table():
    html = _render()
    assert html.count('data-race-card="') == 4


def test_the_bar_is_drawn_out_of_seen_and_marked_at_votes_needed():
    """30 yes of 30 heard = 100% fill; needed 25 of 30 = 83% marker."""
    html = _render(_roll_call(seen=30, unl_size=35))
    card = html[html.find('data-race-card="CCC333"'):]
    card = card[:card.find("</div>", card.find("race-scale"))]
    assert 'class="race-fill" style="width: 100%;"' in card, card[:600]
    assert 'class="race-mark" style="left: 83%;"' in card, card[:600]


def test_the_bar_denominator_is_heard_never_the_published_list_size():
    """The #302 field lesson, applied to the bar: at 28 heard of 34 the fill
    must be computed against 28, not 34."""
    rows = [dict(_rows_out_of_order()[2], yes_carried=28, needed=23,
                 short_by=0)]
    html = _render(_roll_call(rows=rows, seen=28, unl_size=34))
    card = html[html.find('data-race-card="CCC333"'):]
    assert 'style="width: 100%;"' in card, (
        "28 yes of 28 heard is a full bar; a 34 denominator would read 82%")
    src = _src()
    race = src[src.find("{# THE VOTE RACE"):_new_block_end(src)]
    assert "roll_call.unl_size" not in race, (
        "the race must not compute a bar against the published list size")
    assert "roll_call.seen" in race


def test_each_card_states_yes_and_short():
    html = _render()
    card = html[html.find('data-race-card="BBB222"'):]
    card = card[:card.find("race-bar")]
    assert "17" in card and "yes" in card
    assert "8" in card and "short" in card


def test_a_passing_card_says_majority_not_zero_short():
    html = _render()
    card = html[html.find('data-race-card="CCC333"'):]
    card = card[:card.find("race-bar")]
    assert "majority" in card
    assert "0 short" not in card


def test_the_race_carries_the_302_source_label_word_for_word():
    html = _render()
    card = html[html.find('data-race-card="CCC333"'):]
    card = card[:card.find('data-race-card="BBB222"')]
    assert 'data-bar-source="own-node"' in card
    assert "Counted from our own node&#39;s validations stream." in card or \
           "Counted from our own node's validations stream." in card


def test_an_unrecognized_hash_keeps_the_301_label_word_for_word():
    html = _render()
    card = html[html.find('data-race-card="7300E101"'):]
    card = card[:card.find('data-race-card="AAA111"')]
    assert "Not in our node&#39;s software" in card or \
           "Not in our node's software" in card
    assert "8 validators vote yes" in card
    assert ("Our node does not carry a definition for this amendment, so we "
            "can show the vote count but not what it does.") in card


def test_the_race_never_claims_a_newer_build():
    """Disproven 2026-12-15 against server_version; it must not creep back."""
    assert "newer build" not in _render()


def test_a_card_links_to_its_amendment_page():
    """Redesign PR 2 (2026-12-17) repointed race cards from the in-page
    anchor `#<name>` to the per-amendment page `/amendments/<name>`. PR 1
    promised "PR 2 gives every amendment its own page"; this is that page.
    The in-flight entry anchor still exists further down the same page, so
    nothing that linked to it is broken -- the card just no longer aims there.
    """
    html = _render()
    card = html[html.find('data-race-card="CCC333"'):]
    card = card[:card.find('data-race-card="BBB222"')]
    assert 'href="/amendments/TopOne"' in card
    assert 'href="#TopOne"' not in card, "still aiming at the in-page anchor"
    assert 'id="TopOne"' in html, "the in-flight entry anchor must still exist"


def test_an_untallied_in_flight_amendment_gets_no_fabricated_bar():
    rows = [r for r in _rows_out_of_order() if r["hash"] != "AAA111"]
    html = _render(_roll_call(rows=rows))
    card = html[html.find('data-race-card="AAA111"'):]
    card = card[:card.find("</div>", card.find("race-note"))]
    assert "race-fill" not in card, "no tally means no bar"
    assert "Not in our node&#39;s roll call" in card or \
           "Not in our node's roll call" in card


def test_no_recorded_round_says_so_instead_of_an_empty_race():
    html = _render(roll_call=None)
    assert "No roll-call round is recorded right now" in html
    assert "data-race-card=" not in html


# --------------------------------------------------- no trend tags, no typed

def test_no_trend_tags_anywhere_in_the_race():
    """PR 1 has no per-round delta to read, so an arrow would be invented."""
    src = _src()
    race = src[src.find("{# THE VOTE RACE"):_new_block_end(src)]
    assert race, "race block not found"
    for token in ("\u25b2", "\u25bc", "\u2191", "\u2193", "trending",
                  "trend-up", "trend-down", "gaining", "losing ground"):
        assert token not in race, f"trend tag leaked into the race: {token!r}"


def test_the_new_blocks_type_no_counts():
    """The #300 rule, enforced on the two blocks this PR wrote. Any bare
    integer in VISIBLE copy must come from a Jinja expression."""
    src = _src()
    start = src.find("{# PR 1 of the /amendments redesign")
    end = _new_block_end(src)
    assert start != -1 and end > start
    block = src[start:end]
    # strip Jinja comments, expressions/statements, and html attributes
    stripped = re.sub(r"\{#.*?#\}", " ", block, flags=re.S)
    stripped = re.sub(r"\{\{.*?\}\}", " ", stripped, flags=re.S)
    stripped = re.sub(r"\{%.*?%\}", " ", stripped, flags=re.S)
    stripped = re.sub(r"<[^>]*>", " ", stripped, flags=re.S)
    leftover = re.findall(r"\d+", stripped)
    assert not leftover, f"typed number(s) in new visible copy: {leftover}"


def test_the_80_percent_rule_is_still_stated_in_words_not_a_percent_sign():
    """A stray % inside _() is a render-killer on this codebase."""
    src = _src()
    start = src.find("{# PR 1 of the /amendments redesign")
    block = src[start:_new_block_end(src)]
    for m in re.finditer(r"_\((['\"])(.*?)\1\)", block, flags=re.S):
        assert "%" not in m.group(2), f"percent sign inside _(): {m.group(2)[:60]}"


# ------------------------------------------------------- the folded sections

FOLD_ORDER = [
    "The rule, word for word",
    "Majority history",
    "In development \u2014 not yet on-chain",
    "Retired upstream \u2014 not being voted in",
    "Recently enabled",
]


def test_folded_sections_appear_in_the_owner_order():
    html = _render()
    after_race = html[html.find('id="vote-race"'):]
    positions = []
    for title in FOLD_ORDER:
        k = after_race.find(title)
        assert k != -1, f"folded section missing: {title}"
        positions.append(k)
    assert positions == sorted(positions), (
        f"folded sections out of order: {list(zip(FOLD_ORDER, positions))}")


def test_folded_sections_are_closed_by_default():
    html = _render()
    for m in re.finditer(r'<details class="fold-section"[^>]*>', html):
        assert " open" not in m.group(0), f"fold opens by default: {m.group(0)}"
    assert html.count('<details class="fold-section"') >= 5


def test_the_race_comes_before_every_fold():
    html = _render()
    i_race = html.find('id="vote-race"')
    i_fold = html.find('<details class="fold-section"')
    assert i_race != -1 and i_fold != -1
    assert i_race < i_fold


def test_title_intro_and_cite_lead_the_page():
    html = _render()
    i_h1 = html.find("XRPL amendments, live")
    i_lede = html.find("Every change to how the XRP Ledger works ships as an")
    i_tiles = html.find('class="stats stats-linked"')
    assert -1 not in (i_h1, i_lede, i_tiles)
    assert i_h1 < i_lede < i_tiles


def test_majority_history_shows_three_then_offers_the_rest():
    src = _src()
    assert "{% if loop.index == 4 %}" in src, (
        "the newest three rounds must stay visible, the rest behind a fold")
    assert "{% if majority_history|length > 3 %}</details>{% endif %}" in src
    assert "Show all" in src


def test_the_countdown_section_is_not_folded():
    """Tile 3 points at it; it stays a visible section."""
    html = _render()
    k = html.find('id="in-countdown"')
    assert k != -1
    assert "fold-section" not in html[max(0, k - 300):k]


# ------------------------------------------------- nothing lost in the move

@pytest.mark.parametrize("needle", [
    # Babel's gettext output is Markup here, so the apostrophe reaches the
    # page unescaped. Verified against the render, not assumed.
    "Counted from our own node's validations stream.",
    "Validator roll call",
    "In-flight amendments",
    "Recently enabled",
    "Majority history",
])
def test_existing_surfaces_survive_the_reorder(needle):
    assert needle in _render(), f"lost in the reorder: {needle}"
