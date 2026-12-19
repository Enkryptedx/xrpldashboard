"""Per-amendment page at /amendments/<name> — redesign PR 2.

Three things carry the trust weight here:

1. ROUTE DISPATCH. `/amendments/<name>` shares ONE Werkzeug rule with the
   signed dated permalink, because two rules over the identical pattern
   `/amendments/<string>` are an ambiguous duplicate that resolves by
   registration order rather than by URL. The dated path must keep working
   bit-for-bit, including its cache contract, and an unknown name must 404
   exactly as every non-date segment did before.

2. COUNTS ONLY. Per-validator votes are never rendered (roll-call standing
   rule, 2026-09-26). No context variable carries validator identity, so the
   rule holds by construction -- these tests pin that nothing reintroduces it.

3. ONE SOURCE OF COPY. The summaries dict moved to
   templates/_amendment_summaries.html so this page renders the SAME approved
   prose as /amendments rather than a divergent duplicate.

The bar is rendered from fixtures rather than the live card because
roll_call_card is env-gated (ROLL_CALL_CARD_ENABLED, default OFF), so a
route-level test would silently exercise the empty state instead of the bar.
"""
import re

import pytest

DETAIL = "templates/amendment_detail.html"
SUMMARIES = "templates/_amendment_summaries.html"
LIVE = "templates/amendments.html"


def _src(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _rc_row(**kw):
    row = {"hash": "7300E101", "name": "fixCleanup3_5_0", "yes_round": 30,
           "yes_carried": 30, "needed": 29, "short_by": 0, "status": "passing",
           "passes": True, "enabled": False, "unrecognized": False,
           "best_possible": 35, "needed_full": 29}
    row.update(kw)
    return row


def _roll_call(seen=35, unl_size=35):
    return {"seen": seen, "unl_size": unl_size, "needed_heard": (seen * 80) // 100 + 1,
            "rows": [], "voting_ledger": 109018367, "observed_iso": "2026-12-17T20:00:00Z"}


def _render(amend=None, rc_row="__d", roll_call="__d", history=None, state=None):
    import app
    from flask import render_template
    if amend is None:
        amend = {"name": "fixCleanup3_5_0",
                 "hash": "7300E10109D19BF1E87ACE63D3A79CD4ED6B9851C37D93ED94DE9BD41CF56835",
                 "network_vote": {"count": 30, "validations": 34, "needed": 28}}
    if rc_row == "__d":
        rc_row = _rc_row()
    if roll_call == "__d":
        roll_call = _roll_call()
    if state is None:
        state = {"ok": True, "network_votes_source": {"status": "fresh"}}
    with app.app.test_request_context("/amendments/fixCleanup3_5_0"):
        return render_template(
            "amendment_detail.html", amend=amend, bucket="in_flight",
            roll_call=roll_call, rc_row=rc_row, history=history or [],
            state=state, cite={"date": "2026-12-17", "leaf_hash12": "abc123def456"})


# ------------------------------------------------------- 1. route dispatch

def _client():
    import app
    return app.app.test_client()


def test_amendment_name_resolves():
    r = _client().get("/amendments/fixCleanup3_5_0")
    assert r.status_code == 200
    assert b"fixCleanup3_5_0" in r.data


def test_dated_permalink_still_works():
    """The signed record must not be shadowed by the new surface."""
    r = _client().get("/amendments/2026-12-16")
    assert r.status_code == 200


def test_how_it_works_still_works():
    assert _client().get("/amendments/how-it-works").status_code == 200


@pytest.mark.parametrize("seg", [
    "NoSuchAmendment", "../etc", "..%2Fetc", "a" * 80, "9startsWithDigit",
    "has-a-dash", "has.a.dot",
])
def test_unknown_or_malformed_segments_404(seg):
    assert _client().get(f"/amendments/{seg}").status_code == 404


def test_exactly_one_rule_serves_the_shared_pattern():
    """Two rules over /amendments/<string> would resolve by registration
    order, not by URL -- the ambiguity this dispatch exists to avoid."""
    import app
    shared = [str(r.rule) for r in app.app.url_map.iter_rules()
              if str(r.rule).startswith("/amendments/<")
              and not str(r.rule).endswith(".json")]
    assert shared == ["/amendments/<date>"], shared


def test_the_date_path_keeps_its_cache_contract():
    src = _src("app.py")
    k = src.find("def amendments_permalink(")
    body = src[k:k + 2600]
    assert "_safe_date_str(date)" in body
    assert "immutable" in body and "no-store" in body


# ------------------------------------------------------- 2. counts only

FORBIDDEN = ("validator_key", "master_key", "signing_key", "validators\":",
             "voted_yes", "per_validator", "validator_list")


@pytest.mark.parametrize("token", FORBIDDEN)
def test_no_per_validator_identity_in_the_template(token):
    assert token not in _src(DETAIL), f"validator identity leaked: {token}"


def test_rendered_page_carries_no_validator_identity():
    html = _render()
    for token in FORBIDDEN:
        assert token not in html


def test_counts_render_as_tallies():
    html = _render()
    assert "30/35" in html, "our node's count out of what it heard"
    assert "30/34" in html, "the Foundation's count out of its own denominator"


# ------------------------------------------------------- 3. the bar

def test_bar_is_drawn_out_of_seen_with_marker_at_needed():
    """30 of 35 heard = 85% fill; needed 29 of 35 = 82% marker."""
    html = _render(roll_call=_roll_call(seen=35))
    assert 'class="race-fill" style="width: 85%;"' in html, html[:0] or "fill"
    assert 'class="race-mark" style="left: 82%;"' in html


def test_bar_denominator_is_heard_never_the_published_list():
    """The #302 field lesson: at 28 heard of 34, the fill is out of 28."""
    html = _render(rc_row=_rc_row(yes_carried=28, needed=23),
                   roll_call=_roll_call(seen=28, unl_size=34))
    assert 'style="width: 100%;"' in html
    src = _src(DETAIL)
    assert "roll_call.unl_size" not in src, (
        "the bar must not be computed against the published list size")
    assert "roll_call.seen" in src


def test_both_source_labels_are_present_word_for_word():
    html = _render()
    assert "Counted from our own node&#39;s validations stream." in html or \
           "Counted from our own node's validations stream." in html
    assert "Counted by the XRPL Foundation validator history" in html


def test_reconciliation_line_appears_only_when_denominators_differ():
    differ = _render(roll_call=_roll_call(seen=35))      # 34 vs 35
    assert 'data-amend-reconcile="34-vs-35"' in differ
    same = _render(roll_call=_roll_call(seen=34))        # 34 vs 34
    assert "data-amend-reconcile" not in same


# ------------------------------------------- 4. empty state (approved trim)

def test_empty_state_is_the_trimmed_sentence():
    html = _render(rc_row=None, roll_call=None)
    assert "No roll-call round is recorded right now." in html
    assert "so there is nothing to rank" not in html, (
        "the long /amendments variant claims an in-flight list is below, "
        "which is false on a single-amendment page")


def test_the_long_variant_is_still_used_on_the_live_page():
    assert "so there is nothing to rank" in _src(LIVE)


# ------------------------------------------- 5. one source of approved copy

def test_summaries_live_in_the_shared_partial():
    assert "{% set summaries = " in _src(SUMMARIES)


def test_both_pages_import_the_shared_partial():
    for path in (DETAIL, LIVE):
        src = _src(path)
        assert '_amendment_summaries.html" as' in src, path
        assert "with context" in src, f"{path}: locale must reach the _() calls"


def test_the_live_page_no_longer_defines_its_own_copy():
    live = _src(LIVE)
    assert "{% set summaries = {" not in live, (
        "two sources of truth for 26 amendments' approved prose")


def test_detail_page_renders_the_same_summary_copy():
    html = _render()
    assert "Security and bug fixes from xrpld 3.5.0." in html


# ------------------------------------------------- 6. the rest of the spec

def test_hash_is_shown_in_full():
    html = _render()
    assert "7300E10109D19BF1E87ACE63D3A79CD4ED6B9851C37D93ED94DE9BD41CF56835" in html


def test_hash_can_wrap_at_phone_width():
    m = re.search(r"\.meta code \{[^}]*\}", _src(DETAIL))
    assert m and ("anywhere" in m.group(0) or "break-all" in m.group(0))


def test_dated_snapshot_link_is_present():
    """Link text changed 2026-12-18: "Cite this day" -> "Cite these vote counts
    (dated snapshot)". The old string is still correct on /amendments, which is
    a different page and keeps it -- so this assertion is scoped to the detail
    template, not grep'd across the repo.
    """
    html = _render()
    assert 'href="/amendments/2026-12-17"' in html
    assert "Cite these vote counts (dated snapshot)" in html
    assert "Cite this day" not in html, (
        "the old link text must not survive on this page")


def test_cite_link_sits_under_the_two_count_boxes():
    """Owner placement, 2026-12-18: directly under the two count boxes and
    ABOVE both the reconciliation line and the chart, so it reads as the
    citation for those counts rather than for the chart or the xrpl.org
    reference.
    """
    html = _render()
    i_counts = html.find("data-amend-counts")
    i_cite = html.find("data-amend-snapshot")
    i_recon = html.find("data-amend-reconcile")
    i_chart = html.find("vote-history")
    assert -1 not in (i_counts, i_cite, i_chart), (i_counts, i_cite, i_chart)
    assert i_counts < i_cite, "cite must follow the count boxes"
    assert i_cite < i_chart, "cite must precede the chart"
    if i_recon != -1:
        assert i_cite < i_recon, "cite must precede the reconciliation line"


def test_cite_link_survives_an_empty_chart_window():
    """It is outside the chart's if/else on purpose. Four of thirteen
    amendments have no rounds in a 30d window, and inside that branch the
    citation would vanish for exactly those pages while the happy path looked
    perfect.
    """
    import app
    from flask import render_template
    amend = {"name": "fixCleanup3_5_0",
             "hash": "7300E101" * 8,
             "network_vote": {"count": 30, "validations": 34, "needed": 28}}
    with app.app.test_request_context("/amendments/fixCleanup3_5_0"):
        html = render_template(
            "amendment_detail.html", amend=amend, bucket="in_flight",
            roll_call=None, rc_row=None, history=[],
            state={"ok": True, "network_votes_source": {}},
            chart_series=[], chart_range="30d",
            chart_windows=(("30d", 30), ("90d", 90), ("all", None)),
            cite={"date": "2026-12-17"})
    assert "No roll-call rounds recorded in this window." in html
    assert "Cite these vote counts (dated snapshot)" in html
    assert 'data-amend-snapshot="2026-12-17"' in html


def test_majority_history_entries_render():
    html = _render(history=[
        {"majority_close_iso": "2026-12-17T20:28:51Z", "active": True,
         "enabled": False, "removed_iso": None},
    ])
    assert 'data-amend-history="2026-12-17T20:28:51Z"' in html
    assert "Majority history" in html


def test_chart_arrived_in_pr3_and_is_still_counts_only():
    """RETIRED + INVERTED 2026-12-17 (redesign PR 3).

    This test previously asserted the chart was ABSENT, with the note "that is
    PR 3". PR 3 then added it, so the original assertion was obsolete the
    moment the feature it was waiting for shipped -- a guard pinning the
    deliberate absence of a planned feature expires when the feature lands.

    Deleting it outright would have quietly dropped the only assertion in THIS
    file about the chart, so it is inverted instead: the chart must now be
    present, and must still carry no per-validator identity. Its geometry,
    accessibility and bucketing are covered by
    tests/test_amendment_vote_chart.py, which is registered as its own ci.yml
    step -- named here so the coverage is traceable rather than assumed.
    """
    src = _src(DETAIL)
    assert "vote-chart" in src, "PR 3's chart is missing from the page"
    assert 'role="img"' in src, "the chart must stay screen-reader labelled"
    rendered = _render()
    for token in ("master_key", "signing_key", "validator_key", "voted_yes"):
        assert token not in rendered, f"validator identity leaked via the chart: {token}"




def test_the_three_approved_head_strings():
    html = _render()
    assert "<title>fixCleanup3_5_0 · XRPL amendment · xrpldashboard</title>" in html
    assert "XRPL amendment vote counts · xrpldashboard" in html
    assert "Live trusted-validator vote counts for the XRPL amendment" in html


def test_race_cards_link_to_the_page_not_an_in_page_anchor():
    live = _src(LIVE)
    assert 'href="/amendments/{{ r.name }}"' in live
    assert 'class="race-name">{% if r_inflight %}<a href="#' not in live
